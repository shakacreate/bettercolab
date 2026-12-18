//! Contract-preserving HTTP and WebSocket boundary.
//!
//! No global state or listener here: the desktop/mobile host can also use the
//! Router in process. Supply the same Host header as a loopback HTTP client.
use std::{collections::HashMap, time::Duration};

use axum::{
    body::to_bytes,
    extract::{
        ws::{CloseFrame, Message, WebSocket, WebSocketUpgrade},
        FromRequestParts, MatchedPath, Path, Query, Request, State,
    },
    http::{header, HeaderMap, HeaderValue, Method, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, on, MethodFilter},
    Json, Router,
};
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::{sync::broadcast, time::timeout};

use crate::{models::*, service::Service};

const MAX_REQUEST: usize = 32 * 1024 * 1024;

// A single source for registration, method dispatch and input/output codecs.
// Every service operation is keyed by its verb and original contract template,
// not by the untrusted decoded value in a URL segment.
#[derive(Copy, Clone, PartialEq, Eq)]
enum Input {
    Empty,
    AuthLogin,
    Connect,
    Patch,
    Variant,
    Download,
    Uninstall,
    Maintenance,
    Selection,
    Job,
    Logs,
}
#[derive(Copy, Clone)]
enum Output {
    Empty,
    Health,
    Auth,
    Config,
    Status,
    Models,
    Verify,
    Uninstall,
    Maintenance,
    Pipeline,
    Jobs,
    Job,
    Gallery,
    Logs,
}
struct Operation {
    key: &'static str,
    input: Input,
    success: u16,
    output: Output,
}
macro_rules! operations {
    ($(($key:literal, $input:ident, $code:literal, $output:ident)),+ $(,)?) => {
        &[$(Operation { key: $key, input: Input::$input, success: $code, output: Output::$output }),+]
    };
}
const OPERATIONS: &[Operation] = operations![
    ("GET /api/v1/health", Empty, 200, Health),
    ("GET /api/v1/auth/status", Empty, 200, Auth),
    ("POST /api/v1/auth/login", AuthLogin, 200, Auth),
    ("POST /api/v1/auth/cancel", Empty, 200, Auth),
    ("POST /api/v1/auth/logout", Empty, 200, Empty),
    ("GET /api/v1/config", Empty, 200, Config),
    ("PATCH /api/v1/config", Patch, 200, Config),
    ("POST /api/v1/config/maintenance", Maintenance, 200, Maintenance),
    ("GET /api/v1/colab/status", Empty, 200, Status),
    ("POST /api/v1/colab/connect", Connect, 200, Status),
    ("POST /api/v1/colab/disconnect", Empty, 200, Status),
    ("GET /api/v1/models", Empty, 200, Models),
    ("POST /api/v1/models/{modelId}/verify", Variant, 200, Verify),
    (
        "POST /api/v1/models/{modelId}/download",
        Download,
        202,
        Empty
    ),
    (
        "POST /api/v1/models/{modelId}/resume-missing",
        Download,
        202,
        Empty
    ),
    ("POST /api/v1/models/{modelId}/uninstall", Uninstall, 200, Uninstall),
    ("POST /api/v1/models/{modelId}/switch", Variant, 200, Empty),
    ("POST /api/v1/deploy/start", Selection, 202, Empty),
    ("GET /api/v1/deploy/status", Empty, 200, Pipeline),
    ("GET /api/v1/jobs", Empty, 200, Jobs),
    ("POST /api/v1/jobs", Job, 202, Job),
    ("POST /api/v1/jobs/{jobId}/cancel", Empty, 200, Empty),
    ("GET /api/v1/gallery", Empty, 200, Gallery),
    ("GET /api/v1/logs", Logs, 200, Logs),
];

