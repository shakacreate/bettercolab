use super::*;
use futures_util::StreamExt;
use reqwest::{
    multipart::{Form, Part},
    Client,
};
use std::path::PathBuf;
use tokio::time::{sleep, timeout};

// Only a process with the private per-run marker may be signalled. The PID
// alone isn't an identity, and /free returning success doesn't mean that
// CUDA memory has already been released by the driver.
const CONTROL: &str = r#"
cd /content/BetterColab
[[ -f active && ! -L active ]]
mapfile -t ctl < active
pid=${ctl[0]}
baseline=${ctl[1]}
run=${ctl[2]}
stage=${ctl[3]}
[[ "$pid" =~ ^[1-9][0-9]+$ && "$pid" -gt 1 && "$baseline" =~ ^[0-9]+$ ]]
[[ "$run" =~ ^/content/BetterColab/runs/bc[a-zA-Z0-9]{8}$ ]]
[[ "$stage" =~ ^/content/BetterColab/engine\.[a-zA-Z0-9]{8}$ ]]
owns_engine() {
  [[ -r "/proc/$pid/environ" ]] &&
    grep -Fzxq -- "BC_RUN=$run" "/proc/$pid/environ"
}
"#;
const STOP: &str = r#"
if [[ -d "/proc/$pid" ]]; then
  owns_engine || exit 77
  [[ "$(ps -o pgid= -p "$pid" | tr -d ' ')" == "$pid" ]] || exit 77
  kill -TERM -- "-$pid"
fi
for i in {1..120}; do
  usage=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | sed -n '1p')
  if [[ ! -d "/proc/$pid" && "$usage" =~ ^[0-9]+$ && "$usage" -le $((baseline+64)) ]]; then
    rm -f -- active
    rm -rf -- "$stage"
    printf 'ok\n'
    exit 0
  fi
  sleep .25
done
exit 75
"#;
pub(super) async fn unload(t: &dyn Transport) -> Result<()> {
    let reply = t
        .exec(&script("unload", &format!("{CONTROL}\n{STOP}")))
        .await?;
    ensure!(
        reply.trim() == "ok",
        "engine termination or VRAM release not confirmed"
    );
    Ok(())
}
async fn run_root(t: &dyn Transport) -> Result<String> {
    let r = t
        .exec(&script(
            "engine",
            &format!("{CONTROL}\nowns_engine\nprintf '%s\\n' \"$run\""),
        ))
        .await?;
    let session = atom(
        r.trim()
            .strip_prefix("/content/BetterColab/runs/")
            .context("invalid engine root")?,
    )?;
    Ok(format!("{ROOT}/runs/{session}"))
}

