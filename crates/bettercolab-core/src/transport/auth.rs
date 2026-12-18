//! Installed application PKCE and mobile authorization boundary.
//! See https://developers.google.com/identity/protocols/oauth2/native-app .
use anyhow::{anyhow, bail, ensure, Result};
use async_trait::async_trait;
use base64::{engine::general_purpose::URL_SAFE_NO_PAD as B64, Engine};
use rand::{rngs::OsRng, RngCore};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    path::{Path, PathBuf},
    sync::{Arc, Mutex as StdMutex},
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::Mutex,
    time::timeout,
};
use tokio_util::sync::CancellationToken;
use url::Url;
use super::adc::Adc;
use zeroize::Zeroizing;

/// Scopes used by the Google Colab CLI 0.8.1 public flow.
pub const GOOGLE_SCOPES: &str = concat!(
    "openid https://www.googleapis.com/auth/userinfo.profile ",
    "https://www.googleapis.com/auth/userinfo.email ",
    "https://www.googleapis.com/auth/cloud-platform ",
    "https://www.googleapis.com/auth/colaboratory ",
    "https://www.googleapis.com/auth/drive.file"
);
const OAUTH_URL: &str = "https://accounts.google.com/o/oauth2/v2/auth";
const TOKEN_URL: &str = "https://oauth2.googleapis.com/token";
const IDENTITY_URL: &str = "https://openidconnect.googleapis.com/v1/userinfo";

/// For hosts with native Google Identity Services: return an access token
/// granted for GOOGLE_SCOPES, never the user's password or a refresh token.
pub struct NativeGrant {
    pub access_token: Zeroizing<String>,
    pub expires_in: Duration,
}

#[async_trait]
pub trait OAuthPlatform: Send + Sync {
    /// Open this URL only in the system browser/Custom Tab; not a webview.
    async fn open_browser(&self, url: &str) -> Result<()>;
    /// For a mobile client registered with Google for a custom callback,
    /// return its exact URI. Desktop clients leave this unset.
    fn redirect_uri(&self) -> Option<String> {
        None
    }
    /// Wait for the mobile deep link. State is checked again in the core.
    async fn receive_redirect(&self) -> Result<String> {
        bail!("No deep link handler")
    }
    /// A native Android Google AuthorizationClient can be used instead of
    /// custom redirects. Never impersonate a desktop OAuth client on Android.
    fn uses_native_grants(&self) -> bool {
        false
    }
    async fn native_grant(&self, _interactive: bool) -> Result<NativeGrant> {
        bail!("Native Google authorization unavailable")
    }
    /// Persist only via host-managed secure storage; the default is memory-only.
    async fn load_secret(&self) -> Result<Option<Zeroizing<String>>> {
        Ok(None)
    }
    async fn save_secret(&self, _value: &str) -> Result<()> {
        Ok(())
    }
    async fn clear_secret(&self) -> Result<()> {
        Ok(())
    }
}

/// Desktop fallback, no plaintext token files. Mobile uses with_platform.
pub struct SessionPlatform;
#[async_trait]
impl OAuthPlatform for SessionPlatform {
    async fn open_browser(&self, url: &str) -> Result<()> {
        #[cfg(not(target_os = "android"))]
        {
            let url = url.to_owned();
            tokio::task::spawn_blocking(move || open::that(url))
                .await?
                .map_err(|_| anyhow!("Unable to open the system browser"))
        }
        #[cfg(target_os = "android")]
        {
            let _ = url;
            bail!("Inject an Android OAuthPlatform before authorizing")
        }
    }
}

#[derive(Deserialize)]
struct ClientConfig {
    client_id: String,
    #[serde(default)]
    client_secret: String,
}
#[derive(Deserialize, Serialize)]
struct SavedGrant {
    client_id: String,
    refresh_token: String,
    subject: String,
    masked_email: String,
}
struct Session {
    access: Zeroizing<String>,
    expires: Instant,
    saved: Option<SavedGrant>,
    subject: String,
    masked_email: String,
    method: &'static str,
}
impl Drop for SavedGrant {
    fn drop(&mut self) {
        use zeroize::Zeroize;
        self.refresh_token.zeroize()
    }
}