pub fn router(service: Service) -> Router {
    let mut app = Router::new();
    for op in OPERATIONS {
        let (verb, path) = op.key.split_once(' ').expect("static operation key");
        let filter = match verb {
            "GET" => MethodFilter::GET,
            "PATCH" => MethodFilter::PATCH,
            "POST" => MethodFilter::POST,
            _ => unreachable!("unsupported operation in static table"),
        };
        app = app.route(
            path,
            on(filter, move |State(s): State<Service>, req: Request| {
                dispatch(s, op, req)
            }),
        );
    }
    app.route("/ws/events", get(events))
        .layer(middleware::from_fn(local_only))
        .with_state(service)
}

fn singleton<'h>(headers: &'h HeaderMap, key: &str) -> Result<Option<&'h HeaderValue>, StatusCode> {
    let mut values = headers.get_all(key).iter();
    let value = values.next();
    if values.next().is_some() {
        return Err(StatusCode::BAD_REQUEST);
    }
    Ok(value)
}

fn trusted_host(host: &str) -> bool {
    let (name, port) = match host.split_once(':') {
        Some((name, port)) => (name, Some(port)),
        None => (host, None),
    };
    (name.eq_ignore_ascii_case("localhost") || name == "127.0.0.1")
        && port.is_none_or(|value| {
            value.bytes().all(|x| x.is_ascii_digit())
                && value.parse::<u16>().is_ok_and(|port| port != 0)
        })
}

fn trusted_origin(value: &str, host: &str) -> bool {
    matches!(
        value,
        "tauri://localhost" | "https://tauri.localhost" | "http://tauri.localhost"
    ) || value.strip_prefix("http://") == Some(host)
        || (cfg!(debug_assertions)
            && matches!(
                value,
                "http://localhost:5173"
                    | "http://127.0.0.1:5173"
                    | "http://localhost:1420"
                    | "http://127.0.0.1:1420"
            ))
}

// CORS alone does not block simple browser POSTs or a WebSocket handshake.
// Check the Host against DNS rebinding, then check the actual Origin before
// any service call, including POSTs with empty bodies. Native clients may
// omit Origin; this is not authentication against other local applications.
fn allowed_origin(req: &Request) -> Result<Option<HeaderValue>, StatusCode> {
    let headers = req.headers();
    let host = singleton(headers, "host")?
        .map(HeaderValue::to_str)
        .transpose()
        .map_err(|_| StatusCode::BAD_REQUEST)?
        .or_else(|| req.uri().authority().map(|x| x.as_str()))
        .ok_or(StatusCode::BAD_REQUEST)?;
    if !trusted_host(host)
        || req
            .uri()
            .authority()
            .is_some_and(|a| !host.eq_ignore_ascii_case(a.as_str()))
    {
        return Err(StatusCode::BAD_REQUEST);
    }
    let origin = singleton(headers, "origin")?;
    if let Some(value) = origin {
        if !value.to_str().is_ok_and(|o| trusted_origin(o, host)) {
            return Err(StatusCode::FORBIDDEN);
        }
    } else if headers
        .get("sec-fetch-site")
        .is_some_and(|site| site == "cross-site")
    {
        return Err(StatusCode::FORBIDDEN);
    }
    Ok(origin.cloned())
}

fn preflight(req: &Request) -> Result<Response, StatusCode> {
    let headers = req.headers();
    let verb = singleton(headers, "access-control-request-method")?
        .and_then(|x| x.to_str().ok())
        .ok_or(StatusCode::FORBIDDEN)?;
    let template = req
        .extensions()
        .get::<MatchedPath>()
        .ok_or(StatusCode::NOT_FOUND)?;
    if !OPERATIONS
        .iter()
        .any(|op| op.key.split_once(' ') == Some((verb, template.as_str())))
    {
        return Err(StatusCode::METHOD_NOT_ALLOWED);
    }
    if let Some(requested) = singleton(headers, "access-control-request-headers")? {
        let list = requested.to_str().map_err(|_| StatusCode::FORBIDDEN)?;
        if list.split(',').map(str::trim).any(|name| {
            !name.eq_ignore_ascii_case("content-type") && !name.eq_ignore_ascii_case("accept")
        }) {
            return Err(StatusCode::FORBIDDEN);
        }
    }
    let mut response = StatusCode::NO_CONTENT.into_response();
    let out = response.headers_mut();
    out.insert(
        header::ACCESS_CONTROL_ALLOW_METHODS,
        HeaderValue::from_static("GET, POST, PATCH"),
    );
    out.insert(
        header::ACCESS_CONTROL_ALLOW_HEADERS,
        HeaderValue::from_static("Content-Type, Accept"),
    );
    if headers
        .get("access-control-request-private-network")
        .is_some_and(|v| v == "true")
    {
        out.insert(
            "access-control-allow-private-network",
            HeaderValue::from_static("true"),
        );
    }
    Ok(response)
}