struct Engine {
    client: Client,
    base: String,
    port: u16,
}
impl Engine {
    async fn open(t: &dyn Transport) -> Result<Self> {
        let port = t.forward(ENGINE_PORT).await?;
        ensure!(port != 0, "invalid tunnel port");
        let client = Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(4))
            .timeout(Duration::from_secs(45))
            .build()?;
        Ok(Self {
            client,
            base: format!("http://127.0.0.1:{port}"),
            port,
        })
    }
    async fn get(&self, path: &str) -> Result<Value> {
        let rsp = self
            .client
            .get(format!("{}{path}", self.base))
            .send()
            .await?;
        ensure!(rsp.status().is_success(), "engine GET failed");
        Ok(rsp.json().await?)
    }
    async fn post(&self, path: &str, payload: Value) -> Result<reqwest::Response> {
        let rsp = self
            .client
            .post(format!("{}{path}", self.base))
            .json(&payload)
            .send()
            .await?;
        ensure!(rsp.status().is_success(), "engine rejected POST");
        Ok(rsp)
    }
    async fn upload(&self, path: &str, kind: &str) -> Result<Value> {
        let p = Path::new(path);
        let meta = tokio::fs::symlink_metadata(p).await?;
        let ext = p
            .extension()
            .and_then(|s| s.to_str())
            .context("missing media type")?
            .to_ascii_lowercase();
        ensure!(
            p.is_absolute()
                && meta.is_file()
                && (1..=134217728).contains(&meta.len())
                && allowed_ext(kind, &ext),
            "invalid media path"
        );
        let stream = tokio_util::io::ReaderStream::new(tokio::fs::File::open(p).await?);
        let file = Part::stream_with_length(reqwest::Body::wrap_stream(stream), meta.len())
            .file_name(format!("{}.{ext}", uuid::Uuid::new_v4().simple()));
        let res = self
            .client
            .post(format!("{}/upload/image", self.base))
            .timeout(Duration::from_secs(600))
            .multipart(Form::new().part("image", file))
            .send()
            .await?;
        ensure!(res.status().is_success(), "media upload failed");
        let result: Value = res.json().await?;
        Ok(json!(component(&result, "name")?))
    }
}
pub(super) async fn ready(t: &dyn Transport, input: &Value) -> Result<Value> {
    timeout(Duration::from_secs(300),async{
        let engine=Engine::open(t).await?;
        loop{
            let _=run_root(t).await?;
            if let Ok(stats)=engine.get("/system_stats").await{
                ensure!(array(&stats,"devices")?.iter().any(|d|d["type"]=="cuda" && d["vram_total"].as_f64().unwrap_or(0.)>0.),"no CUDA device");
                break;
            }
            sleep(Duration::from_secs(1)).await;
        }
        if input["manifest"]["pinnedEnv"]["engine"]=="comfyui"{
            let capabilities=engine.get("/object_info").await?;
            for g in graph::workflows(input).await?.values(){
                for node in g.as_object().context("invalid graph")?.values(){
                    let class=field(node,"class_type")?;
                    let spec=capabilities.get(class).context("pinned engine missing required graph node")?;
                    for (k,val) in node["inputs"].as_object().context("missing node inputs")?{
                        if let Some(fid)=val.as_str().and_then(|s|s.strip_prefix("$file.")){
                            let file=array(&input["variant"],"files")?.iter().find(|f|f["id"]==fid).context("graph references unknown weight")?;
                            if let Some(options)=spec["input"]["required"][k][0].as_array(){
                                ensure!(options.contains(&file["filename"]),"weight not visible to engine");
                            }
                        }
                    }
                }
            }
        }
        Ok::<_,anyhow::Error>(json!({"tunnelPort":engine.port}))
    }).await?
}
fn allowed_ext(kind: &str, ext: &str) -> bool {
    match kind {
        "image" => matches!(
            ext,
            "png" | "webp" | "jpg" | "jpeg" | "avif" | "bmp" | "tiff"
        ),
        "video" => matches!(ext, "mp4" | "webm" | "mkv" | "gif" | "mov" | "avi" | "webp"),
        "audio" => matches!(ext, "wav" | "mp3" | "ogg" | "flac" | "m4a" | "opus" | "aac"),
        _ => false,
    }
}
fn artifact(root: &str, rec: &Value, kind: &str) -> Result<Value> {
    for node in rec["outputs"]
        .as_object()
        .context("missing outputs")?
        .values()
    {
        for key in ["videos", "gifs", "audio", "images", "artifacts"] {
            for f in node[key].as_array().into_iter().flatten() {
                if f.get("type").is_some_and(|v| v != "output") {
                    continue;
                }
                let Some(name) = f.get("filename").and_then(Value::as_str) else {
                    continue;
                };
                atom(name)?;
                let Some((_, ext)) = name.rsplit_once('.') else {
                    continue;
                };
                let ext = ext.to_ascii_lowercase();
                if !allowed_ext(kind, &ext) {
                    continue;
                }
                let mut folder = format!("{root}/output");
                if let Some(s) = f
                    .get("subfolder")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                {
                    for segment in s.split('/') {
                        folder.push('/');
                        folder.push_str(atom(segment)?);
                    }
                }
                return Ok(json!({"extension":ext,"remotePath":format!("{folder}/{name}")}));
            }
        }
    }
    bail!("missing generated media")
}
async fn submit(engine: &Engine, input: &Value, id: &str) -> Result<String> {
    let m = &input["manifest"];
    let v = &input["variant"];
    let job = &input["job"];
    let task_id = component(job, "taskId")?;
    let task = array(m, "tasks")?
        .iter()
        .find(|x| x["id"] == task_id)
        .context("unknown task")?;
    let mut params = job["params"].clone();
    for entry in array(task, "inputs")? {
        let key = field(entry, "key")?;
        let kind = field(entry, "type")?;
        if matches!(kind, "image" | "audio") {
            if let Some(path) = params
                .get(key)
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                let name = engine.upload(path, kind).await?;
                params[key] = name;
            }
        }
    }
    let payload = if m["pinnedEnv"]["engine"] == "comfyui" {
        let mut g = graph::workflows(input)
            .await?
            .remove(task_id)
            .context("task workflow missing")?;
        graph::bind(&mut g, v, &params)?;
        json!({"client_id":id,"prompt":g})
    } else {
        json!({"client_id":id,"task":task_id,"params":params})
    };
    let reply: Value = engine.post("/prompt", payload).await?.json().await?;
    Ok(component(&reply, "prompt_id")?.to_owned())
}