// Only these curated details may cross the REST/WS boundary. Do not send
// Google response bodies, command output, or URLs from generic errors.
#[derive(Debug)]
pub struct AuthFailure(pub &'static str);
impl std::fmt::Display for AuthFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result { f.write_str(self.0) }
}
impl std::error::Error for AuthFailure {}

pub(super) struct Auth {
    config: PathBuf,
    http: super::http::RemoteHttp,
    host: Arc<dyn OAuthPlatform>,
    session: Mutex<Option<Session>>,
    adc: Adc,
    login_attempt: StdMutex<Option<CancellationToken>>,
}
impl Auth {
    pub fn new(dir: &Path, http: super::http::RemoteHttp, host: Arc<dyn OAuthPlatform>) -> Self {
        let config = std::env::var_os("BETTERCOLAB_GOOGLE_OAUTH_CONFIG")
            .map(PathBuf::from)
            .unwrap_or_else(|| dir.join("google-oauth-client.json"));
        Self {
            config,
            http,
            host,
            session: Mutex::new(None),
            adc: Adc::new(dir),
            login_attempt: StdMutex::new(None),
        }
    }
    fn config(&self) -> Result<ClientConfig> {
        let raw = std::fs::read(&self.config)
            .map_err(|_| anyhow!("Google OAuth client configuration unavailable"))?;
        ensure!(raw.len() < 65536, "Invalid Google OAuth configuration");
        let v: Value = serde_json::from_slice(&raw)
            .map_err(|_| anyhow!("Invalid Google OAuth configuration"))?;
        let c: ClientConfig = serde_json::from_value(v["installed"].clone())
            .map_err(|_| anyhow!("Expected an installed Google OAuth client"))?;
        ensure!(
            c.client_id.ends_with(".apps.googleusercontent.com")
                && c.client_id.len() < 512
                && c.client_id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b)),
            "Invalid Google OAuth client id"
        );
        Ok(c)
    }
    pub(super) fn proxy_url(&self) -> Option<String> { self.http.proxy_url() }
    pub fn ready(&self) -> bool {
        self.host.uses_native_grants() || self.adc.available()
            || ((!cfg!(target_os = "android")
                || self
                    .host
                    .redirect_uri()
                    .as_deref()
                    .is_some_and(valid_redirect))
                && self.config().is_ok())
    }
    pub async fn approve_drive(&self, url: &str) -> Result<()> {
        let parsed = Url::parse(url)?;
        ensure!(
            parsed.scheme() == "https"
                && parsed.username().is_empty()
                && parsed.password().is_none()
                && parsed.port().is_none()
                && matches!(
                    parsed.host_str(),
                    Some(
                        "accounts.google.com"
                            | "drive.google.com"
                            | "docs.google.com"
                            | "colab.research.google.com"
                    )
                ),
            "Untrusted Google Drive consent URL"
        );
        self.host
            .open_browser(parsed.as_str())
            .await
            .map_err(|_| anyhow!("Drive consent browser unavailable"))
    }
    async fn identity(&self, token: &str) -> Result<(String, String)> {
        let v =
            super::gateway::request_json(self.http.get(IDENTITY_URL).bearer_auth(token)).await?;
        ensure!(v["email_verified"] == true, "Unverified Google account");
        let subject = v["sub"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or_else(|| anyhow!("Missing Google subject"))?;
        let (name, domain) = v["email"]
            .as_str()
            .unwrap_or_default()
            .split_once('@')
            .ok_or_else(|| anyhow!("Invalid account email"))?;
        let first = name
            .chars()
            .next()
            .ok_or_else(|| anyhow!("Missing account name"))?;
        Ok((subject.to_owned(), format!("{first}***@{domain}")))
    }
    async fn check_colab_access(&self, token: &str) -> Result<()> {
        let req = self.http.get("https://colab.research.google.com/tun/m/assignments")
            .query(&[("authuser", "0")])
            .bearer_auth(token)
            .header("X-Colab-Client-Agent", "colab-cli");
        super::gateway::request_json(req).await.map_err(|_| AuthFailure(
            "Google 账号已认证，但当前授权无法读取 Colab 实例。请检查 Colab 权限、账号与网络代理。"
        ))?;
        Ok(())
    }
    async fn adc_session(&self, verify: bool) -> Result<Session> {
        let access = self.adc.token(self.proxy_url().as_deref()).await?;
        let (subject, masked_email) = self.identity(&access).await?;
        if verify { self.check_colab_access(&access).await?; }
        Ok(Session {
            access, expires: Instant::now() + Duration::from_secs(120), saved: None,
            subject, masked_email, method: "adc",
        })
    }
    async fn native(&self, interactive: bool, subject: Option<&str>) -> Result<Session> {
        let grant = self
            .host
            .native_grant(interactive)
            .await
            .map_err(|e| if e.is::<AuthFailure>() { e } else { AuthFailure("Android Google 授权未完成，请检查 Google Play 服务与发布签名。").into() })?;
        ensure!(
            grant.expires_in.as_secs() > 30 && grant.expires_in.as_secs() <= 86400,
            "Invalid native token expiration"
        );
        let (id, masked_email) = self.identity(&grant.access_token).await?;
        if interactive { self.check_colab_access(&grant.access_token).await?; }
        ensure!(
            subject.is_none_or(|s| s == id),
            "Account changed during refresh; reconnect explicitly"
        );
        Ok(Session {
            access: grant.access_token,
            expires: Instant::now() + grant.expires_in,
            saved: None,
            subject: id,
            masked_email,
            method: "native",
        })
    }
    async fn exchange(
        &self,
        config: &ClientConfig,
        mut args: Vec<(&str, &str)>,
        old: Option<&SavedGrant>,
    ) -> Result<Session> {
        let mut params = vec![("client_id", config.client_id.as_str())];
        if !config.client_secret.is_empty() {
            params.push(("client_secret", &config.client_secret));
        }
        params.append(&mut args);
        let doc = super::gateway::request_json(self.http.post(TOKEN_URL).form(&params)).await?;
        let access = doc["access_token"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or_else(|| anyhow!("Missing access token"))?;
        let expiry = doc["expires_in"]
            .as_u64()
            .filter(|s| (31..=86400).contains(s))
            .ok_or_else(|| anyhow!("Invalid access token lifetime"))?;
        let refresh = doc["refresh_token"]
            .as_str()
            .or_else(|| old.map(|o| o.refresh_token.as_str()))
            .filter(|s| !s.is_empty())
            .ok_or_else(|| anyhow!("Google did not grant offline access"))?;
        let (subject, masked_email) = self.identity(access).await?;
        if old.is_none() { self.check_colab_access(access).await?; }
        ensure!(
            old.is_none_or(|o| o.subject == subject && o.client_id == config.client_id),
            "OAuth refresh identity changed"
        );
        let saved = SavedGrant {
            client_id: config.client_id.clone(),
            refresh_token: refresh.into(),
            subject: subject.clone(),
            masked_email: masked_email.clone(),
        };
        let secret = Zeroizing::new(serde_json::to_string(&saved)?);
        self.host
            .save_secret(&secret)
            .await
            .map_err(|_| anyhow!("Credential store unavailable"))?;
        Ok(Session {
            access: Zeroizing::new(access.into()),
            expires: Instant::now() + Duration::from_secs(expiry),
            saved: Some(saved),
            subject,
            masked_email,
            method: "custom",
        })
    }
    async fn restore(&self, slot: &mut Option<Session>) -> Result<()> {
        if slot.is_some() { return Ok(()); }
        if self.host.uses_native_grants() {
            if let Some(subject) = self.host.load_secret().await? {
                if !subject.is_empty() && subject.len() <= 255 {
                    if let Ok(Ok(session)) = timeout(Duration::from_secs(20), self.native(false, Some(&subject))).await {
                        *slot = Some(session);
                    }
                }
            }
            return Ok(());
        }
        if self.adc.registered() && self.adc.available() {
            if let Ok(session) = self.adc_session(true).await {
                *slot = Some(session);
                return Ok(());
            }
        }
        if let Some(secret) = self
            .host
            .load_secret()
            .await
            .map_err(|_| anyhow!("Credential store unavailable"))?
        {
            let saved: SavedGrant =
                serde_json::from_str(&secret).map_err(|_| anyhow!("Invalid credential data"))?;
            ensure!(
                saved.client_id == self.config()?.client_id && !saved.refresh_token.is_empty(),
                "Invalid stored OAuth client"
            );
            *slot = Some(Session {
                access: Zeroizing::new(String::new()),
                expires: Instant::now(),
                subject: saved.subject.clone(),
                masked_email: saved.masked_email.clone(),
                saved: Some(saved),
                method: "custom",
            });
        }
        Ok(())
    }
    #[cfg(test)]
    pub(super) async fn seed_fixture_identity(&self, subject: &str) {
        *self.session.lock().await = Some(Session {
            access: Zeroizing::new("fixture-token".to_string()),
            expires: Instant::now() + Duration::from_secs(3600),
            saved: None,
            subject: subject.to_string(),
            masked_email: String::new(),
            method: "native",
        });
    }

    pub(super) async fn owner_hash(&self) -> Result<String> {
        let mut lock = self.session.lock().await;
        self.restore(&mut lock).await?;
        let subject = &lock
            .as_ref()
            .ok_or_else(|| anyhow!("Google login required for lease recovery"))?
            .subject;
        Ok(hex::encode(Sha256::digest(subject.as_bytes())))
    }
    fn status_details(&self) -> Value {
        json!({"authenticated": false, "driveMounted": false,
            "adcAvailable": self.adc.available(),
            "customClientConfigured": self.config().is_ok(),
            "loginPending": self.login_attempt.lock().unwrap().is_some()
        })
    }
    pub async fn status(&self, mounted: bool) -> Result<Value> {
        let mut details = self.status_details();
        if details["loginPending"] == true { return Ok(details); }
        let mut lock = self.session.lock().await;
        self.restore(&mut lock).await?;
        if let Some(s) = lock.as_ref() {
            // This is the verified binding, not the TTL of a cached bearer
            // token. access_token() refreshes under the bound subject before
            // any Google action; an expiring cache must not log the UI out.
            details["authenticated"] = json!(true);
            details["email"] = json!(s.masked_email);
            details["driveMounted"] = json!(mounted);
            details["authMethod"] = json!(s.method);
        }
        Ok(details)
    }
    pub async fn cancel_login(&self) {
        if let Some(token) = self.login_attempt.lock().unwrap().as_ref() { token.cancel(); }
        // Wait for browser listener/subprocess to be dropped before reporting.
        let _lock = self.session.lock().await;
    }
    pub async fn login_method(&self, method: &str) -> Result<()> {
        let cancel = CancellationToken::new();
        {
            let mut active = self.login_attempt.lock().unwrap();
            if active.is_some() { return Err(AuthFailure("已有 Google 授权正在等待，请先完成或取消。").into()); }
            *active = Some(cancel.clone());
        }
        struct Pending<'a>(&'a StdMutex<Option<CancellationToken>>);
        impl Drop for Pending<'_> {
            fn drop(&mut self) { self.0.lock().unwrap().take(); }
        }
        let mut slot = self.session.lock().await;
        let _pending = Pending(&self.login_attempt);
        let had_adc = self.adc.registered();
        let result = tokio::select! {
            biased;
            _ = cancel.cancelled() => Err(AuthFailure("已取消 Google 授权。").into()),
            result = timeout(Duration::from_secs(190), self.login_flow(method)) => {
                match result {
                    Ok(result) => result,
                    Err(_) => Err(AuthFailure("Google 授权超时，请关闭旧授权窗口后重新绑定。").into()),
                }
            }
        };
        match result {
            Ok(session) => {
                if session.method == "native" {
                    self.host.save_secret(&session.subject).await.map_err(|_| AuthFailure(
                        "无法保存 Google 授权状态。请检查 Android 系统凭据存储后重试。"
                    ))?;
                } else if session.method == "adc" {
                    self.adc.mark_bound().map_err(|_| AuthFailure(
                        "无法安全保存 Google CLI 的绑定状态。请检查应用数据目录权限。"
                    ))?;
                }
                *slot = Some(session);
                Ok(())
            }
            Err(error) => {
                if !had_adc { let _ = self.adc.clear(); }
                Err(error)
            }
        }
    }
    async fn login_flow(&self, method: &str) -> Result<Session> {
        if method == "auto" && self.host.uses_native_grants() {
            return self.native(true, None).await;
        }
        if method == "adc" || (method == "auto" && self.adc.available()) {
            if !self.adc.available() {
                return Err(AuthFailure("未找到官方 Google Cloud CLI (gcloud)。请安装后重启 BetterColab。").into());
            }
            if !self.adc.registered() {
                self.adc.login(self.proxy_url().as_deref()).await.map_err(|_| AuthFailure(
                    "Google Cloud CLI 未完成浏览器授权。请检查授权窗口、账号权限和网络代理。"
                ))?;
            }
            return self.adc_session(true).await.map_err(|e| {
                if e.is::<AuthFailure>() { e } else {
                    AuthFailure("Google Cloud CLI 已运行，但未能核实账号。请检查代理或退出并重新绑定。").into()
                }
            });
        }
        if cfg!(target_os = "android") && self.host.redirect_uri().is_none() {
            return Err(AuthFailure("此 Android 版本没有可用的 Google 原生授权。请检查 Google Play 服务及此版本的签名注册。").into());
        }
        if self.config().is_err() {
            return Err(AuthFailure("未找到官方 Google Cloud CLI (gcloud) 或已获 Colab 权限的自定义客户端。普通 Google 登录不等于 Colab 授权。").into());
        }
        self.login_custom().await.map_err(|e| {
            if e.is::<AuthFailure>() { e } else {
                AuthFailure("自定义 Google 授权未完成：请检查浏览器回调、代理和客户端的 Colab 权限。").into()
            }
        })
    }
    async fn login_custom(&self) -> Result<Session> {
        let config = self.config()?;
        let (redirect, listener) = if let Some(uri) = self.host.redirect_uri() {
            ensure!(valid_redirect(&uri), "Invalid registered redirect URI");
            (uri, None)
        } else {
            ensure!(
                !cfg!(target_os = "android"),
                "Android requires native authorization or an approved redirect"
            );
            let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
            (
                format!(
                    "http://127.0.0.1:{}/oauth2callback",
                    listener.local_addr()?.port()
                ),
                Some(listener),
            )
        };
        let mut random = [0u8; 96];
        OsRng
            .try_fill_bytes(&mut random)
            .map_err(|_| anyhow!("Random source unavailable"))?;
        let verifier = Zeroizing::new(B64.encode(&random[..64]));
        let state = B64.encode(&random[64..]);
        let url = auth_url(&config.client_id, &redirect, &verifier, &state)?;
        let code = timeout(Duration::from_secs(180), async {
            self.host
                .open_browser(url.as_str())
                .await
                .map_err(|_| anyhow!("Cannot open Google authorization"))?;
            if let Some(listener) = listener {
                loop {
                    let (stream, _) = listener.accept().await?;
                    match timeout(
                        Duration::from_secs(4),
                        http_callback(stream, &redirect, &state),
                    )
                    .await
                    {
                        Ok(Ok(Some(code))) => break Ok(code),
                        Ok(Err(_)) => bail!("Google consent denied"),
                        _ => continue,
                    }
                }
            } else {
                let actual = self
                    .host
                    .receive_redirect()
                    .await
                    .map_err(|_| anyhow!("Google redirect not received"))?;
                callback_code(&actual, &redirect, &state)?
                    .ok_or_else(|| anyhow!("OAuth state or callback mismatch"))
            }
        })
        .await??;
        self.exchange(
                &config,
                vec![
                    ("code", &code),
                    ("code_verifier", &verifier),
                    ("grant_type", "authorization_code"),
                    ("redirect_uri", &redirect),
                ],
                None,
            )
            .await
    }
    pub async fn access_token(&self) -> Result<Zeroizing<String>> {
        let mut lock = self.session.lock().await;
        self.restore(&mut lock).await?;
        let current = lock
            .as_ref()
            .ok_or_else(|| anyhow!("Google login required"))?;
        if current.expires > Instant::now() + Duration::from_secs(30) {
            return Ok(current.access.clone());
        }
        let next = if current.method == "adc" {
            let next = self.adc_session(false).await?;
            ensure!(next.subject == current.subject, "Google account changed; reconnect explicitly");
            next
        } else if let Some(saved) = &current.saved {
            let config = self.config()?;
            ensure!(
                config.client_id == saved.client_id,
                "OAuth client has changed"
            );
            self.exchange(
                &config,
                vec![
                    ("refresh_token", &saved.refresh_token),
                    ("grant_type", "refresh_token"),
                ],
                Some(saved),
            )
            .await?
        } else {
            timeout(
                Duration::from_secs(30),
                self.native(false, Some(&current.subject)),
            )
            .await??
        };
        let token = next.access.clone();
        *lock = Some(next);
        Ok(token)
    }
    pub async fn logout(&self) -> Result<()> {
        let mut lock = self.session.lock().await;
        self.host
            .clear_secret()
            .await
            .map_err(|_| anyhow!("Could not clear secure credentials"))?;
        self.adc.clear()?;
        lock.take();
        Ok(())
    }
}