async fn local_only(req: Request, next: Next) -> Result<Response, StatusCode> {
    let origin = allowed_origin(&req)?;
    let mut response = if req.method() == Method::OPTIONS {
        if origin.is_none() {
            return Err(StatusCode::FORBIDDEN);
        }
        preflight(&req)?
    } else if req.method() == Method::HEAD {
        // Axum's GET registration would otherwise imply HEAD.
        StatusCode::METHOD_NOT_ALLOWED.into_response()
    } else {
        next.run(req).await
    };
    let headers = response.headers_mut();
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    headers.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    headers.append(header::VARY, HeaderValue::from_static("Origin"));
    if let Some(origin) = origin {
        headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, origin);
    }
    Ok(response)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Limit {
    limit: Option<i64>,
}

fn decode<T: DeserializeOwned + Serialize>(bytes: &[u8]) -> Result<Value, StatusCode> {
    // Serde also accepts a positional sequence for structs. REST here is
    // deliberately object-only, including when a PATCH omits every field.
    if bytes.iter().find(|b| !b.is_ascii_whitespace()) != Some(&b'{') {
        return Err(StatusCode::UNPROCESSABLE_ENTITY);
    }
    let body: T = serde_json::from_slice(bytes).map_err(|_| StatusCode::UNPROCESSABLE_ENTITY)?;
    serde_json::to_value(body).map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)
}

async fn dispatch(s: Service, op: &Operation, req: Request) -> Result<Response, StatusCode> {
    let (mut parts, body) = req.into_parts();
    let id = if op.key.contains('{') {
        let Path(ids) = Path::<HashMap<String, String>>::from_request_parts(&mut parts, &())
            .await
            .map_err(|_| StatusCode::UNPROCESSABLE_ENTITY)?;
        let id = ids
            .into_values()
            .next()
            .ok_or(StatusCode::UNPROCESSABLE_ENTITY)?;
        if id.is_empty()
            || id == "."
            || id == ".."
            || id.contains(['/', '\\'])
            || id.chars().any(char::is_control)
        {
            return Err(StatusCode::UNPROCESSABLE_ENTITY);
        }
        Some(id)
    } else {
        None
    };
    if op.input != Input::Logs && parts.uri.query().is_some_and(|q| !q.is_empty()) {
        return Err(StatusCode::UNPROCESSABLE_ENTITY);
    }
    let need_body = !matches!(op.input, Input::Empty | Input::Logs | Input::AuthLogin);
    let accept_body = need_body || op.input == Input::AuthLogin;
    if need_body {
        let is_json = singleton(&parts.headers, "content-type")?
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.split(';').next())
            .is_some_and(|v| v.trim().eq_ignore_ascii_case("application/json"));
        if !is_json {
            return Err(StatusCode::UNSUPPORTED_MEDIA_TYPE);
        }
    }
    let bytes = timeout(
        Duration::from_secs(30),
        to_bytes(body, if accept_body && op.input != Input::AuthLogin { MAX_REQUEST } else { 1024 }),
    )
    .await
    .map_err(|_| StatusCode::REQUEST_TIMEOUT)?
    .map_err(|_| StatusCode::PAYLOAD_TOO_LARGE)?;
    if !accept_body && !bytes.is_empty() {
        return Err(StatusCode::UNPROCESSABLE_ENTITY);
    }
    if op.input == Input::AuthLogin && !bytes.is_empty() {
        let is_json = singleton(&parts.headers, "content-type")?
            .and_then(|v| v.to_str().ok()).and_then(|v| v.split(';').next())
            .is_some_and(|v| v.trim().eq_ignore_ascii_case("application/json"));
        if !is_json { return Err(StatusCode::UNSUPPORTED_MEDIA_TYPE); }
    }
    let input = match op.input {
        Input::AuthLogin if bytes.is_empty() => json!({}),
        Input::AuthLogin => decode::<AuthLogin>(&bytes)?,
        Input::Connect => decode::<ColabConnect>(&bytes)?,
        Input::Variant => decode::<VariantSelection>(&bytes)?,
        Input::Download => decode::<DownloadSelection>(&bytes)?,
        Input::Uninstall => decode::<UninstallSelection>(&bytes)?,
        Input::Maintenance => decode::<MaintenanceRequest>(&bytes)?,
        Input::Patch => decode::<AppConfigPatch>(&bytes)?,
        Input::Selection => decode::<DeploySelection>(&bytes)?,
        Input::Job => decode::<JobInput>(&bytes)?,
        Input::Logs => {
            let Query(q) = Query::<Limit>::try_from_uri(&parts.uri)
                .map_err(|_| StatusCode::UNPROCESSABLE_ENTITY)?;
            json!({"limit": q.limit.unwrap_or(200).max(0)})
        }
        Input::Empty => Value::Null,
    };
    let (code, value) = s
        .call(op.key, id.as_deref(), input)
        .await
        .unwrap_or_else(|err| err);
    render(op, code, value)
}

