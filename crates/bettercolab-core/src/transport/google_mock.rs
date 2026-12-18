//! Wire-level tests against a recorded sequence of HTTP fixtures on loopback.
//! No CLI or mock "allocated" boolean replaces the production request builder.
//! No real OAuth exchange, Google connection, VM, or CU is exercised here.
use super::Gateway;
use axum::{
    body::Bytes,
    http::{HeaderMap, Method, StatusCode, Uri},
    Router,
};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, VecDeque},
    sync::{Arc, Mutex},
};
use tokio::net::TcpListener;

struct Captured {
    verb: Method,
    path: String,
    args: HashMap<String, String>,
    headers: HeaderMap,
    body: Bytes,
}

async fn local(replies: Vec<(u16, Value)>) -> (Gateway, Arc<Mutex<Vec<Captured>>>) {
    let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let responses = Arc::new(Mutex::new(VecDeque::from(replies)));
    let calls = Arc::new(Mutex::new(vec![]));
    let records = calls.clone();
    let app = Router::new().fallback(
        move |verb: Method, uri: Uri, headers: HeaderMap, body: Bytes| {
            let records = records.clone();
            let responses = responses.clone();
            async move {
                let args = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
                    .into_owned()
                    .collect();
                records.lock().unwrap().push(Captured {
                    verb,
                    path: uri.path().to_owned(),
                    args,
                    headers,
                    body,
                });
                let (code, data) = responses
                    .lock()
                    .unwrap()
                    .pop_front()
                    .unwrap_or((500, json!({"unexpected":true})));
                (
                    StatusCode::from_u16(code).unwrap(),
                    format!(")]}}'\n{data}"),
                )
            }
        },
    );
    tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    (Gateway::for_test(port), calls)
}

fn assignment() -> Value {
    json!({"accelerator":"A100","endpoint":"only-test-session",
        "runtimeProxyInfo":{"url":"https://8080-offline.us-west1-0.prod.colab.dev/",
            "token":"test-runtime-credential","tokenExpiresInSeconds":3600}})
}

#[tokio::test]
async fn local_http_credits_allocate_drive_and_release() {
    let (gateway, log) = local(vec![
        (
            200,
            json!({"currentBalance":"10.5","consumptionRateHourly":2}),
        ),
        (200, json!({"token":"allocate-csrf"})),
        (200, assignment()),
        (200, json!({"token":"drive-csrf"})),
        (200, json!({"success":true})),
        (200, json!({"success":true})),
        (200, json!({"token":"release-csrf"})),
        (200, json!({})),
    ])
    .await;
    assert_eq!(gateway.credits().await.unwrap(), (10.5, 2.0));
    let vm = gateway.allocate("A100_80G", true).await.unwrap();
    assert_eq!(vm.endpoint, "only-test-session");
    gateway.acknowledge().await;
    gateway.propagate(&vm).await.unwrap();
    gateway.release(&vm.endpoint).await.unwrap();

    let seen = log.lock().unwrap();
    assert_eq!(seen.len(), 8);
    for c in seen.iter() {
        assert_eq!(c.headers["authorization"], "Bearer fixture-token");
        assert_eq!(c.headers["x-colab-client-agent"], "colab-cli");
        assert_eq!(c.args["authuser"], "0");
        assert!(!c.args.values().any(|s| s.contains("fixture-token")));
    }
    assert_eq!(seen[0].path, "/tun/m/ccu-info");
    assert_eq!(seen[1].verb, Method::GET);
    assert_eq!(seen[2].verb, Method::POST);
    assert_eq!(seen[1].args, seen[2].args);
    for c in &seen[1..3] {
        assert_eq!(c.path, "/tun/m/assign");
        assert_eq!(c.args["nbh"].len(), 44);
        assert!(c.args["nbh"].ends_with("........"));
        assert_eq!(c.args["variant"], "GPU");
        assert_eq!(c.args["accelerator"], "A100");
        assert_eq!(c.args["shape"], "hm");
    }
    assert_eq!(seen[2].headers["x-goog-colab-token"], "allocate-csrf");
    for (index, c) in seen[3..6].iter().enumerate() {
        assert_eq!(c.path, "/tun/m/credentials-propagation/only-test-session");
        assert_eq!(c.args["authtype"], "dfs_ephemeral");
        assert_eq!(c.args["propagate"], "true");
        assert_eq!(c.args["record"], "false");
        assert_eq!(c.args["dryrun"], if index == 2 { "false" } else { "true" });
        if index == 0 {
            assert_eq!(c.verb, Method::GET);
            continue;
        }
        assert_eq!(c.verb, Method::POST);
        assert_eq!(c.headers["x-goog-colab-token"], "drive-csrf");
        let body = std::str::from_utf8(&c.body).unwrap();
        assert!(body.contains("name=\"file_id\""));
        assert!(
            !body.contains("filename="),
            "must be text; not an actual file"
        );
    }
    for c in &seen[6..] {
        assert_eq!(c.path, "/tun/m/unassign/only-test-session");
    }
    assert_eq!(seen[6].verb, Method::GET);
    assert_eq!(seen[7].verb, Method::POST);
    assert_eq!(seen[7].headers["x-goog-colab-token"], "release-csrf");
}