fn ticket(input: &Value, id: &str) -> Result<PathBuf> {
    Ok(Path::new(field(input, "stateDir")?).join(format!(".bc-ticket-{}", atom(id)?)))
}
async fn watch(engine: &Engine, id: &str, prompt: &str, emit: &Emitter) -> Result<()> {
    let (mut ws, _) = tokio_tungstenite::connect_async(format!(
        "ws://127.0.0.1:{}/ws?clientId={id}",
        engine.port
    ))
    .await?;
    let mut last = 5u64;
    while let Some(frame) = ws.next().await {
        let msg = frame?;
        if !msg.is_text() {
            continue;
        }
        let v: Value = serde_json::from_str(msg.to_text()?)?;
        let data = &v["data"];
        if v["type"] == "progress" && data["prompt_id"] == prompt {
            let (n, max) = (
                data["value"].as_f64().unwrap_or(0.),
                data["max"].as_f64().unwrap_or(0.),
            );
            if max > 0. {
                let progress = (5. + 87. * (n / max).clamp(0., 1.)) as u64;
                if progress > last {
                    event(
                        emit,
                        "job.progress",
                        json!({"jobId":id,"progress":progress,"stepLabel":"采样中"}),
                    );
                    last = progress;
                }
            }
        }
    }
    Ok(())
}
async fn wait_job(engine: &Engine, root: &str, prompt: &str, kind: &str) -> Result<Value> {
    loop {
        let data = engine.get(&format!("/history/{prompt}")).await?;
        if let Some(rec) = data.get(prompt) {
            let status = &rec["status"];
            match status["status_str"].as_str() {
                Some("failed" | "error" | "cancelled") => bail!("remote inference failed"),
                Some("success") => return artifact(root, rec, kind),
                _ if status["completed"] == true => return artifact(root, rec, kind),
                _ => (),
            }
        }
        sleep(Duration::from_millis(850)).await;
    }
}

