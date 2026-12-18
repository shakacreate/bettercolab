//! Native Colab transport. The host owns any secure token store and Android
//! activity. This module never passes Google credentials to remote commands.
mod adc;
mod auth;
mod gateway;
mod http;
pub(crate) use self::http::validate_proxy;
mod journal;
mod ssh;
use anyhow::{anyhow, bail, ensure, Result};
use async_trait::async_trait;
pub use auth::{NativeGrant, OAuthPlatform, SessionPlatform, GOOGLE_SCOPES};
pub use auth::AuthFailure;
use gateway::{Assignment, Gateway};
use serde_json::{json, Value};
use std::{
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::{sync::Mutex, time::timeout};

/// Commands here are only for the authenticated Colab VM. Never bind this
/// trait directly to untrusted HTTP requests or expose a generic shell route.
#[async_trait]
pub trait Transport: Send + Sync {
    fn set_proxy(&self, value: &str) -> Result<()> { validate_proxy(value) }
    fn ready(&self) -> bool {
        false
    }
    async fn auth_status(&self) -> Result<Value> {
        Ok(json!({"authenticated":false,"driveMounted":false}))
    }
    async fn login(&self) -> Result<Value> {
        bail!("Google login unavailable")
    }
    async fn login_with_method(&self, _method: &str) -> Result<Value> {
        self.login().await
    }
    async fn cancel_login(&self) -> Result<Value> {
        self.auth_status().await
    }
    async fn logout(&self) -> Result<()> {
        bail!("Google logout unavailable")
    }
    async fn connect(&self, _gpu_tier: &str, _high_mem: bool) -> Result<Value> {
        bail!("Colab unavailable")
    }
    async fn disconnect(&self) -> Result<()> {
        bail!("Colab unavailable")
    }
    async fn sample(&self) -> Result<Value> {
        bail!("Colab unavailable")
    }
    async fn exec(&self, _command: &str) -> Result<String> {
        bail!("SSH unavailable")
    }
    async fn get(&self, _remote: &str, _local: &Path) -> Result<u64> {
        bail!("SFTP unavailable")
    }
    async fn forward(&self, _port: u16) -> Result<u16> {
        bail!("SSH forwarding unavailable")
    }
}

pub struct GoogleTransport {
    gateway: Gateway,
    op: Mutex<()>,
    instance: Mutex<Option<Arc<Assignment>>>,
    mounted: AtomicBool,
}

impl GoogleTransport {
    pub fn new(state_dir: &Path) -> Result<Self> {
        Self::with_platform(state_dir, Arc::new(SessionPlatform))
    }
    /// Inject a native consent handler/secret vault without changing any REST
    /// fields. Android must use an approved mobile authorization integration.
    pub fn with_platform(state_dir: &Path, platform: Arc<dyn OAuthPlatform>) -> Result<Self> {
        Ok(Self {
            gateway: Gateway::new(state_dir, platform)?,
            op: Mutex::new(()),
            instance: Mutex::new(None),
            mounted: AtomicBool::new(false),
        })
    }

    async fn active(&self) -> Result<Arc<Assignment>> {
        self.instance
            .lock()
            .await
            .clone()
            .ok_or_else(|| anyhow!("Colab runtime not connected"))
    }
    async fn release(&self) -> Result<()> {
        let current = self.instance.lock().await.clone();
        self.mounted.store(false, Ordering::Release);
        if let Some(vm) = current {
            vm.ssh.stop();
            self.gateway.release(&vm.endpoint).await?;
            self.gateway.finish_lease().await?;
            self.gateway.acknowledge().await;
            self.instance.lock().await.take();
        } else {
            self.gateway.reconcile_and_release().await?;
        }
        Ok(())
    }
    async fn snapshot(&self, vm: &Assignment) -> Result<Value> {
        let (metrics, (remaining, rate)) = tokio::try_join!(
            vm.ssh.exec(&self.gateway, vm, STATS),
            self.gateway.credits()
        )?;
        parse_metrics(&metrics, &vm.gpu, remaining, rate)
    }
    async fn setup(&self, vm: &Assignment) -> Result<Value> {
        vm.ssh.authenticate(&self.gateway, vm).await?;
        let metrics = self.snapshot(vm).await?;
        let name = metrics["gpuName"]
            .as_str()
            .unwrap_or_default()
            .to_ascii_uppercase();
        let gb = metrics["vramTotalGb"].as_f64().unwrap_or_default();
        let matches = match vm.gpu.as_str() {
            "A100_40G" => name.contains("A100") && (35.0..60.0).contains(&gb),
            "A100_80G" => name.contains("A100") && gb >= 70.,
            "G4" => name.contains("RTX PRO 6000") || name.contains("G4"),
            "AUTO" => true,
            tier => name.contains(tier),
        };
        ensure!(matches, "Assigned GPU does not match the selected tier");
        self.gateway.mount(vm).await?;
        let stats = self.snapshot(vm).await?;
        ensure!(
            stats["driveTotalGb"].as_f64().unwrap_or_default() > 0.,
            "Drive mount unavailable from SSH"
        );
        self.mounted.store(true, Ordering::Release);
        Ok(stats)
    }
}

#[async_trait]
impl Transport for GoogleTransport {
    fn set_proxy(&self, value: &str) -> Result<()> { self.gateway.set_proxy(value) }
    fn ready(&self) -> bool {
        self.gateway.auth.ready()
    }
    async fn auth_status(&self) -> Result<Value> {
        self.gateway
            .auth
            .status(self.mounted.load(Ordering::Acquire))
            .await
    }
    async fn login(&self) -> Result<Value> {
        self.login_with_method("auto").await
    }
    async fn login_with_method(&self, method: &str) -> Result<Value> {
        let _op = self.op.lock().await;
        ensure!(
            self.instance.lock().await.is_none() && !self.gateway.pending().await,
            "Disconnect current Colab assignment before changing Google accounts"
        );
        self.gateway.auth.login_method(method).await?;
        self.auth_status().await
    }
    async fn cancel_login(&self) -> Result<Value> {
        self.gateway.auth.cancel_login().await;
        self.auth_status().await
    }
    async fn logout(&self) -> Result<()> {
        let _op = self.op.lock().await;
        self.release().await?;
        self.gateway.auth.logout().await
    }
    async fn connect(&self, gpu_tier: &str, high_mem: bool) -> Result<Value> {
        let _op = self.op.lock().await;
        ensure!(
            self.instance.lock().await.is_none(),
            "Disconnect the current Colab assignment first"
        );
        // Do not POST a fresh allocation before the previous one, if any,
        // is confirmed released under the original Google identity.
        self.gateway.reconcile_and_release().await?;
        ensure!(
            self.gateway.credits().await?.0 > 0.0,
            "No available compute units for Colab SSH"
        );
        let vm = match self.gateway.allocate(gpu_tier, high_mem).await {
            Ok(vm) => Arc::new(vm),
            Err(e) => {
                if self.gateway.reconcile_and_release().await.is_err() {
                    bail!("Colab allocation outcome uncertain: retry disconnect before requesting another runtime");
                }
                return Err(e);
            }
        };
        *self.instance.lock().await = Some(vm.clone());
        self.gateway.acknowledge().await;
        let setup = timeout(Duration::from_secs(300), self.setup(&vm))
            .await
            .unwrap_or_else(|_| Err(anyhow!("Runtime bootstrap timed out")));
        if setup.is_err() && self.release().await.is_err() {
            bail!("Setup failed; Google did not confirm release. Retry disconnect to avoid further compute charges")
        }
        setup
    }
    async fn disconnect(&self) -> Result<()> {
        let _op = self.op.lock().await;
        self.release().await
    }
    async fn sample(&self) -> Result<Value> {
        let vm = self.active().await?;
        let value = timeout(Duration::from_secs(15), self.snapshot(&vm)).await??;
        if self.mounted.load(Ordering::Acquire)
            && value["driveTotalGb"].as_f64().unwrap_or_default() <= 0.
        {
            self.mounted.store(false, Ordering::Release);
            bail!("Drive is no longer mounted")
        }
        Ok(value)
    }
    async fn exec(&self, command: &str) -> Result<String> {
        let vm = self.active().await?;
        vm.ssh.exec(&self.gateway, &vm, command).await
    }
    async fn get(&self, remote: &str, local: &Path) -> Result<u64> {
        let vm = self.active().await?;
        vm.ssh.get(&self.gateway, &vm, remote, local).await
    }
    async fn forward(&self, port: u16) -> Result<u16> {
        let vm = self.active().await?;
        vm.ssh.forward(&self.gateway, &vm, port).await
    }
}

// This static shell code runs on the authenticated Linux guest, not on the
// phone or desktop. Do not report the root filesystem as a mounted Drive.
const STATS: &str = r#"set -eu
export LC_ALL=C
nvidia-smi --query-gpu=name,memory.total,memory.used --format=csv,noheader,nounits | head -n1
awk '/^MemTotal:/ {t=$2} /^MemAvailable:/ {a=$2} END {printf "%.0f %.0f\n",t,t-a}' /proc/meminfo
if mountpoint -q /content/drive && test -d /content/drive/MyDrive; then
    df --output=size,used -B1 /content/drive | tail -n1
else
    echo '0 0'
fi"#;

fn parse_metrics(raw: &str, tier: &str, remaining: f64, rate: f64) -> Result<Value> {
    fn pair(text: &str, scale: f64) -> Result<(f64, f64)> {
        let mut fields = text.split_whitespace();
        let total = fields.next().unwrap_or_default().parse::<u64>()?;
        let used = fields.next().unwrap_or_default().parse::<u64>()?;
        ensure!(
            used <= total && fields.next().is_none(),
            "Invalid Colab memory counters"
        );
        Ok((total as f64 / scale, used as f64 / scale))
    }
    let mut lines = raw.lines();
    let mut fields = lines.next().unwrap_or_default().rsplitn(3, ',');
    let used = fields.next().unwrap_or_default().trim();
    let total = fields.next().unwrap_or_default().trim();
    let name = fields.next().unwrap_or_default().trim();
    ensure!(!name.is_empty() && name.len() <= 128, "Missing GPU name");
    let gpu = pair(&format!("{total} {used}"), 1024.)?;
    let ram = pair(lines.next().unwrap_or_default(), 1048576.)?;
    let drive = pair(lines.next().unwrap_or_default(), 1073741824.)?;
    ensure!(gpu.0 > 0. && ram.0 > 0., "Invalid Colab hardware counters");
    Ok(
        json!({"gpuTier":tier,"gpuName":name,"vramTotalGb":gpu.0,"vramUsedGb":gpu.1,
        "ramTotalGb":ram.0,"ramUsedGb":ram.1,"driveTotalGb":drive.0,"driveUsedGb":drive.1,
        "cuRemaining":remaining,"cuBurnRatePerHour":rate}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn gpu_telemetry_converts_units_and_rejects_corruption() {
        let s = parse_metrics(
            "NVIDIA A100-SXM4-40GB, 40960, 512\n2097152 1048576\n4294967296 1073741824\n",
            "A100_40G",
            42.,
            1.2,
        )
        .unwrap();
        assert_eq!(s["vramTotalGb"], 40.);
        assert_eq!(s["driveUsedGb"], 1.);
        assert_eq!(s["ramUsedGb"], 1.);
        assert!(parse_metrics("T4, 8, 10\n99 99\n0 0", "T4", 1., 1.).is_err());
    }
}