#[tokio::test]
async fn ambiguous_allocation_is_reconciled_by_nonce_without_second_post() {
    let (gateway, log) = local(vec![
        (200, json!({"token":"csrf"})),
        (503, json!({"error":"secret internal status"})),
        (200, assignment()),
        (200, json!({"token":"release"})),
        (200, json!({})),
    ])
    .await;
    let e = gateway.allocate("T4", false).await.err().unwrap();
    assert!(!e.to_string().contains("secret"));
    assert!(gateway.pending().await);
    assert!(gateway.allocate("L4", false).await.is_err());
    gateway.reconcile_and_release().await.unwrap();
    assert!(!gateway.pending().await);
    let seen = log.lock().unwrap();
    assert_eq!(seen.len(), 5);
    assert_eq!(
        seen.iter()
            .filter(|c| c.path == "/tun/m/assign" && c.verb == Method::POST)
            .count(),
        1
    );
    assert_eq!(seen[2].verb, Method::GET);
    assert_eq!(seen[0].args, seen[2].args);
    assert_eq!(seen[4].path, "/tun/m/unassign/only-test-session");
}

#[tokio::test]
async fn throttled_preflight_does_not_retry_or_request_a_gpu() {
    let (gateway, log) = local(vec![(429, json!({"token":"do-not-log"}))]).await;
    let err = gateway.allocate("AUTO", false).await.err().unwrap();
    assert!(!err.to_string().contains("do-not-log"));
    assert!(!gateway.pending().await);
    assert_eq!(log.lock().unwrap().len(), 1);
    assert_eq!(log.lock().unwrap()[0].verb, Method::GET);
}

#[tokio::test]
async fn relaunch_releases_only_same_account_same_nonce_without_reposting() {
    let dir = tempfile::tempdir().unwrap();
    let (mut original, history) = local(vec![
        (200, json!({"token":"allocate-csrf"})),
        (200, assignment()),
    ])
    .await;
    original.state_dir = Some(dir.path().to_path_buf());
    original.auth.seed_fixture_identity("original-user").await;
    let vm = original.allocate("T4", false).await.unwrap();
    original.acknowledge().await;
    let nbh = history.lock().unwrap()[0].args["nbh"].clone();
    let path = super::Journal::path(dir.path());
    let data = std::fs::read_to_string(&path).unwrap();
    for sensitive in [
        "fixture-token",
        "allocate-csrf",
        "original-user",
        "test-runtime-credential",
        "only-test-session",
    ] {
        assert!(!data.contains(sensitive));
    }
    drop(vm);
    drop(original);
    let (mut restarted, calls) = local(vec![
        (200, assignment()),
        (200, json!({"token":"release-csrf"})),
        (200, json!({})),
    ])
    .await;
    restarted.state_dir = Some(dir.path().to_path_buf());
    restarted.auth.seed_fixture_identity("different-user").await;
    assert!(restarted.reconcile_and_release().await.is_err());
    assert!(calls.lock().unwrap().is_empty());
    assert!(path.is_file());
    restarted.auth.seed_fixture_identity("original-user").await;
    restarted.reconcile_and_release().await.unwrap();
    assert!(!path.exists());
    let seen = calls.lock().unwrap();
    assert_eq!(seen.len(), 3);
    assert_eq!(seen[0].verb, Method::GET);
    assert_eq!(seen[0].args["nbh"], nbh);
    assert_eq!(seen[2].path, "/tun/m/unassign/only-test-session");
}