fn render(op: &Operation, code: u16, value: Value) -> Result<Response, StatusCode> {
    let status = StatusCode::from_u16(code).map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    if code == 409
        && matches!(
            op.key,
            "POST /api/v1/deploy/start" | "POST /api/v1/models/{modelId}/switch"
        )
    {
        // A gate denial is a bare VerifyReport, never an error envelope.
        if value.is_object() && VerifyReport::deserialize(&value).is_ok_and(|r| !r.passed) {
            return Ok((status, Json(value)).into_response());
        }
        return Err(StatusCode::INTERNAL_SERVER_ERROR);
    }
    if matches!(code, 409 | 423 | 502) && op.key.contains("/auth/") {
        let detail = value["internalAuthError"].as_str().unwrap_or(match code {
            409 | 423 => "请先释放算力或等待当前操作完成，再变更 Google 账号。",
            _ => "Google 授权未完成，请检查登录方式、浏览器及网络代理。",
        });
        return Ok((status, Json(json!({"detail":detail}))).into_response());
    }
    if (status.is_client_error() || status.is_server_error()) && matches!(op.output, Output::Uninstall | Output::Maintenance) {
        let detail = match code {
            400 => "清理路径不安全或请求无效，操作已阻止。",
            404 => "未找到指定的模型或版本。",
            409 => "未执行操作：请先结束活动任务或切换模型，确认路径未与作品目录重叠；云端清理需已挂载 Drive。",
            423 => "当前有任务正在运行，请稍后重试。",
            _ => "操作未能完成，请重新校验后重试。",
        };
        return Ok((status, Json(json!({"detail":detail}))).into_response());
    }
    if status.is_client_error() || status.is_server_error() {
        // Never leak remote errors, URLs or unredacted tokens on this channel.
        return Err(status);
    }
    if code != op.success {
        return Err(StatusCode::INTERNAL_SERVER_ERROR);
    }
    if matches!(op.output, Output::Empty) {
        return Ok(status.into_response());
    }
    let valid = value.is_object()
        && match op.output {
            Output::Empty => unreachable!(),
            Output::Health => Health::deserialize(&value).is_ok(),
            Output::Auth => AuthStatus::deserialize(&value).is_ok(),
            Output::Config => AppConfig::deserialize(&value).is_ok(),
            Output::Status => ColabStatus::deserialize(&value).is_ok(),
            Output::Models => ModelList::deserialize(&value).is_ok(),
            Output::Uninstall => UninstallResult::deserialize(&value).is_ok(),
            Output::Maintenance => MaintenanceResult::deserialize(&value).is_ok(),
            Output::Verify => VerifyReport::deserialize(&value).is_ok(),
            Output::Pipeline => PipelineState::deserialize(&value).is_ok(),
            Output::Jobs => JobList::deserialize(&value).is_ok(),
            Output::Job => GenerationJob::deserialize(&value).is_ok(),
            Output::Gallery => Gallery::deserialize(&value).is_ok(),
            Output::Logs => LogEntries::deserialize(&value).is_ok(),
        };
    if !valid {
        return Err(StatusCode::INTERNAL_SERVER_ERROR);
    }
    Ok((status, Json(value)).into_response())
}

