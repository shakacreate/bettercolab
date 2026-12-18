//! A single serialized VM mutation lane, independent of the HTTP adapter.
//! Read operations and ordinary WS subscriptions never renew a billable lease.
//! The explicit text heartbeat, a running operation, and generation do.
mod catalog;
mod jobs;
mod maintenance;
mod runtime;
mod workflow;

use crate::models;
use crate::transport::{GoogleTransport, Transport};
use anyhow::{ensure, Context};
use chrono::{SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, MutexGuard},
};
use tokio::{
    sync::{broadcast, Mutex as AsyncMutex, OwnedMutexGuard},
    time::{Duration, Instant},
};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

pub type Emitter = Arc<dyn Fn(Value) + Send + Sync>;
type Reply = (u16, Value);
type Response = Result<Reply, Reply>;
fn bad(code: u16) -> Reply {
    (code, Value::Null)
}
fn ok(v: Value) -> Response {
    Ok((200, v))
}
fn now() -> String {
    Utc::now().to_rfc3339_opts(SecondsFormat::Millis, true)
}
fn uuid() -> String {
    Uuid::new_v4().to_string()
}

/// Injection seam used to exercise the actual orchestration and HTTP gates with
/// a deterministic Drive and VM. Production always uses the Rust SSH transport.
#[async_trait::async_trait]
pub trait Backend: Send + Sync + 'static {
    fn set_proxy(&self, value:&str) -> anyhow::Result<()> { crate::transport::validate_proxy(value) }
    async fn preflight(&self, _input: &Value) -> anyhow::Result<()> {
        Ok(())
    }
    async fn run(&self, op: &str, input: &Value, emit: Emitter) -> anyhow::Result<Value>;
}

struct Native(Arc<dyn Transport>);

#[async_trait::async_trait]
impl Backend for Native {
    fn set_proxy(&self, value:&str) -> anyhow::Result<()> { self.0.set_proxy(value) }
    async fn preflight(&self, input: &Value) -> anyhow::Result<()> {
        crate::deploy::run(&*self.0, "preflight", input, Arc::new(|_| {})).await?;
        Ok(())
    }
    async fn run(&self, op: &str, input: &Value, emit: Emitter) -> anyhow::Result<Value> {
        let t = &*self.0;
        match op {
            "ready" => Ok(json!(t.ready())),
            "auth_status" => t.auth_status().await,
            "login" => t.login_with_method(input["method"].as_str().unwrap_or("auto")).await,
            "cancel_login" => t.cancel_login().await,
            "logout" => {
                t.logout().await?;
                Ok(Value::Null)
            }
            "connect" => {
                t.connect(
                    input["gpuTier"].as_str().context("gpuTier")?,
                    input["highMem"].as_bool().unwrap_or(true),
                )
                .await
            }
            "disconnect" => {
                t.disconnect().await?;
                Ok(Value::Null)
            }
            "sample" => t.sample().await,
            _ => crate::deploy::run(t, op, input, emit).await,
        }
    }
}
#[derive(Clone)]
pub struct Service(Arc<Inner>);
struct Inner {
    state_dir: PathBuf,
    models: Vec<Value>,
    backend: Arc<dyn Backend>,
    tx: broadcast::Sender<Value>,
    lane: Arc<AsyncMutex<()>>,
    shutdown: CancellationToken,
    memory: Mutex<Memory>,
}

struct Memory {
    config: Value,
    runtime: Value,
    checks: Value,
    pipeline: Value,
    logs: VecDeque<Value>,
    jobs: VecDeque<Value>,
    pending: VecDeque<jobs::Queued>,
    cancellations: std::collections::HashMap<String, CancellationToken>,
    active: bool,
    touched: Instant,
    epoch: u64,
    sampling: bool,
    warned_sample: bool,
}
struct Lease {
    service: Service,
    _guard: OwnedMutexGuard<()>,
}
impl Drop for Lease {
    fn drop(&mut self) {
        let mut m = self.service.memory();
        m.touched = Instant::now();
        m.active = false;
    }
}

