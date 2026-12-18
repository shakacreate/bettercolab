//! First-party Colab assignment, credentials propagation and WSS. Reference
//! wire formats: googlecolab/google-colab-cli, v0.8.1, client.py,
//! commands/automation.py and commands/ssh.py. These endpoints require Google
//! entitlement; HTTP 403/429 does not trigger an allocation retry loop.
use super::journal::{Journal, Record};
use super::{
    auth::{Auth, OAuthPlatform},
    ssh::Ssh,
};
use anyhow::{anyhow, bail, ensure, Result};
use chrono::Utc;
use futures_util::{SinkExt, StreamExt};
use reqwest::{RequestBuilder, StatusCode};
use super::http::RemoteHttp;
#[cfg(test)]
use reqwest::Client;
use serde_json::{json, Value};
use std::{
    path::Path,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{
    sync::Mutex,
    time::sleep,
};
use tokio_tungstenite::{
    tungstenite::{handshake::{client::generate_key,derive_accept_key}, protocol::{Role,WebSocketConfig}, Message},
    WebSocketStream,
};
use url::Url;
use uuid::Uuid;
use zeroize::Zeroizing;

const COLAB: &str = "https://colab.research.google.com";
const PUBLIC: &str = "https://colaboratory.googleapis.com";
const AGENT: &str = "colab-cli";
const MAX_BODY: usize = 4 * 1024 * 1024;
pub(super) type Socket = WebSocketStream<reqwest::Upgraded>;

pub(super) struct Gateway {
    #[cfg(test)]
    test_port: Option<u16>,
    http: RemoteHttp,
    #[cfg(test)]
    tls: Arc<rustls::ClientConfig>,
    pub auth: Auth,
    pending: Mutex<Option<Pending>>,
    state_dir: Option<std::path::PathBuf>,
    lease: Mutex<Option<Journal>>,
}
#[derive(Clone)]
struct Pending {
    params: Vec<(&'static str, String)>,
}
pub(super) struct Assignment {
    pub endpoint: String,
    pub gpu: String,
    pub ssh: Ssh,
    origin: Url,
    proxy: Mutex<Proxy>,
}
struct Proxy {
    token: Zeroizing<String>,
    expires: Instant,
}
impl Proxy {
    fn parse(raw: &Value) -> Result<Self> {
        let ttl = raw["tokenExpiresInSeconds"]
            .as_u64()
            .or_else(|| {
                let t = chrono::DateTime::parse_from_rfc3339(raw["expireTime"].as_str()?).ok()?;
                u64::try_from(t.timestamp() - Utc::now().timestamp()).ok()
            })
            .unwrap_or(300)
            .min(86400);
        ensure!(ttl > 0, "Expired Colab runtime credential");
        Ok(Self {
            token: Zeroizing::new(token(raw)?.to_owned()),
            expires: Instant::now() + Duration::from_secs(ttl),
        })
    }
}

fn parse_wire(data: &[u8]) -> Result<Value> {
    let raw = if data.starts_with(b")]}'") {
        data.splitn(2, |b| *b == b'\n')
            .nth(1)
            .ok_or_else(|| anyhow!("Malformed XSSI response"))?
    } else {
        data
    };
    if raw.iter().all(u8::is_ascii_whitespace) {
        return Ok(json!({}));
    }
    serde_json::from_slice(raw).map_err(|_| anyhow!("Invalid Google response"))
}
async fn dispatch(req: RequestBuilder, gone_ok: bool) -> Result<Value> {
    let mut response = req
        .send()
        .await
        .map_err(|_| anyhow!("Google transport request failed or timed out"))?;
    let status = response.status();
    if gone_ok && status == StatusCode::NOT_FOUND {
        return Ok(Value::Null);
    }
    ensure!(
        status.is_success(),
        "Google rejected request (HTTP {})",
        status.as_u16()
    );
    let mut data = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|_| anyhow!("Truncated Google response"))?
    {
        ensure!(
            data.len() + chunk.len() <= MAX_BODY,
            "Google response exceeded limit"
        );
        data.extend_from_slice(&chunk);
    }
    parse_wire(&data)
}
pub(super) async fn request_json(req: RequestBuilder) -> Result<Value> {
    dispatch(req, false).await
}
fn token(raw: &Value) -> Result<&str> {
    raw["token"]
        .as_str()
        .filter(|s| !s.is_empty() && s.len() <= 16384 && s.bytes().all(|b| b.is_ascii_graphic()))
        .ok_or_else(|| anyhow!("Invalid Google authorization token"))
}
fn safe_id(raw: &Value) -> Result<&str> {
    raw.as_str()
        .filter(|s| {
            !s.is_empty()
                && s.len() <= 140
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        })
        .ok_or_else(|| anyhow!("Invalid Google runtime identifier"))
}
fn origin(raw: &Value) -> Result<Url> {
    let text = raw.as_str().ok_or_else(|| anyhow!("Missing runtime URL"))?;
    let u = Url::parse(text).map_err(|_| anyhow!("Invalid runtime origin"))?;
    ensure!(
        u.scheme() == "https"
            && u.username().is_empty()
            && u.password().is_none()
            && u.port().is_none()
            && u.path() == "/"
            && u.fragment().is_none()
            && u.query().is_none()
            && u.host_str().is_some_and(
                |h| h.ends_with(".colab.dev") || h.ends_with(".colab.googleusercontent.com")
            ),
        "Untrusted runtime origin"
    );
    Ok(u)
}

#[cfg(test)]
fn allocation(tier: &str, high_mem: bool) -> Result<Pending> {
    allocation_with_nonce(tier, high_mem, Uuid::new_v4())
}
fn allocation_with_nonce(tier: &str, high_mem: bool, nonce: Uuid) -> Result<Pending> {
    let accelerator = match tier {
        "A100_40G" | "A100_80G" => "A100",
        "L4" | "T4" | "H100" | "G4" | "AUTO" => tier,
        _ => bail!("Unsupported Colab GPU tier"),
    };
    let id = format!("{}........", nonce.to_string().replace('-', "_"));
    let mut params = vec![("nbh", id), ("variant", "GPU".into())];
    if accelerator != "AUTO" {
        params.push(("accelerator", accelerator.to_owned()));
    }
    if high_mem && matches!(accelerator, "T4" | "A100") {
        params.push(("shape", "hm".into()));
    }
    Ok(Pending { params })
}

impl Gateway {
    pub fn new(dir: &Path, platform: Arc<dyn OAuthPlatform>) -> Result<Self> {
        crate::install_tls_provider()?;
        // Select a private Graviola provider even if the embedding desktop
        // app has set its own process-wide default crypto provider.
        let roots =
            rustls::RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        let tls = rustls::ClientConfig::builder_with_provider(Arc::new(
            rustls_graviola::default_provider(),
        ))
        .with_safe_default_protocol_versions()?
        .with_root_certificates(roots)
        .with_no_client_auth();
        let tls = Arc::new(tls);
        let http = RemoteHttp::new(tls.clone())?;
        Ok(Self {
            #[cfg(test)]
            test_port: None,
            auth: Auth::new(dir, http.clone(), platform),
            http,
            #[cfg(test)]
            tls,
            pending: Mutex::new(None),
            state_dir: Some(dir.to_owned()),
            lease: Mutex::new(None),
        })
    }
    #[cfg(test)]
    fn for_test(port: u16) -> Self {
        let mut provider = Self::new(Path::new("."), Arc::new(super::SessionPlatform)).unwrap();
        provider.test_port = Some(port);
        provider.state_dir = None;
        provider.http.replace(Client::builder()
            .use_preconfigured_tls(provider.tls.as_ref().clone())
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(6))
            .build()
            .unwrap());
        provider
    }

    async fn request(&self, path: &str, xsrf: Option<&str>) -> Result<RequestBuilder> {
        let url = format!("{COLAB}/tun/m/{path}");
        #[cfg(test)]
        let url = if let Some(port) = self.test_port {
            format!("http://127.0.0.1:{port}/tun/m/{path}")
        } else {
            url
        };
        let req = match xsrf {
            Some(xsrf) => self
                .http
                .post(url)
                .header("x-goog-colab-token", xsrf)
                .body("{}"),
            None => self.http.get(url),
        };
        #[cfg(not(test))]
        let access = self.auth.access_token().await?;
        #[cfg(test)]
        let access = if self.test_port.is_some() {
            Zeroizing::new("fixture-token".to_string())
        } else {
            self.auth.access_token().await?
        };
        Ok(req
            .bearer_auth(access.as_str())
            .query(&[("authuser", "0")])
            .header("accept", "application/json")
            .header("x-colab-client-agent", AGENT))
    }
    pub async fn credits(&self) -> Result<(f64, f64)> {
        let v = request_json(self.request("ccu-info", None).await?).await?;
        let read = |name: &str| {
            v[name]
                .as_f64()
                .or_else(|| v[name].as_str()?.parse::<f64>().ok())
                .filter(|n| n.is_finite() && *n >= 0.)
                .ok_or_else(|| anyhow!("Missing Google compute-unit counters"))
        };
        Ok((read("currentBalance")?, read("consumptionRateHourly")?))
    }

    pub async fn allocate(&self, tier: &str, high_mem: bool) -> Result<Assignment> {
        let nonce = Uuid::new_v4();
        let pending = allocation_with_nonce(tier, high_mem, nonce)?;
        ensure!(
            !self.pending().await,
            "An earlier runtime allocation requires reconciliation; disconnect first"
        );
        let params = &pending.params;
        let first = request_json(
            self.request("assign", None)
                .await?
                .query(params)
                .timeout(Duration::from_secs(65)),
        )
        .await?;
        if let Some(dir) = &self.state_dir {
            let record = Record {
                nonce,
                tier: tier.to_owned(),
                high_mem,
                account_sha256: self.auth.owner_hash().await?,
            };
            let mut slot = self.lease.lock().await;
            let lease = Journal::acquire(dir)?;
            lease.reserve(&record)?;
            *slot = Some(lease);
        }
        let raw = if first.get("endpoint").is_some() {
            *self.pending.lock().await = Some(pending.clone());
            first
        } else {
            let req = self
                .request("assign", Some(token(&first)?))
                .await?
                .query(params)
                .timeout(Duration::from_secs(90));
            // Commit the exact allocation nonce before POST. On any failure
            // reconcile GET/release only this nonce; never blindly retry POST.
            *self.pending.lock().await = Some(pending.clone());
            request_json(req).await?
        };
        let endpoint = safe_id(&raw["endpoint"])?.to_string();
        let info = &raw["runtimeProxyInfo"];
        Ok(Assignment {
            endpoint,
            gpu: tier.to_string(),
            origin: origin(&info["url"])?,
            proxy: Mutex::new(Proxy::parse(info)?),
            ssh: Ssh::new()?,
        })
    }
    pub async fn pending(&self) -> bool {
        self.pending.lock().await.is_some()
    }
    pub async fn acknowledge(&self) {
        self.pending.lock().await.take();
    }
    pub async fn finish_lease(&self) -> Result<()> {
        let mut slot = self.lease.lock().await;
        if let Some(lease) = slot.as_ref() {
            lease.clear()?;
        }
        slot.take();
        Ok(())
    }
    pub async fn recover(&self) -> Result<()> {
        if self.pending().await {
            return Ok(());
        }
        if let Some(dir) = &self.state_dir {
            if Journal::path(dir).try_exists()? {
                let owner = self.auth.owner_hash().await?;
                let mut slot = self.lease.lock().await;
                let lease = if let Some(existing) = slot.take() {
                    existing
                } else {
                    Journal::acquire(dir)?
                };
                let record = lease.read(&owner)?;
                let restored = allocation_with_nonce(&record.tier, record.high_mem, record.nonce)?;
                *self.pending.lock().await = Some(restored);
                *slot = Some(lease);
            }
        }
        Ok(())
    }
    pub async fn reconcile_and_release(&self) -> Result<()> {
        self.recover().await?;
        let mut lock = self.pending.lock().await;
        if let Some(p) = lock.as_ref() {
            let lookup = request_json(self.request("assign", None).await?.query(&p.params)).await?;
            if !lookup["endpoint"].is_null() {
                self.release(safe_id(&lookup["endpoint"])?).await?;
            } else {
                token(&lookup)?;
            }
            self.finish_lease().await?;
            lock.take();
        }
        Ok(())
    }
    pub async fn release(&self, endpoint: &str) -> Result<()> {
        let path = format!("unassign/{endpoint}");
        let first = dispatch(self.request(&path, None).await?, true).await?;
        if first.is_null() {
            return Ok(());
        }
        dispatch(self.request(&path, Some(token(&first)?)).await?, true).await?;
        Ok(())
    }

    async fn fresh_token(&self, vm: &Assignment) -> Result<Zeroizing<String>> {
        let mut proxy = vm.proxy.lock().await;
        if proxy.expires <= Instant::now() + Duration::from_secs(45) {
            let access = self.auth.access_token().await?;
            let public = request_json(
                self.http
                    .get(format!("{PUBLIC}/v1beta/runtimes"))
                    .bearer_auth(access.as_str())
                    .header("x-colab-client-agent", AGENT),
            )
            .await;
            if let Ok(data) = public {
                if let Some(entry) = data["runtimes"].as_array().and_then(|items| {
                    items.iter().find(|v| {
                        v["connectionInfo"]["endpoint"] == vm.endpoint
                            || v["name"] == format!("runtimes/{}", vm.endpoint)
                    })
                }) {
                    let info = &entry["connectionInfo"];
                    ensure!(
                        origin(&info["url"])? == vm.origin,
                        "Assignment origin changed"
                    );
                    *proxy = Proxy::parse(info)?;
                    return Ok(proxy.token.clone());
                }
            }
            let listing = request_json(self.request("assignments", None).await?).await?;
            let info = listing["assignments"]
                .as_array()
                .and_then(|items| items.iter().find(|a| a["endpoint"] == vm.endpoint))
                .map(|v| &v["runtimeProxyInfo"])
                .ok_or_else(|| anyhow!("Assignment expired"))?;
            ensure!(
                origin(&info["url"])? == vm.origin,
                "Assignment origin changed"
            );
            *proxy = Proxy::parse(info)?;
        }
        Ok(proxy.token.clone())
    }

    async fn socket(&self, url: Url, header: &'static str, data: &str) -> Result<Socket> {
        ensure!(url.scheme() == "wss", "Insecure Colab socket refused");
        let mut url=url;
        url.set_scheme("https").map_err(|_|anyhow!("Invalid WSS endpoint"))?;
        self.upgrade(url,header,data).await
    }
    pub fn set_proxy(&self, value:&str) -> Result<()> {
        self.http.configure(value)
    }
    async fn upgrade(&self, url:Url,header:&'static str,data:&str) -> Result<Socket> {
        // Use HTTP/1.1 Upgrade over the same proxied Google TLS connection as
        // OAuth and allocation. No direct socket fallback after proxy failure.
        let key=generate_key();
        let expected=derive_accept_key(key.as_bytes());
        let response=self.http.get(url).version(reqwest::Version::HTTP_11)
            .timeout(Duration::from_secs(20))
            .header("x-colab-client-agent",AGENT).header(header,data)
            .header("connection","Upgrade").header("upgrade","websocket")
            .header("sec-websocket-version","13").header("sec-websocket-key",key)
            .send().await.map_err(|_|anyhow!("Google WebSocket handshake failed"))?;
        let h=response.headers();
        let has=|k:&str,want:&str| h.get_all(k).iter().filter_map(|v|v.to_str().ok())
            .flat_map(|s|s.split(',')).any(|v|v.trim().eq_ignore_ascii_case(want));
        ensure!(response.status()==StatusCode::SWITCHING_PROTOCOLS
            && has("connection","upgrade") && has("upgrade","websocket")
            && h.get_all("sec-websocket-accept").iter().count()==1
            && h.get("sec-websocket-accept").and_then(|v|v.to_str().ok())==Some(expected.as_str())
            && !h.contains_key("sec-websocket-protocol") && !h.contains_key("sec-websocket-extensions"),
            "Authenticated runtime WebSocket rejected");
        let io=response.upgrade().await.map_err(|_|anyhow!("Failed to upgrade Google channel"))?;
        let config=WebSocketConfig::default().max_message_size(Some(MAX_BODY)).max_frame_size(Some(MAX_BODY));
        Ok(WebSocketStream::from_raw_socket(io,Role::Client,Some(config)).await)
    }
    pub async fn ssh_channel(&self, vm: &Assignment, key: &str) -> Result<Socket> {
        let token = self.fresh_token(vm).await?;
        let mut url = vm.origin.join("colab/ssh")?;
        url.set_scheme("wss").map_err(|_| anyhow!("Invalid WSS"))?;
        url.query_pairs_mut()
            .append_pair("colab-runtime-proxy-token", &token)
            .append_pair("colab-client-agent", AGENT)
            .append_pair("colab-client-agent", "ssh-mode-proxy");
        self.socket(url, "x-colab-ssh-pubkey", key).await
    }

    async fn propagate(&self, vm: &Assignment) -> Result<()> {
        let path = format!("credentials-propagation/{}", vm.endpoint);
        let query = [
            ("authtype", "dfs_ephemeral"),
            ("version", "2"),
            ("propagate", "true"),
            ("record", "false"),
        ];
        let resp = request_json(
            self.request(&path, None)
                .await?
                .query(&query)
                .query(&[("dryrun", "true")]),
        )
        .await?;
        let xsrf = token(&resp)?;
        let mut approved = false;
        for i in 0..=30 {
            let dry = if approved { "false" } else { "true" };
            // Google CLI requires an opaque legacy file_id multipart text
            // sentinel. No file is created, attached, opened or uploaded.
            let form =
                reqwest::multipart::Form::new().text("file_id", format!("empty.{}", "ipynb"));
            let result = request_json(
                self.request(&path, Some(xsrf))
                    .await?
                    .query(&query)
                    .query(&[("dryrun", dry)])
                    .multipart(form),
            )
            .await?;
            if approved {
                ensure!(
                    result["success"] == true,
                    "Google denied transient Drive credentials"
                );
                return Ok(());
            }
            if result["success"] == true {
                approved = true;
                continue;
            }
            let uri = result["unauthorized_redirect_uri"]
                .as_str()
                .ok_or_else(|| anyhow!("Drive authorization refused"))?;
            if i == 0 {
                self.auth.approve_drive(uri).await?
            }
            sleep(Duration::from_secs(4)).await;
        }
        bail!("Google Drive authorization timed out")
    }

    pub async fn mount(&self, vm: &Assignment) -> Result<()> {
        let token = self.fresh_token(vm).await?;
        let create = vm.origin.join("api/kernels")?;
        let req = self
            .http
            .post(create)
            .query(&[("colab-runtime-proxy-token", token.as_str())])
            .header("x-colab-client-agent", AGENT)
            .header("x-colab-runtime-proxy-token", token.as_str())
            .json(&json!({"name":"python3"}));
        let kernel = request_json(req).await?;
        let kid = safe_id(&kernel["id"])?;
        let mut url = vm.origin.join(&format!("api/kernels/{kid}/channels"))?;
        url.set_scheme("wss").map_err(|_| anyhow!("Invalid WSS"))?;
        let session = Uuid::new_v4().simple().to_string();
        url.query_pairs_mut()
            .append_pair("session_id", &session)
            .append_pair("colab-runtime-proxy-token", &token);
        let mut ws = self
            .socket(url, "x-colab-runtime-proxy-token", &token)
            .await?;
        // Code for Google's already-running, remote Python kernel only.
        // Keep it alive: drive.mount has a managed process in this kernel.
        let source=concat!(
            "from google.colab import drive\nimport os\n",
            "drive.mount('/content/drive')\n",
            "assert os.path.ismount('/content/drive') and os.path.isdir('/content/drive/MyDrive')\n",
            "print('BETTERCOLAB_DRIVE_READY',flush=True)\n"
        );
        let msg = message(
            "execute_request",
            "shell",
            &session,
            json!({
                "code":source,"silent":false,"store_history":false,"user_expressions":{},
                "allow_stdin":true,"stop_on_error":true
            }),
            json!({}),
        );
        let id = &msg["header"]["msg_id"];
        ws.send(Message::Text(msg.to_string().into()))
            .await
            .map_err(|_| anyhow!("Drive request failed"))?;
        let (mut idle, mut done, mut granted) = (false, false, false);
        let mut status = String::new();
        while !(idle && done) {
            let frame = ws
                .next()
                .await
                .ok_or_else(|| anyhow!("Drive kernel closed"))?
                .map_err(|_| anyhow!("Drive channel unavailable"))?;
            let Message::Text(text) = frame else { continue };
            let evt: Value =
                serde_json::from_str(&text).map_err(|_| anyhow!("Invalid kernel message"))?;
            let kind = evt["msg_type"]
                .as_str()
                .or_else(|| evt["header"]["msg_type"].as_str())
                .unwrap_or_default();
            let from = &evt["parent_header"]["msg_id"];
            let content = &evt["content"];
            if kind == "colab_request"
                && content["request"]["authType"] == "dfs_ephemeral"
                && (from == id || from.is_null())
            {
                let correlation = &evt["metadata"]["colab_msg_id"];
                ensure!(
                    !granted && (correlation.is_string() || correlation.is_number()),
                    "Unexpected Drive challenge"
                );
                self.propagate(vm).await?;
                granted = true;
                let reply = message(
                    "input_reply",
                    "stdin",
                    &session,
                    json!({"value":{"type":"colab_reply","colab_msg_id":correlation}}),
                    evt["header"].clone(),
                );
                ws.send(Message::Text(reply.to_string().into()))
                    .await
                    .map_err(|_| anyhow!("Drive authorization reply failed"))?;
                continue;
            }
            if from != id {
                continue;
            }
            match kind {
                "status" => idle = content["execution_state"] == "idle",
                "execute_reply" => {
                    ensure!(content["status"] == "ok", "Drive mount rejected");
                    done = true;
                }
                "error" => bail!("Remote Drive mount failed"),
                "stream" if content["name"] == "stdout" => {
                    status.push_str(content["text"].as_str().unwrap_or_default());
                    ensure!(status.len() <= 65536, "Excessive mount output");
                }
                _ => {}
            }
        }
        ensure!(
            status
                .lines()
                .any(|line| line.trim() == "BETTERCOLAB_DRIVE_READY"),
            "Drive mount not confirmed"
        );
        Ok(())
    }
}
fn message(kind: &str, channel: &str, session: &str, content: Value, parent: Value) -> Value {
    json!({"header":{"msg_id":Uuid::new_v4().simple().to_string(),"username":"bettercolab",
        "session":session,"date":Utc::now().to_rfc3339(),"msg_type":kind,"version":"5.3"},
        "parent_header":parent,"metadata":{},"content":content,"channel":channel})
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn origin_and_wire_are_strict() {
        for bad in [
            "https://fake.colab.dev.evil",
            "http://x.colab.dev",
            "https://x.colab.dev/file",
            "https://x.colab.dev:444",
            "https://untrusted@x.colab.dev",
            "https://x.colab.dev/?token=boom",
        ] {
            assert!(origin(&json!(bad)).is_err(), "{bad}");
        }
        assert!(origin(&json!("https://x.prod.colab.dev/")).is_ok());
        assert!(safe_id(&json!("../x")).is_err());
        assert_eq!(
            parse_wire(b")]}'\n{\"success\":true}").unwrap()["success"],
            true
        );
    }
    #[test]
    fn provisioning_maps_tier_and_does_not_emit_extra_allocations() {
        let p = allocation("A100_40G", true).unwrap();
        assert_eq!(p.params[0].1.len(), 44);
        assert!(p.params.contains(&("accelerator", "A100".into())));
        assert!(p.params.contains(&("shape", "hm".into())));
        assert!(!allocation("L4", true)
            .unwrap()
            .params
            .iter()
            .any(|a| a.0 == "shape"));
        assert!(allocation("BOGUS", false).is_err());
    }
}