async fn events(State(service): State<Service>, upgrade: WebSocketUpgrade) -> Response {
    // Subscribe before replying 101: a client can POST the moment it sees
    // the upgrade, even if the task below has not started to run.
    let rx = service.subscribe();
    upgrade
        .max_frame_size(1024)
        .max_message_size(1024)
        .on_upgrade(move |socket| pipe_events(socket, rx, service))
}

async fn pipe_events(mut ws: WebSocket, mut rx: broadcast::Receiver<Value>, service: Service) {
    use broadcast::error::RecvError;
    let shutdown = service.shutdown_token();
    loop {
        let message = tokio::select! {
            _ = shutdown.cancelled() => Message::Close(Some(CloseFrame {code: 1001, reason: "server shutting down".into()})),
            incoming = ws.recv() => match incoming {
                Some(Ok(Message::Text(s))) if s.as_str() == "heartbeat" => {
                    let _ = service.call("heartbeat", None, Value::Null).await;
                    continue;
                }
                Some(Ok(Message::Close(_))) | Some(Err(_)) | None => break,
                _ => continue,
            },
            next = rx.recv() => match next {
                Ok(value) if valid_event(&value) => Message::Text(value.to_string().into()),
                Ok(_) => Message::Close(Some(CloseFrame {
                    code: 1011, reason: "invalid event".into(),
                })),
                // Do not lose a result silently. The client should refresh its
                // state via REST when reconnecting after overload.
                Err(RecvError::Lagged(_)) => Message::Close(Some(CloseFrame {
                    code: 1013, reason: "refresh state and reconnect".into(),
                })),
                Err(RecvError::Closed) => Message::Close(None),
            },
        };
        let closing = matches!(message, Message::Close(_));
        if !matches!(
            timeout(Duration::from_secs(5), ws.send(message)).await,
            Ok(Ok(()))
        ) || closing
        {
            break;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use std::collections::BTreeSet;

    #[test]
    fn method_table_follows_the_supplied_openapi_document() {
        let doc: Value = serde_yaml::from_str(include_str!("../contracts/openapi.yaml")).unwrap();
        let mut expected = BTreeSet::new();
        for (path, methods) in doc["paths"].as_object().unwrap() {
            for (method, details) in methods.as_object().unwrap() {
                for (status, response) in details["responses"].as_object().unwrap() {
                    let code = status.parse::<u16>().unwrap();
                    if (200..300).contains(&code) {
                        expected.insert((
                            format!("{} {}", method.to_uppercase(), path),
                            code,
                            details.get("requestBody").is_some(),
                            response.get("content").is_some(),
                        ));
                    }
                }
            }
        }
        let actual: BTreeSet<_> = OPERATIONS
            .iter()
            .map(|op| {
                (
                    op.key.to_owned(),
                    op.success,
                    !matches!(op.input, Input::Empty | Input::Logs),
                    !matches!(op.output, Output::Empty),
                )
            })
            .collect();
        assert_eq!(actual, expected);
        assert_eq!(actual.len(), OPERATIONS.len());
    }

    #[test]
    fn nullable_and_uncontracted_inputs_fail_closed() {
        for bytes in [
            r#"{"idleTimeoutMinutes":null}"#,
            r#"{"backupToDrive":1}"#,
            r#"{"onboardingCompleted":"yes"}"#,
            r#"{"unknown":false}"#,
            r#"{"backupToDrive":true,"backupToDrive":false}"#,
            "[]",
            "null",
        ] {
            assert!(
                decode::<AppConfigPatch>(bytes.as_bytes()).is_err(),
                "{bytes}"
            );
        }
        assert_eq!(decode::<AppConfigPatch>(b"{}").unwrap(), json!({}));
        assert_eq!(
            decode::<ColabConnect>(br#"{"gpuTier":"A100_40G"}"#).unwrap(),
            json!({"gpuTier":"A100_40G","highMem":true})
        );
        assert!(decode::<ColabConnect>(br#"{"gpuTier":"RTX"}"#).is_err());
        assert!(decode::<ColabConnect>(br#"{"gpuTier":{"T4":null}}"#).is_err());
        assert!(
            decode::<JobInput>(br#"{"modelId":"m","variantId":"v","taskId":"t","params":[]}"#)
                .is_err()
        );
    }

    #[test]
    fn websocket_envelope_requires_timestamp_and_typed_fields() {
        let mut event = json!({"type":"job.progress","timestamp":"2026-01-01T12:00:00Z",
            "payload":{"jobId":"a","progress":1,"stepLabel":"sampling"}});
        assert!(valid_event(&event));
        event["payload"]["etaSeconds"] = Value::Null;
        assert!(!valid_event(&event));
        event["payload"]["etaSeconds"] = json!(1);
        event["timestamp"] = json!("yesterday");
        assert!(!valid_event(&event));
        event["timestamp"] = json!("2026-01-01T12:00:00Z");
        event["type"] = json!("heartbeat");
        assert!(
            !valid_event(&event),
            "heartbeat is inbound text, not an event"
        );
    }

    #[test]
    fn rejects_foreign_hosts_and_cross_origin_posts_and_upgrades() {
        let request = |host: &str, origin: &str| {
            Request::builder()
                .uri("/ws/events")
                .header("host", host)
                .header("origin", origin)
                .body(Body::empty())
                .unwrap()
        };
        for origin in [
            "tauri://localhost",
            "https://tauri.localhost",
            "http://tauri.localhost",
            "http://127.0.0.1:8765",
        ] {
            assert!(allowed_origin(&request("127.0.0.1:8765", origin)).is_ok());
        }
        for host in [
            "127.0.0.1.attacker.example",
            "localhost:80@remote.example",
            "127.0.0.1:80:1",
            "127.0.0.1:0",
            "127.0.0.1:70000",
        ] {
            assert!(allowed_origin(&request(host, "tauri://localhost")).is_err());
        }
        for origin in [
            "null",
            "file://",
            "http://localhost:12345",
            "https://tauri.localhost.evil",
        ] {
            assert_eq!(
                allowed_origin(&request("127.0.0.1:8765", origin)),
                Err(StatusCode::FORBIDDEN)
            );
        }
        let mut multiple = request("localhost:8765", "tauri://localhost");
        multiple
            .headers_mut()
            .append(header::ORIGIN, HeaderValue::from_static("null"));
        assert!(allowed_origin(&multiple).is_err());
    }

    #[test]
    fn unexpected_service_data_does_not_leak_on_wire() {
        let auth = OPERATIONS
            .iter()
            .find(|op| op.key == "GET /api/v1/auth/status")
            .unwrap();
        for response in [
            json!({"authenticated":true,"secret":"no"}),
            json!({"authenticated":false,"email":null}),
        ] {
            assert_eq!(
                render(auth, 200, response).unwrap_err(),
                StatusCode::INTERNAL_SERVER_ERROR
            );
        }
        assert_eq!(
            render(auth, 503, json!({"detail":"secret"})).unwrap_err(),
            StatusCode::SERVICE_UNAVAILABLE
        );
        let start = OPERATIONS
            .iter()
            .find(|op| op.key == "POST /api/v1/deploy/start")
            .unwrap();
        assert_eq!(
            render(start, 409, json!({"detail":"bad"})).unwrap_err(),
            StatusCode::INTERNAL_SERVER_ERROR
        );
    }
}
