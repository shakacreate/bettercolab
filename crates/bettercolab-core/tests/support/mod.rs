//! Black-box acceptance support. Only the Colab endpoint, remote filesystem and
//! inference engine are simulated. The real API, verifier, pipeline, event
//! serialization, downloader dispatch and local output paths run in-process.
use anyhow::{bail, Result};
use async_trait::async_trait;
use bettercolab_core::{
    api, deploy,
    service::{Backend, Emitter, Service},
    transport::Transport,
};
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, OnceLock,
    },
    time::Duration,
};
use tokio::{
    net::TcpListener,
    task::JoinHandle,
    time::{sleep, timeout},
};

pub const CATALOG: &str = include_str!("../../contracts/catalog.v1.json");
pub const EVENTS: &str = include_str!("../../contracts/ws-events.schema.json");
pub const MANIFEST: &str = include_str!("../../contracts/model-manifest.schema.json");
pub const ENGINE: &str = "0123456789abcdef0123456789abcdef01234567";
pub const NODE: &str = "f1a2b3c4d5e6f708f1a2b3c4d5e6f708f1a2b3c4";
pub const ARTIFACT: &[u8] = b"simulated-remote-artifact";
pub const REMOTE_OUTPUT: &str = "/content/BetterColab/runs/test/output/fixture.mp4";
pub const MODEL_A: &str = "minimax-h3";
pub const MODEL_B: &str = "other-2.1";
pub const VARIANT: &str = "int8";
pub fn variant() -> Value {
    json!({"variantId":VARIANT})
}
pub fn model(id: &str) -> Value {
    json!({"modelId":id,"variantId":VARIANT})
}
pub fn job(id: &str) -> Value {
    json!({"modelId":id,"variantId":VARIANT,"taskId":"t2v","params":{"prompt":"离线验收样例","seed":42}})
}
pub fn fixture() -> Value {
    let mut c: Value = serde_json::from_str(CATALOG).unwrap();
    let mut first = c["models"][0].clone();
    first["recipeStatus"] = json!("verified_for_gpu");
    first["pinnedEnv"]["engineCommit"] = json!(ENGINE);
    first["pinnedEnv"]["customNodes"] = json!([{"name":"FixtureNode","repoUrl":"https://github.com/fixture/test-node","commit":NODE}]);
    first["tasks"].as_array_mut().unwrap().truncate(1);
    first["variants"].as_array_mut().unwrap().truncate(1);
    let v = &mut first["variants"][0];
    v["totalSizeBytes"] = json!(18);
    v["files"].as_array_mut().unwrap().truncate(2);
    for (i, (name, n)) in [("alpha", 12u64), ("beta", 6)].into_iter().enumerate() {
        let f = &mut v["files"][i];
        f["id"] = json!(name);
        f["filename"] = json!(format!("{name}.safetensors"));
        f["sizeBytes"] = json!(n);
        f["driveRelativePath"] = json!(format!("{MODEL_A}/int8/{name}.safetensors"));
        f["downloadUrl"] = json!(format!(
            "https://huggingface.co/fixture/documentation-test/resolve/{ENGINE}/{name}.safetensors"
        ));
        f.as_object_mut().unwrap().remove("sha256");
    }
    let mut second = first.clone();
    second["id"] = json!(MODEL_B);
    second["name"] = json!("Switch fixture");
    for f in second["variants"][0]["files"].as_array_mut().unwrap() {
        f["driveRelativePath"] = json!(f["driveRelativePath"]
            .as_str()
            .unwrap()
            .replace(MODEL_A, MODEL_B));
    }
    c["models"] = json!([first, second]);
    c
}
pub fn openapi() -> &'static Value {
    static DOC: OnceLock<Value> = OnceLock::new();
    DOC.get_or_init(|| serde_yaml::from_str(include_str!("../../contracts/openapi.yaml")).unwrap())
}
fn close_shapes(v: &mut Value) {
    match v {
        Value::Object(map) => {
            if map.get("properties").is_some() && !map.contains_key("additionalProperties") {
                map.insert("additionalProperties".into(), json!(false));
            }
            for child in map.values_mut() {
                close_shapes(child);
            }
        }
        Value::Array(arr) => {
            for child in arr {
                close_shapes(child);
            }
        }
        _ => {}
    }
}
pub fn validate(schema: &Value, value: &Value) {
    let validator = jsonschema::options()
        .should_validate_formats(true)
        .build(schema)
        .unwrap();
    if let Err(e) = validator.validate(value) {
        panic!(
            "schema mismatch at {}: {e}; value: {value}",
            e.instance_path()
        );
    }
}
pub fn resource_schema(schema: &Value) -> Value {
    let mut schema = schema.clone();
    schema["components"] = openapi()["components"].clone();
    close_shapes(&mut schema);
    schema
}
pub fn assert_response(path: &str, verb: &str, expected: u16, body: &[u8]) -> Value {
    let matched = path.split('?').next().unwrap();
    let template = openapi()["paths"]
        .as_object()
        .unwrap()
        .keys()
        .find(|key| {
            let mut parts = matched.split('/');
            key.split('/').all(|p| {
                parts
                    .next()
                    .is_some_and(|v| p == v || (p.starts_with('{') && !v.is_empty()))
            }) && parts.next().is_none()
        })
        .unwrap_or_else(|| panic!("path absent from contract: {path}"));
    let op = &openapi()["paths"][template][verb.to_lowercase()];
    let response = &op["responses"][expected.to_string()];
    assert!(
        response.is_object(),
        "{verb} {path} HTTP {expected}: status not contracted"
    );
    let schema = &response["content"]["application/json"]["schema"];
    if schema.is_null() {
        assert!(
            body.is_empty(),
            "{path}: expected an empty body, got {:?}",
            String::from_utf8_lossy(body)
        );
        return Value::Null;
    }
    let value: Value = serde_json::from_slice(body).unwrap();
    validate(&resource_schema(schema), &value);
    value
}