fn valid_config(v: &Value) -> anyhow::Result<()> {
    let c = models::AppConfig::deserialize(v)?;
    crate::transport::validate_proxy(c.network_proxy_url.as_deref().unwrap_or(""))?;
    let root = c.drive_models_root.trim_end_matches('/');
    let dir = root.strip_prefix("/content/drive/").unwrap_or(root);
    ensure!(
        (dir == "MyDrive" || dir.starts_with("MyDrive/"))
            && dir.split('/').all(|p| !matches!(p, "" | "." | "..")
                && !p.contains('\\')
                && !p.chars().any(char::is_control)),
        "expected a path inside MyDrive"
    );
    ensure!(
        (1..=i64::MAX / 60).contains(&c.idle_timeout_minutes),
        "invalid idle timeout"
    );
    ensure!(
        Path::new(&c.local_output_dir).is_absolute() && !c.local_output_dir.contains('\0'),
        "expected an absolute output path"
    );
    models::GpuTier::deserialize(&v["preferredGpuTier"])?;
    Ok(())
}
fn save_json(path: &Path, v: &Value) -> anyhow::Result<()> {
    use std::io::Write;
    let mut file = tempfile::NamedTempFile::new_in(path.parent().context("settings parent")?)?;
    serde_json::to_writer_pretty(&mut file, v)?;
    file.flush()?;
    file.as_file().sync_all()?;
    file.persist(path)?;
    Ok(())
}

