//! Invoke Google's supported ADC CLI; no bundled client credentials or global
//! Chrome, CLI, or keyring access. Only this application's ADC directory.
use anyhow::{bail, ensure, Result};
use std::{
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::{process::Command, time::timeout};
use zeroize::Zeroizing;

const SCOPES: &str = concat!(
    "openid,https://www.googleapis.com/auth/cloud-platform,",
    "https://www.googleapis.com/auth/userinfo.email,",
    "https://www.googleapis.com/auth/colaboratory"
);

pub(super) struct Adc {
    config: PathBuf,
}
impl Adc {
    pub fn new(dir: &Path) -> Self {
        Self { config: dir.join("gcloud-adc") }
    }
    fn executable() -> Option<PathBuf> {
        if cfg!(target_os = "android") {
            return None;
        }
        let path = std::env::var_os("PATH")?;
        std::env::split_paths(&path)
            .filter(|dir| dir.is_absolute())
            .flat_map(|dir| {
                if cfg!(windows) {
                    vec![dir.join("gcloud.cmd"), dir.join("gcloud.exe")]
                } else {
                    vec![dir.join("gcloud")]
                }
            })
            .find(|path| path.is_file())
    }
    pub fn available(&self) -> bool {
        Self::executable().is_some()
    }
    fn file(&self) -> PathBuf {
        self.config.join("application_default_credentials.json")
    }
    fn safe_dir(&self) -> bool {
        std::fs::symlink_metadata(&self.config)
            .is_ok_and(|m| m.is_dir() && !m.file_type().is_symlink())
    }
    pub fn has_credentials(&self) -> bool {
        self.safe_dir() && std::fs::symlink_metadata(self.file())
            .is_ok_and(|m| m.is_file() && !m.file_type().is_symlink())
    }
    fn binding(&self) -> PathBuf { self.config.join("verified-binding") }
    pub fn registered(&self) -> bool {
        self.has_credentials() && std::fs::symlink_metadata(self.binding())
            .is_ok_and(|m| m.is_file() && !m.file_type().is_symlink() && m.len() == 0)
    }
    pub fn mark_bound(&self) -> Result<()> {
        ensure!(self.has_credentials(), "Google CLI credential file is missing");
        if !self.registered() {
            std::fs::OpenOptions::new().write(true).create_new(true).open(self.binding())?;
        }
        Ok(())
    }
    pub fn clear(&self) -> Result<()> {
        if self.safe_dir() && std::fs::symlink_metadata(self.binding()).is_ok_and(|m| m.is_file()) {
            std::fs::remove_file(self.binding())?;
        }
        if self.has_credentials() {
            std::fs::remove_file(self.file())?;
        }
        Ok(())
    }
    async fn run(&self, args: &[&str], duration: Duration, proxy: Option<&str>) -> Result<Zeroizing<String>> {
        let Some(executable) = Self::executable() else {
            bail!("未找到官方 Google Cloud CLI (gcloud)。请安装后重新打开 BetterColab，再绑定账号。");
        };
        if !self.config.exists() {
            let mut_builder = std::fs::DirBuilder::new();
            #[cfg(unix)]
            let mut_builder = {
                use std::os::unix::fs::DirBuilderExt;
                let mut builder = mut_builder;
                builder.mode(0o700);
                builder
            };
            mut_builder.create(&self.config)?;
        }
        ensure!(self.safe_dir(), "本地 Google 凭据目录不是安全的应用目录。");
        if self.file().symlink_metadata().is_ok() && !self.has_credentials() {
            bail!("本地 Google 凭据文件不是普通文件，已停止。");
        }
        let mut cmd = Command::new(executable);
        cmd.args(["auth", "application-default"])
            .args(args)
            .env_remove("GOOGLE_APPLICATION_CREDENTIALS")
            .env_remove("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE")
            .env_remove("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE")
            .env_remove("CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT")
            .env_remove("CLOUDSDK_AUTH_LOGIN_CONFIG_FILE")
            .env_remove("CLOUDSDK_CORE_LOG_HTTP")
            .env("CLOUDSDK_CORE_DISABLE_FILE_LOGGING", "true")
            .env("CLOUDSDK_CONFIG", &self.config)
            .current_dir(&self.config)
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .stdout(Stdio::piped())
            .kill_on_drop(true);
        let no_proxy = std::env::var("NO_PROXY").or_else(|_| std::env::var("no_proxy")).unwrap_or_default();
        let no_proxy = format!("127.0.0.1,localhost,::1,{no_proxy}");
        cmd.env("NO_PROXY", &no_proxy).env("no_proxy", &no_proxy);
        if let Some(proxy) = proxy.filter(|s| !s.is_empty()) {
            cmd.env("HTTP_PROXY", proxy).env("HTTPS_PROXY", proxy)
                .env("http_proxy", proxy).env("https_proxy", proxy);
        }
        let output = timeout(duration, cmd.output()).await
            .map_err(|_| anyhow::anyhow!("等待 Google CLI 授权超时，请关闭旧窗口后重试。"))?
            .map_err(|_| anyhow::anyhow!("无法启动 Google Cloud CLI，请检查安装和系统代理。"))?;
        ensure!(
            output.status.success(),
            "官方 Google CLI 未完成授权。请检查浏览器中的同意页、账号权限及代理。"
        );
        let stdout = Zeroizing::new(String::from_utf8(output.stdout)
            .map_err(|_| anyhow::anyhow!("Google CLI 返回了无效格式。"))?);
        Ok(stdout)
    }
    pub async fn login(&self, proxy: Option<&str>) -> Result<()> {
        self.run(
            &["login", "--disable-quota-project", "--scopes", SCOPES, "--quiet"],
            Duration::from_secs(165),
            proxy,
        ).await?;
        ensure!(self.has_credentials(), "Google CLI 没有写入 BetterColab 的授权结果。");
        Ok(())
    }
    pub async fn token(&self, proxy: Option<&str>) -> Result<Zeroizing<String>> {
        ensure!(self.has_credentials(), "请先通过 Google Cloud CLI 在 BetterColab 中登录。");
        let out = self.run(
            &["print-access-token", "--quiet"],
            Duration::from_secs(22),
            proxy,
        ).await?;
        let token = out.trim();
        ensure!(token.len() >= 16 && token.len() <= 16384
            && token.bytes().all(|b| b.is_ascii_graphic()),
            "Google CLI 返回了无效的访问令牌。");
        Ok(Zeroizing::new(token.to_owned()))
    }
}


#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn a_late_cli_write_does_not_bind_without_explicit_verified_marker() {
        let dir = tempfile::tempdir().unwrap();
        let adc = Adc::new(dir.path());
        std::fs::create_dir(&adc.config).unwrap();
        std::fs::write(adc.file(), b"fixture, not a token").unwrap();
        assert!(adc.has_credentials());
        assert!(!adc.registered());
        adc.mark_bound().unwrap();
        assert!(adc.registered());
        adc.clear().unwrap();
        // A system browser or child process finishing after cancellation cannot revive a login.
        std::fs::write(adc.file(), b"fixture, not a token").unwrap();
        assert!(!adc.registered());
    }
}