#[derive(Default)]
pub struct Cloud {
    pub calls: Mutex<Vec<(String, Value)>>,
    pub commands: Mutex<Vec<String>>,
    // Rows are raw responses of the remote SSH probe, not VerifyReport objects.
    pub rows: Mutex<[String; 2]>,
    pub fail_next: AtomicBool,
    pub holding: AtomicBool,
    pub gate: tokio::sync::Notify,
    pub fetched: Mutex<Vec<String>>,
}
impl Cloud {
    pub fn exact() -> Self {
        Self {
            rows: Mutex::new(["12 - - - -".into(), "6 - - - -".into()]),
            ..Self::default()
        }
    }
    pub fn alpha(&self, line: &str) {
        self.rows.lock().unwrap()[0] = line.into();
    }
    pub fn ops(&self) -> Vec<String> {
        self.calls
            .lock()
            .unwrap()
            .iter()
            .map(|v| v.0.clone())
            .collect()
    }
    pub fn count(&self, op: &str) -> usize {
        self.ops().iter().filter(|s| *s == op).count()
    }
    pub fn inputs(&self, op: &str) -> Vec<Value> {
        self.calls
            .lock()
            .unwrap()
            .iter()
            .filter_map(|(kind, v)| if kind == op { Some(v.clone()) } else { None })
            .collect()
    }
}
#[async_trait]
impl Transport for Cloud {
    fn ready(&self) -> bool {
        true
    }
    async fn auth_status(&self) -> Result<Value> {
        Ok(json!({"authenticated":true,"email":"fixture@example.test","driveMounted":true}))
    }
    async fn login(&self) -> Result<Value> {
        self.auth_status().await
    }
    async fn logout(&self) -> Result<()> {
        Ok(())
    }
    async fn connect(&self, gpu_tier: &str, _: bool) -> Result<Value> {
        Ok(
            json!({"state":"connected","gpuTier":gpu_tier,"gpuName":"L4","driveMounted":true,"vramTotalGb":24.0,
        "vramUsedGb":1.0,"ramTotalGb":32.0,"ramUsedGb":1.0,"driveTotalGb":64.0,"driveUsedGb":3.0,
        "cuRemaining":100.0,"cuBurnRatePerHour":3.0,"idleRemainingSeconds":1800}),
        )
    }
    async fn disconnect(&self) -> Result<()> {
        Ok(())
    }
    async fn sample(&self) -> Result<Value> {
        self.connect("L4", true).await
    }
    async fn exec(&self, command: &str) -> Result<String> {
        self.commands.lock().unwrap().push(command.to_owned());
        if command.starts_with("# bettercolab:stat") {
            let rows = self.rows.lock().unwrap();
            let mut out = String::new();
            for line in command.lines().filter(|line| line.starts_with("probe ")) {
                let i = if line.contains("alpha.safetensors") {
                    0
                } else if line.contains("beta.safetensors") {
                    1
                } else {
                    bail!("unexpected probe {line}")
                };
                out.push_str(&rows[i]);
                out.push('\n');
            }
            assert!(!out.is_empty(), "no probes: {command}");
            return Ok(out);
        }
        if command.starts_with("# bettercolab:download") {
            let i = if command.contains("alpha.safetensors") {
                0
            } else if command.contains("beta.safetensors") {
                1
            } else {
                bail!("unknown target")
            };
            let size = [12, 6][i];
            self.rows.lock().unwrap()[i] = format!("{size} - - - -");
            return Ok(size.to_string());
        }
        if command.starts_with("# bettercolab:uninstall") {
            assert!(command.contains("mountpoint -q /content/drive"));
            let mut rows = self.rows.lock().unwrap();
            let mut n = 0;
            let mut bytes = 0;
            for row in rows.iter_mut() {
                for s in row.split_whitespace().take(4) {
                    if let Ok(i) = s.parse::<u64>() {
                        n += 1;
                        bytes += i;
                    }
                }
                *row = "- - - - -".into();
            }
            return Ok(json!({"deletedFiles":n,"freedBytes":bytes}).to_string());
        }
        if command.starts_with("# bettercolab:backup")
            || command.starts_with("# bettercolab:artifact")
        {
            return Ok(ARTIFACT.len().to_string());
        }
        if command.starts_with("# bettercolab:unload") {
            return Ok("ok".into());
        }
        bail!("unexpected remote action: {command}")
    }
    async fn get(&self, remote: &str, local: &Path) -> Result<u64> {
        if remote.starts_with("/content/drive/MyDrive/BetterColab/models/") {
            let n = if remote.ends_with("/alpha.safetensors") {
                12
            } else {
                6
            };
            let mut f = tokio::fs::File::create_new(local).await?;
            tokio::io::AsyncWriteExt::write_all(&mut f, &vec![0; n]).await?;
            tokio::io::AsyncWriteExt::flush(&mut f).await?;
            f.sync_all().await?;
            return Ok(n as u64);
        }
        assert_eq!(remote, REMOTE_OUTPUT);
        self.fetched.lock().unwrap().push(remote.to_owned());
        tokio::fs::write(local, ARTIFACT).await?;
        Ok(ARTIFACT.len() as u64)
    }
    async fn forward(&self, _: u16) -> Result<u16> {
        Ok(30211)
    }
}

