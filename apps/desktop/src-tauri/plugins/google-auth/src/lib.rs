//! Private Android bridge; access tokens are not renderer IPC responses.
use anyhow::{bail, ensure, Result};
use async_trait::async_trait;
use bettercolab_core::transport::{AuthFailure, NativeGrant, OAuthPlatform, GOOGLE_SCOPES};
use serde::{de::DeserializeOwned, Deserialize};
use serde_json::json;
use std::{sync::Arc, time::Duration};
use tauri::{plugin::{Builder, PluginHandle, TauriPlugin}, Manager, Runtime};
use zeroize::Zeroizing;

pub struct AndroidAuth<R: Runtime>(PluginHandle<R>);

impl<R: Runtime> AndroidAuth<R> {
    async fn call<T: DeserializeOwned>(&self, name: &str, args: serde_json::Value) -> Result<T> {
        self.0.run_mobile_plugin_async(name, args).await.map_err(|e| {
            // Only propagate known codes, never native JSON, account IDs or tokens.
            let msg = e.to_string();
            let public = if msg.contains("BC_CANCELLED") { "已取消 Google 账号授权。" }
            else if msg.contains("BC_INTERACTION") { "请重新点击绑定，在手机上确认 Google 授权。" }
            else if msg.contains("BC_PLAY") { "无法使用 Google Play 服务，请安装或更新后重试。" }
            else if msg.contains("BC_BROWSER") { "手机没有可用的外部浏览器，无法完成 Drive 同意。" }
            else if msg.contains("BC_NETWORK") { "Google 授权联网失败，请检查 Android 系统或 VPN 的网络连接。" }
            else if msg.contains("BC_SCOPE") { "Google 未授予所需的 Colab 权限；请联系此 APK 的发布者核对应用授权。" }
            else if msg.contains("BC_REGISTRATION") { "Google 未接受此 APK 的授权配置。发布者需注册包名、签名 SHA-1 和 Colab 权限。" }
            else if msg.contains("BC_STORAGE") { "Android 安全存储不可用，请检查设备解锁状态后重试。" }
            else { "Android Google 授权操作未完成，请重新打开应用后重试。" };
            anyhow::Error::new(AuthFailure(public))
        })
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Grant {
    access_token: String,
    reuse_seconds: u64,
}

#[async_trait]
impl<R: Runtime> OAuthPlatform for AndroidAuth<R> {
    fn uses_native_grants(&self) -> bool { true }

    async fn native_grant(&self, interactive: bool) -> Result<NativeGrant> {
        let grant: Grant = self.call("grant", json!({"interactive": interactive,
            "scopes": GOOGLE_SCOPES.split_ascii_whitespace().collect::<Vec<_>>() })).await?;
        let token = Zeroizing::new(grant.access_token);
        ensure!(!token.is_empty() && token.len() <= 16384 && !token.chars().any(char::is_control), "无效的 Google 授权响应");
        ensure!((31..=300).contains(&grant.reuse_seconds), "Google 授权已到期，请重试");
        Ok(NativeGrant { access_token: token, expires_in: Duration::from_secs(grant.reuse_seconds) })
    }

    async fn open_browser(&self, url: &str) -> Result<()> {
        let _: serde_json::Value = self.call("browse", json!({"url":url})).await?;
        Ok(())
    }

    async fn load_secret(&self) -> Result<Option<Zeroizing<String>>> {
        #[derive(Deserialize)]
        struct Stored { value: Option<String> }
        let s: Stored = self.call("readBinding", json!({})).await?;
        Ok(s.value.map(Zeroizing::new))
    }

    async fn save_secret(&self, value: &str) -> Result<()> {
        if value.len() > 16384 { bail!("绑定记录过大") }
        let _: serde_json::Value = self.call("writeBinding", json!({"value":value})).await?;
        Ok(())
    }

    async fn clear_secret(&self) -> Result<()> {
        let _: serde_json::Value = self.call("forgetBinding", json!({})).await?;
        Ok(())
    }
}

pub fn init<R: Runtime>() -> TauriPlugin<R> {
    Builder::new("bettercolab-google-auth")
        // Mobile commands normally fall through to Kotlin. Consume every
        // WebView-originated invoke, including calls from our own renderer.
        .invoke_handler(|invoke| {
            invoke.resolver.reject("This plugin is private to BetterColab's native backend.");
            true
        })
        .setup(|app, api| {
            let handle = api.register_android_plugin("dev.bettercolab.googleauth", "GoogleAuthPlugin")?;
            let platform: Arc<dyn OAuthPlatform> = Arc::new(AndroidAuth(handle));
            app.manage(platform);
            Ok(())
        })
        .build()
}