impl Service {
    pub async fn new(state_dir: PathBuf, catalog_json: &str) -> anyhow::Result<Self> {
        crate::install_tls_provider()?;
        let transport = GoogleTransport::new(&state_dir)?;
        Self::with_transport(state_dir, catalog_json, Arc::new(transport)).await
    }
    pub async fn with_transport(
        state_dir: PathBuf,
        catalog_json: &str,
        transport: Arc<dyn Transport>,
    ) -> anyhow::Result<Self> {
        Self::with_backend(state_dir, catalog_json, Arc::new(Native(transport))).await
    }
    pub async fn with_backend(
        state_dir: PathBuf,
        catalog_json: &str,
        backend: Arc<dyn Backend>,
    ) -> anyhow::Result<Self> {
        crate::install_tls_provider()?;
        let models = catalog::parse(catalog_json)?;
        ensure!(
            state_dir.is_absolute() && state_dir.to_str().is_some(),
            "state directory must be an absolute UTF-8 path"
        );
        tokio::fs::create_dir_all(&state_dir).await?;
        let config = match tokio::fs::read(state_dir.join("config.json")).await {
            Ok(v) => serde_json::from_slice::<Value>(&v)?,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => json!({
                "driveModelsRoot":"/content/drive/MyDrive/BetterColab/models",
                "localOutputDir":state_dir.join("outputs"), "backupToDrive":false,
                "defaultModelId":models[0]["id"],"defaultVariantId":models[0]["variants"][0]["id"],
                "preferredGpuTier":"AUTO","idleTimeoutMinutes":30,"onboardingCompleted":false}),
            Err(e) => return Err(e.into()),
        };
        valid_config(&config)?;
        backend.set_proxy(config["networkProxyUrl"].as_str().unwrap_or(""))?;
        let svc = Self(Arc::new(Inner {
            state_dir,
            models,
            backend,
            tx: broadcast::channel(512).0,
            lane: Arc::new(AsyncMutex::new(())),
            shutdown: CancellationToken::new(),
            memory: Mutex::new(Memory {
                config,
                runtime: runtime::fresh(),
                checks: json!({}),
                pipeline: workflow::initial(),
                logs: VecDeque::new(),
                jobs: VecDeque::new(),
                pending: VecDeque::new(),
                cancellations: Default::default(),
                active: false,
                touched: Instant::now(),
                epoch: 0,
                sampling: false,
                warned_sample: false,
            }),
        }));
        svc.start_ticker();
        Ok(svc)
    }
    pub(crate) fn shutdown_token(&self) -> CancellationToken {
        self.0.shutdown.clone()
    }
    pub fn subscribe(&self) -> broadcast::Receiver<Value> {
        self.0.tx.subscribe()
    }
    fn memory(&self) -> MutexGuard<'_, Memory> {
        self.0
            .memory
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }
    fn lease(&self) -> Result<Lease, Reply> {
        let guard = self.0.lane.clone().try_lock_owned().map_err(|_| bad(423))?;
        let mut m = self.memory();
        if !m.cancellations.is_empty() || self.0.shutdown.is_cancelled() {
            return Err(bad(423));
        }
        m.active = true;
        m.touched = Instant::now();
        Ok(Lease {
            service: self.clone(),
            _guard: guard,
        })
    }
    fn emit(&self, kind: &str, payload: Value) {
        let event = json!({"type":kind,"timestamp":now(),"payload":payload});
        if models::valid_event(&event) {
            let _ = self.0.tx.send(event);
        }
    }
    fn log(&self, level: &str, source: &str, message: &str) {
        // Never log provider error bodies, commands, request params, URLs or tokens.
        let entry =
            json!({"id":uuid(),"timestamp":now(),"level":level,"source":source,"message":message});
        {
            let mut m = self.memory();
            if m.logs.len() >= 1000 {
                m.logs.pop_front();
            }
            m.logs.push_back(entry.clone());
        }
        self.emit("log.entry", entry);
    }
    fn emitter(&self) -> Emitter {
        let weak = Arc::downgrade(&self.0);
        Arc::new(move |e| {
            if !models::valid_event(&e) {
                return;
            }
            let Some(inner) = weak.upgrade() else {
                return;
            };
            let service = Service(inner);
            match e["type"].as_str() {
                Some("job.progress") => {
                    let p = &e["payload"];
                    let mut m = service.memory();
                    let Some(j) = m
                        .jobs
                        .iter_mut()
                        .find(|j| j["id"] == p["jobId"] && j["status"] == "running")
                    else {
                        return;
                    };
                    for f in ["progress", "stepLabel", "etaSeconds"] {
                        if let Some(v) = p.get(f) {
                            j[f] = v.clone();
                        }
                    }
                }
                Some("download.progress") => (),
                // The service owns state, logging, terminal notifications and gates.
                _ => return,
            }
            let _ = service.0.tx.send(e);
        })
    }
    async fn run(&self, op: &str, input: &Value) -> Result<Value, Reply> {
        self.0
            .backend
            .run(op, input, self.emitter())
            .await
            .map_err(|err| {
                let action = match op {
                    "login" | "cancel_login" | "auth_status" | "logout" => err
                        .downcast_ref::<crate::transport::AuthFailure>().map(|e| e.0)
                        .unwrap_or("Google 授权未完成，请检查登录方式、浏览器和代理。"),
                    "connect" => "未能确认实例连接或 Drive 挂载，未启动推理。",
                    "disconnect" => "未能确认实例释放，请重试并检查 Google 计算资源状态。",
                    "stat" => "无法读取 Drive 权重状态，已阻止后续操作。",
                    "download" => "权重下载未完成，请校验后断点续传。",
                    "deploy" => "锁定环境安装失败，请检查配方、依赖与工作流。",
                    "tunnel" => "未能验证本地转发和远端引擎状态。",
                    "mirror" => "云端权重已单独校验，但本地备份未完成。请检查可用空间与作品目录设置后重试。",
                    "uninstall" => "无法安全清理云端权重。请检查 Drive 挂载和模型目录；重新校验后再试。",
                    "pull" => "本地成品回传失败。",
                    "backup" => "本地成品已保存，Drive 备份失败。",
                    _ => "操作失败，请检查实例和模型状态。",
                };
                self.log(if op == "backup" { "WARN" } else { "ERROR" }, op, action);
                if matches!(op, "login" | "cancel_login" | "auth_status" | "logout") {
                    (502, json!({"internalAuthError":action}))
                } else { bad(502) }
            })
    }
    fn patch(&self, body: &Value) -> Response {
        let _lease = self.lease()?;
        let mut config = self.memory().config.clone();
        models::AppConfigPatch::deserialize(body).map_err(|_| bad(400))?;
        for (k, v) in body.as_object().ok_or_else(|| bad(400))? {
            config[k] = v.clone();
        }
        valid_config(&config).map_err(|_| bad(400))?;
        if body.get("driveModelsRoot").is_some()
            && self.memory().runtime.get("activeModelId").is_some()
        {
            return Err(bad(409));
        }
        let old_proxy=self.memory().config["networkProxyUrl"].as_str().unwrap_or("").to_string();
        let new_proxy=config["networkProxyUrl"].as_str().unwrap_or("");
        if old_proxy != new_proxy {
            if self.memory().runtime["state"] != "disconnected" {return Err(bad(409))}
            self.0.backend.set_proxy(new_proxy).map_err(|_|bad(400))?;
        }
        if save_json(&self.0.state_dir.join("config.json"), &config).is_err() {
            if old_proxy != new_proxy {let _ = self.0.backend.set_proxy(&old_proxy);}
            return Err(bad(500));
        }
        let mut m = self.memory();
        if m.config["driveModelsRoot"] != config["driveModelsRoot"] {
            m.checks = json!({});
        }
        m.config = config.clone();
        ok(config)
    }
    fn selection(&self, mid: &str, vid: &str) -> Result<Value, Reply> {
        let manifest = self
            .0
            .models
            .iter()
            .find(|v| v["id"] == mid)
            .ok_or_else(|| bad(404))?;
        let variant = manifest["variants"]
            .as_array()
            .unwrap()
            .iter()
            .find(|v| v["id"] == vid)
            .ok_or_else(|| bad(404))?;
        let m = self.memory();
        let mut v = json!({"manifest":manifest,"variant":variant,"config":m.config,"stateDir":self.0.state_dir});
        if let Some(port) = m.runtime.get("tunnelPort") {
            v["tunnelPort"] = port.clone();
        }
        Ok(v)
    }

    /// Adapters pass the HTTP method and literal OpenAPI path template. No
    /// arbitrary command, network endpoint or shell program crosses this seam.
    pub async fn call(&self, op: &str, id: Option<&str>, body: Value) -> Response {
        if self.0.shutdown.is_cancelled() {
            return Err(bad(503));
        }
        match op {
            "heartbeat" => {
                self.memory().touched = Instant::now();
                ok(Value::Null)
            }
            "GET /api/v1/health" => ok(
                json!({"status":"ok","version":env!("CARGO_PKG_VERSION"),"cliReady":self.run("ready",&Value::Null).await?==true}),
            ),
            "GET /api/v1/auth/status" => ok(self.run("auth_status", &Value::Null).await?),
            "POST /api/v1/auth/cancel" => ok(self.run("cancel_login", &Value::Null).await?),
            "POST /api/v1/auth/login"
            | "POST /api/v1/auth/logout"
            | "POST /api/v1/colab/connect"
            | "POST /api/v1/colab/disconnect" => {
                let svc = self.clone();
                let action = op.rsplit('/').next().unwrap().to_owned();
                // Do not drop a half-allocated VM if an HTTP caller disappears.
                tokio::spawn(async move { svc.lifecycle(&action, &body).await })
                    .await
                    .map_err(|_| bad(500))?
            }
            "POST /api/v1/config/maintenance" => self.maintenance(&body),
            "POST /api/v1/models/{modelId}/uninstall" => {
                let mid = id.ok_or_else(|| bad(400))?.to_owned();
                let svc = self.clone();
                tokio::spawn(async move { svc.uninstall(&mid, &body).await }).await.map_err(|_| bad(500))?
            }
            "GET /api/v1/config" => ok(self.memory().config.clone()),
            "PATCH /api/v1/config" => self.patch(&body),
            "GET /api/v1/colab/status" => ok(self.status()),
            "GET /api/v1/models" => {
                let m = self.memory();
                ok(json!({"models":self.0.models.iter().map(|v|{
                    let mid=v["id"].as_str().unwrap();
                    json!({"manifest":v,"verifyByVariant":m.checks.get(mid).cloned().unwrap_or_else(||json!({}))})
                }).collect::<Vec<_>>()}))
            }
            "POST /api/v1/models/{modelId}/verify"
            | "POST /api/v1/models/{modelId}/download"
            | "POST /api/v1/models/{modelId}/resume-missing"
            | "POST /api/v1/models/{modelId}/switch"
            | "POST /api/v1/deploy/start" => {
                let mid = id
                    .or_else(|| body["modelId"].as_str())
                    .ok_or_else(|| bad(400))?
                    .to_owned();
                let vid = body["variantId"]
                    .as_str()
                    .ok_or_else(|| bad(400))?
                    .to_owned();
                let action = op.rsplit('/').next().unwrap().to_owned();
                let svc = self.clone();
                let backup = body["backupLocal"].as_bool().unwrap_or(false);
                tokio::spawn(async move { svc.workflow(&action, &mid, &vid, backup).await })
                    .await
                    .map_err(|_| bad(500))?
            }
            "GET /api/v1/deploy/status" => ok(self.memory().pipeline.clone()),
            "GET /api/v1/jobs" => ok(json!({"jobs":self.memory().jobs})),
            "POST /api/v1/jobs" => self.submit(&body),
            "POST /api/v1/jobs/{jobId}/cancel" => self.cancel(id.ok_or_else(|| bad(400))?).await,
            "GET /api/v1/gallery" => self.gallery().await,
            "GET /api/v1/logs" => {
                let n = body["limit"].as_u64().unwrap_or(200).min(1000) as usize;
                let m = self.memory();
                ok(
                    json!({"entries":m.logs.iter().skip(m.logs.len().saturating_sub(n)).collect::<Vec<_>>()}),
                )
            }
            _ => Err(bad(404)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const CATALOG: &str = include_str!("../../contracts/catalog.v1.json");
    struct Deny;
    #[async_trait::async_trait]
    impl Backend for Deny {
        async fn run(&self, op: &str, _: &Value, _: Emitter) -> anyhow::Result<Value> {
            panic!("unexpected cloud operation: {op}")
        }
    }
    #[tokio::test]
    async fn restored_settings_and_template_fails_before_network() {
        let dir = tempfile::tempdir().unwrap();
        // This test exercises a genuinely unresolved pin, not the changing
        // release catalog (a source lock and a GPU attestation are independent).
        let mut c: Value = serde_json::from_str(CATALOG).unwrap();
        c["models"].as_array_mut().unwrap().iter_mut().find(|m|m["id"]=="wan-2.1").unwrap()["pinnedEnv"]["engineCommit"]=json!("0123456789abcdef");
        let unresolved=c.to_string();
        let make = || Service::with_backend(dir.path().to_owned(), &unresolved, Arc::new(Deny));
        let s = make().await.unwrap();
        let model = json!({"modelId":"wan-2.1","variantId":"1.3b-bf16"});
        assert_eq!(
            s.call("POST /api/v1/deploy/start", None, model)
                .await
                .unwrap_err()
                .0,
            400
        );
        let config = json!({"localOutputDir":dir.path().join("文档"),"idleTimeoutMinutes":15});
        let saved = s
            .call("PATCH /api/v1/config", None, config)
            .await
            .unwrap()
            .1;
        for bad in [
            json!({"idleTimeoutMinutes":0}),
            json!({"driveModelsRoot":"MyDrive/../somewhere"}),
            json!({"localOutputDir":"relative"}),
            json!({"onboardingCompleted":null}),
        ] {
            assert_eq!(
                s.call("PATCH /api/v1/config", None, bad)
                    .await
                    .unwrap_err()
                    .0,
                400
            );
        }
        s.shutdown().await.unwrap();
        let restored = make()
            .await
            .unwrap()
            .call("GET /api/v1/config", None, Value::Null)
            .await
            .unwrap()
            .1;
        assert_eq!(saved, restored);
    }

    #[test]
    fn reject_inconsistent_or_malformed_manifests() {
        for text in ["[]", "2", "{}", "null", r#"{"models":[]}"#] {
            assert!(catalog::parse(text).is_err());
        }
        let mut valid: Value = serde_json::from_str(CATALOG).unwrap();
        valid["models"][0]["variants"][0]["files"][0]["driveRelativePath"] = json!("../outside");
        assert!(catalog::parse(&valid.to_string()).is_err());
        let mut invalid: Value = serde_json::from_str(CATALOG).unwrap();
        invalid["models"][0]["variants"][0]["totalSizeBytes"] = json!(99);
        assert!(catalog::parse(&invalid.to_string()).is_err());
    }

    #[test]
    fn ambiguous_remote_stats_never_pass() {
        let input = json!({"manifest":{"id":"model"},"variant":{"id":"v",
            "files":[{"id":"w","filename":"a","driveRelativePath":"a","sizeBytes":10}]},
            "config":{"driveModelsRoot":"MyDrive/weights"}});
        let incomplete = json!({"fileId":"w","exists":true,"actualBytes":10});
        for rows in [
            json!([]),
            json!([incomplete]),
            json!([{"fileId":"w","exists":false,"actualBytes":10,"hasPartFile":false}]),
        ] {
            assert_eq!(catalog::report(&input, &rows).unwrap()["passed"], false);
        }
        assert!(catalog::report(&input, &json!([incomplete, incomplete])).is_err());
    }
}