#[async_trait]
impl Backend for Cloud {
    async fn run(&self, op: &str, input: &Value, emit: Emitter) -> Result<Value> {
        self.calls
            .lock()
            .unwrap()
            .push((op.to_owned(), input.clone()));
        match op {
            "ready" => Ok(json!(true)),
            "auth_status" | "login" => self.auth_status().await,
            "connect" => self.connect("L4", true).await,
            "sample" => self.sample().await,
            "logout" | "disconnect" | "deploy" | "cancel" => Ok(Value::Null),
            "tunnel" => Ok(json!({"tunnelPort":30211})),
            "stat" | "download" | "mirror" | "uninstall" | "pull" | "backup" | "unload" => {
                let result = deploy::run(self, op, input, emit).await;
                if let Err(e) = &result {
                    eprintln!("offline fixture operation {op}: {e:#}");
                }
                result
            }
            "generate" => {
                if self.fail_next.swap(false, Ordering::SeqCst) {
                    bail!("fixture generation failed")
                }
                if self.holding.load(Ordering::SeqCst) {
                    self.gate.notified().await
                }
                Ok(json!({"remotePath":REMOTE_OUTPUT,"extension":"mp4"}))
            }
            _ => bail!("missing offline mock for backend operation {op}"),
        }
    }
}

pub struct App {
    pub state: tempfile::TempDir,
    pub base: String,
    pub client: reqwest::Client,
    pub cloud: Arc<Cloud>,
    server: JoinHandle<()>,
}
impl Drop for App {
    fn drop(&mut self) {
        self.server.abort()
    }
}

pub fn client() -> reqwest::Client {
    bettercolab_core::install_tls_provider().unwrap();
    // Always local, no proxy environment or implicit network access.
    reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(5))
        .build()
        .unwrap()
}