pub(super) async fn generate(t: &dyn Transport, input: &Value, emit: Emitter) -> Result<Value> {
    let engine = Engine::open(t).await?;
    let root = run_root(t).await?;
    let id = component(&input["job"], "id")?;
    let kind = field(&input["job"], "outputType")?;
    let path = ticket(input, id)?;
    let prompt = submit(&engine, input, id).await?;
    // Write this short ticket synchronously before the next await, so a
    // cancellation cannot race an outstanding asynchronous filesystem write.
    if std::fs::File::create_new(&path)
        .and_then(|mut file| std::io::Write::write_all(&mut file, prompt.as_bytes()))
        .is_err()
    {
        interrupt(&engine, &prompt).await?;
        bail!("could not retain remote job ticket")
    }
    event(
        &emit,
        "job.progress",
        json!({"jobId":id,"progress":5,"stepLabel":"等待推理"}),
    );
    let result = timeout(Duration::from_secs(10800), async {
        let poll = wait_job(&engine, &root, &prompt, kind);
        tokio::pin!(poll);
        tokio::select! {
            output=&mut poll=>output,
            _=watch(&engine,id,&prompt,&emit)=>poll.await,
        }
    })
    .await;
    if !matches!(result, Ok(Ok(_))) {
        let _ = interrupt(&engine, &prompt).await;
    }
    let _ = tokio::fs::remove_file(path).await;
    result?
}
async fn interrupt(engine: &Engine, prompt: &str) -> Result<()> {
    engine.post("/queue", json!({"delete":[prompt]})).await?;
    engine
        .post("/interrupt", json!({"prompt_id":prompt}))
        .await?;
    Ok(())
}
pub(super) async fn cancel(t: &dyn Transport, input: &Value) -> Result<()> {
    let engine = Engine::open(t).await?;
    let id = component(&input["job"], "id")?;
    let path = ticket(input, id)?;
    let prompt = match tokio::fs::read_to_string(&path).await {
        Ok(s) => atom(&s)?.to_owned(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            // A cancellation can win the race against the POST response. Find
            // only this client's queue entry; never clear a whole queue.
            let mut target = None;
            for _ in 0..3 {
                let q = engine.get("/queue").await?;
                for k in ["queue_running", "queue_pending"] {
                    for row in q[k].as_array().into_iter().flatten() {
                        if row[3]["client_id"] == id {
                            target =
                                Some(atom(row[1].as_str().context("bad queue ID")?)?.to_owned());
                        }
                    }
                }
                if target.is_some() {
                    break;
                }
                sleep(Duration::from_millis(200)).await;
            }
            let Some(found) = target else { return Ok(()) };
            found
        }
        Err(e) => return Err(e.into()),
    };
    interrupt(&engine, &prompt).await?;
    let _ = tokio::fs::remove_file(path).await;
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reject_artifacts_outside_session() {
        let mut e = json!({"outputs":{"a":{"videos":[{"filename":"f.mp4","subfolder":"../x"}]}}});
        assert!(artifact("r", &e, "video").is_err());
        e["outputs"]["a"]["videos"][0]["subfolder"] = json!("round1");
        assert_eq!(
            artifact("r", &e, "video").unwrap()["remotePath"],
            "r/output/round1/f.mp4"
        );
    }

    struct FakeVm(u16);
    #[async_trait::async_trait]
    impl Transport for FakeVm {
        async fn exec(&self, command: &str) -> Result<String> {
            ensure!(
                command.starts_with("# bettercolab:engine"),
                "unexpected engine control"
            );
            Ok("/content/BetterColab/runs/bc12345678".into())
        }
        async fn forward(&self, port: u16) -> Result<u16> {
            assert_eq!(port, 8188);
            Ok(self.0)
        }
    }
    #[tokio::test]
    async fn comfy_loopback_prompt_returns_declared_artifact() -> Result<()> {
        use axum::{
            routing::{get, post},
            Json, Router,
        };
        crate::install_tls_provider()?;
        let dir = tempfile::tempdir()?;
        let rev = "a".repeat(40);
        let base = dir
            .path()
            .join("workflows")
            .join("test-1.1")
            .join("fp8")
            .join(&rev);
        std::fs::create_dir_all(&base)?;
        std::fs::write(
            base.join("t2i.json"),
            json!({
                "8":{"class_type":"Fixture","inputs":{"text":"$param.prompt","weight":"$file.net"}}
            })
            .to_string(),
        )?;
        let input = json!({
            "stateDir":dir.path(),
            "manifest":{"id":"test-1.1","pinnedEnv":{"engine":"comfyui","engineCommit":rev},"tasks":[{"id":"t2i","inputs":[]}]},
            "variant":{"id":"fp8","files":[{"id":"net","filename":"test.safetensors"}]},
            "job":{"id":"job1","taskId":"t2i","params":{"prompt":"A"},"outputType":"image"}
        });
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
        let port = listener.local_addr()?.port();
        let api=Router::new()
            .route("/system_stats",get(||async{Json(json!({"devices":[{"type":"cuda","vram_total":1}]}))}))
            .route("/object_info",get(||async{Json(json!({"Fixture":{"input":{"required":{"weight":[["test.safetensors"]]}}}}))}))
            .route("/prompt",post(|Json(v):Json<Value>|async move{
                assert_eq!(v["prompt"]["8"]["inputs"]["text"],"A");
                assert_eq!(v["prompt"]["8"]["inputs"]["weight"],"test.safetensors");
                Json(json!({"prompt_id":"remote_1"}))
            }))
            .route("/history/remote_1",get(||async{Json(json!({"remote_1":{
                "status":{"completed":true},"outputs":{"8":{"images":[{"filename":"out.png","type":"output"}]}}
            }}))}));
        let server = tokio::spawn(async move { axum::serve(listener, api).await.unwrap() });
        let vm = FakeVm(port);
        assert_eq!(ready(&vm, &input).await?["tunnelPort"], port);
        let asset = generate(&vm, &input, std::sync::Arc::new(|_| {})).await?;
        assert_eq!(
            asset["remotePath"],
            "/content/BetterColab/runs/bc12345678/output/out.png"
        );
        assert!(!ticket(&input, "job1")?.exists());
        server.abort();
        Ok(())
    }
}