#[cfg(test)]
#[path = "google_mock.rs"]
mod google_mock;

#[cfg(test)]
mod proxy_socket_tests {
    use super::*;
    use axum::extract::ws::{Message as Frame, WebSocketUpgrade};
    use axum::{routing::get, Router};
    use tokio::io::{AsyncReadExt,AsyncWriteExt};
    use tokio::net::TcpListener;

    #[tokio::test]
    async fn websocket_uses_http_upgrade_transport() {
        let listener=TcpListener::bind(("127.0.0.1",0)).await.unwrap();
        let port=listener.local_addr().unwrap().port();
        let app=Router::new().route("/socket",get(|upgrade:WebSocketUpgrade|async move{
            upgrade.on_upgrade(|mut ws|async move {let _=ws.send(Frame::Text("test-ready".into())).await;})
        }));
        let server=tokio::spawn(async move {axum::serve(listener,app).await.unwrap()});
        let gateway=Gateway::for_test(port);
        let mut socket=gateway.upgrade(Url::parse(&format!("http://127.0.0.1:{port}/socket")).unwrap(),
            "x-test-header","fixture").await.unwrap();
        assert_eq!(socket.next().await.unwrap().unwrap().into_text().unwrap(),"test-ready");
        server.abort();
    }

    #[tokio::test]
    async fn configured_proxy_receives_only_connect_before_target_tls() {
        let proxy=TcpListener::bind(("127.0.0.1",0)).await.unwrap();
        let data=proxy.local_addr().unwrap();
        let server=tokio::spawn(async move {
            let (mut stream,_)=proxy.accept().await.unwrap();
            let mut buf=[0;4096]; let n=stream.read(&mut buf).await.unwrap();
            let _=stream.write_all(b"HTTP/1.1 502 Fixture\r\nContent-Length: 0\r\n\r\n").await;
            String::from_utf8_lossy(&buf[..n]).to_string()
        });
        let state=tempfile::tempdir().unwrap();
        let gateway=Gateway::new(state.path(),Arc::new(super::super::SessionPlatform)).unwrap();
        gateway.set_proxy(&format!("http://{data}")).unwrap();
        assert!(gateway.socket(Url::parse("wss://example.invalid/channels?ticket=private").unwrap(),
            "x-colab-runtime-proxy-token","private").await.is_err());
        let request=server.await.unwrap();
        assert!(request.starts_with("CONNECT example.invalid:443 HTTP/1.1"));
        assert!(!request.contains("private") && !request.contains("ticket="));
    }
}