impl App {
    pub async fn new() -> Self {
        Self::with(fixture()).await
    }
    pub async fn with(catalog: Value) -> Self {
        let state = tempfile::tempdir().unwrap();
        let cloud = Arc::new(Cloud::exact());
        let svc =
            Service::with_backend(state.path().to_owned(), &catalog.to_string(), cloud.clone())
                .await
                .unwrap();
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let router = api::router(svc);
        let server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        let app = Self {
            state,
            base,
            client: client(),
            cloud,
            server,
        };
        app.req("POST", "/auth/login", Value::Null, 200).await;
        let status = app
            .req("POST", "/colab/connect", json!({"gpuTier":"L4"}), 200)
            .await;
        assert_eq!(status["state"], "connected");
        app
    }
    pub async fn req(&self, verb: &str, path: &str, body: Value, expected: u16) -> Value {
        let path = format!("/api/v1{path}");
        let mut r = self
            .client
            .request(verb.parse().unwrap(), format!("{}{path}", self.base));
        if !body.is_null() {
            r = r.json(&body);
        }
        let response = r.send().await.unwrap();
        let code = response.status().as_u16();
        let body = response.bytes().await.unwrap();
        assert_eq!(
            code,
            expected,
            "{verb} {path}: {}",
            String::from_utf8_lossy(&body)
        );
        assert_response(&path, verb, expected, &body)
    }
    pub async fn get(&self, path: &str) -> Value {
        self.req("GET", path, Value::Null, 200).await
    }
    pub async fn wait_for(&self, path: &str, ready: impl Fn(&Value) -> bool) -> Value {
        timeout(Duration::from_secs(6), async {
            loop {
                let v = self.get(path).await;
                if ready(&v) {
                    return v;
                }
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("timed out polling {path}, ops {:?}", self.cloud.ops()))
    }
    pub async fn deploy(&self, id: &str) {
        self.req("POST", "/deploy/start", model(id), 202).await;
        let state = self
            .wait_for("/deploy/status", |v| {
                matches!(
                    v["overallStatus"].as_str(),
                    Some("ready" | "blocked" | "error")
                )
            })
            .await;
        assert_eq!(state["overallStatus"], "ready", "{state}");
        let stages = state["stages"].as_array().unwrap();
        assert_eq!(
            stages
                .iter()
                .map(|v| v["id"].as_str().unwrap())
                .collect::<Vec<_>>(),
            ["auth", "instance", "drive", "verify", "deploy", "tunnel"]
        );
        assert!(stages.iter().all(|v| v["status"] == "done"));
    }
    pub async fn generation(&self, body: Value, expected: &str) -> Value {
        let submitted = self.req("POST", "/jobs", body, 202).await;
        let id = &submitted["id"];
        let jobs = self
            .wait_for("/jobs", |r| {
                r["jobs"].as_array().unwrap().iter().any(|j| {
                    j["id"] == *id
                        && matches!(
                            j["status"].as_str(),
                            Some("completed" | "failed" | "cancelled")
                        )
                })
            })
            .await;
        let entry = jobs["jobs"]
            .as_array()
            .unwrap()
            .iter()
            .find(|j| j["id"] == *id)
            .unwrap()
            .clone();
        assert_eq!(entry["status"], expected, "{entry}");
        entry
    }
    pub async fn outputs(&self, backup: bool) -> std::path::PathBuf {
        let dir = self.state.path().join("下载 模拟 Android").join("renders");
        let config = self
            .req(
                "PATCH",
                "/config",
                json!({"localOutputDir":dir,"backupToDrive":backup}),
                200,
            )
            .await;
        assert_eq!(config["localOutputDir"], dir.to_str().unwrap());
        assert_eq!(config["backupToDrive"], backup);
        dir
    }
    pub async fn block(&self, id: &str, expected: &str) {
        let verify = self
            .req("POST", &format!("/models/{id}/verify"), variant(), 200)
            .await;
        let blocked = self.req("POST", "/deploy/start", model(id), 409).await;
        let refused = self
            .req("POST", &format!("/models/{id}/switch"), variant(), 409)
            .await;
        for report in [verify, blocked, refused] {
            assert_eq!(report["passed"], false);
            assert_eq!(report["modelId"], id);
            assert_eq!(report["variantId"], VARIANT);
            assert_eq!(report["totalCount"], 2);
            assert_eq!(report["verifiedCount"], 1);
            let files = report["files"].as_array().unwrap();
            assert_eq!(files.len(), 2);
            assert!(
                files.iter().any(|f| f["fileId"] == "alpha"
                    && f["status"] == expected
                    && f["expectedBytes"] == 12),
                "{report}"
            );
            assert!(files
                .iter()
                .any(|f| f["fileId"] == "beta" && f["status"] == "verified"));
        }
    }
    pub async fn await_download(&self) {
        self.wait_for("/models", |v| {
            v["models"][0]["verifyByVariant"][VARIANT]["passed"] == true
        })
        .await;
    }
}

pub fn event_types(schema: &Value) -> HashSet<String> {
    schema["properties"]["type"]["enum"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_owned())
        .collect()
}