fn valid_redirect(uri: &str) -> bool {
    Url::parse(uri).is_ok_and(|u| {
        u.scheme().contains('.')
            && u.host().is_none()
            && u.path().starts_with('/')
            && u.query().is_none()
            && u.fragment().is_none()
            && u.as_str() == uri
    })
}
fn auth_url(client: &str, redirect: &str, verifier: &str, state: &str) -> Result<Url> {
    Ok(Url::parse_with_params(
        OAUTH_URL,
        &[
            ("client_id", client),
            ("redirect_uri", redirect),
            ("response_type", "code"),
            ("scope", GOOGLE_SCOPES),
            ("state", state),
            ("code_challenge_method", "S256"),
            (
                "code_challenge",
                &B64.encode(Sha256::digest(verifier.as_bytes())),
            ),
            ("access_type", "offline"),
            ("prompt", "consent select_account"),
        ],
    )?)
}
fn callback_code(actual: &str, expected: &str, state: &str) -> Result<Option<String>> {
    if actual.len() > 16384 || actual.split_once('?').map(|p| p.0) != Some(expected) {
        return Ok(None);
    }
    let Ok(parsed) = Url::parse(actual) else {
        return Ok(None);
    };
    if parsed.fragment().is_some() {
        return Ok(None);
    }
    let mut params = std::collections::HashMap::new();
    for (key, val) in parsed.query_pairs() {
        if params.insert(key, val).is_some() || params.len() > 20 {
            return Ok(None);
        }
    }
    if params.get("state").map(|s| s.as_ref()) != Some(state) {
        return Ok(None);
    }
    ensure!(!params.contains_key("error"), "OAuth authorization denied");
    Ok(params
        .get("code")
        .filter(|s| !s.is_empty() && s.len() <= 4096)
        .map(|s| s.to_string()))
}
async fn http_callback(
    mut stream: TcpStream,
    redirect: &str,
    state: &str,
) -> Result<Option<String>> {
    let mut data = [0; 16384];
    let mut n = 0;
    while n < data.len() && !data[..n].windows(4).any(|w| w == b"\r\n\r\n") {
        let Ok(len) = stream.read(&mut data[n..]).await else {
            return Ok(None);
        };
        if len == 0 {
            return Ok(None);
        }
        n += len;
    }
    let Ok(request) = std::str::from_utf8(&data[..n]) else {
        return Ok(None);
    };
    let Some((head, _)) = request.split_once("\r\n\r\n") else {
        return Ok(None);
    };
    let Some(target) = head
        .lines()
        .next()
        .and_then(|s| s.strip_prefix("GET "))
        .and_then(|s| s.strip_suffix(" HTTP/1.1"))
    else {
        return Ok(None);
    };
    let authority = redirect
        .trim_start_matches("http://")
        .split('/')
        .next()
        .unwrap_or_default();
    let hosts: Vec<_> = head
        .lines()
        .filter_map(|s| s.split_once(':'))
        .filter(|(k, _)| k.eq_ignore_ascii_case("host"))
        .map(|(_, v)| v.trim())
        .collect();
    if hosts != [authority] {
        return Ok(None);
    }
    let result = callback_code(&format!("http://{authority}{target}"), redirect, state);
    let (status, body) = if matches!(result, Ok(Some(_))) {
        ("200 OK", "Consent received. You may close this tab.")
    } else {
        ("400 Bad Request", "Invalid callback or denied consent.")
    };
    let response=format!("HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",body.len());
    let _ = stream.write_all(response.as_bytes()).await;
    result
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rfc7636_vector_and_callback_state() {
        let uri = "com.example.better:/oauth";
        let verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk";
        let url = auth_url("installed", uri, verifier, "correct").unwrap();
        assert_eq!(
            url.query_pairs()
                .find(|p| p.0 == "code_challenge")
                .unwrap()
                .1,
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        );
        assert!(!url.as_str().contains(verifier));
        assert_eq!(
            callback_code(&format!("{uri}?state=correct&code=a%2Bb"), uri, "correct")
                .unwrap()
                .as_deref(),
            Some("a+b")
        );
        for query in [
            "state=other&code=x",
            "state=correct&state=other&code=x",
            "state=correct&code=ok#x",
            "state=correct&code=",
        ] {
            assert!(callback_code(&format!("{uri}?{query}"), uri, "correct")
                .unwrap()
                .is_none());
        }
        assert!(valid_redirect(uri));
        assert!(!valid_redirect("https://example.com"));
    }
    #[tokio::test]
    async fn cached_token_expiry_does_not_sign_out_verified_binding() {
        let dir = tempfile::tempdir().unwrap();
        let gateway = super::super::gateway::Gateway::new(dir.path(), Arc::new(SessionPlatform)).unwrap();
        let auth = &gateway.auth;
        *auth.session.lock().await = Some(Session {
            access: Zeroizing::new("offline token fixture".into()),
            expires: Instant::now(),
            saved: None,
            subject: "offline subject".into(),
            masked_email: "p***@example.com".into(),
            method: "native",
        });
        let status = auth.status(false).await.unwrap();
        assert_eq!(status["authenticated"], true);
        assert_eq!(status["authMethod"], "native");
        assert!(status.get("access").is_none());
    }
    #[tokio::test]
    async fn oauth_loopback_callback_does_not_echo_the_code() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let req =
            format!("GET /oauth2callback?state=test&code=private HTTP/1.1\r\nHost: {addr}\r\n\r\n");
        let peer = tokio::spawn(async move {
            let mut stream = TcpStream::connect(addr).await.unwrap();
            stream.write_all(req.as_bytes()).await.unwrap();
            let mut response = String::new();
            stream.read_to_string(&mut response).await.unwrap();
            assert!(response.contains("200 OK") && !response.contains("private"));
        });
        let (stream, _) = listener.accept().await.unwrap();
        assert_eq!(
            http_callback(stream, &format!("http://{addr}/oauth2callback"), "test")
                .await
                .unwrap()
                .unwrap(),
            "private"
        );
        peer.await.unwrap();
    }
}
