//! Real loopback tests for the public entry point. No OAuth, Google traffic or GPU.
use std::time::Duration;

use bettercolab_core::{start_loopback_server, BUNDLED_CATALOG};
use futures_util::StreamExt;
use reqwest::{Client, Method, StatusCode};
use tokio::time::timeout;
use tokio_tungstenite::{
    connect_async,
    tungstenite::{client::IntoClientRequest, protocol::frame::coding::CloseCode, Error, Message},
};

#[tokio::test]
async fn tauri_preflight_is_method_specific_and_rejects_untrusted_writes() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let handle = start_loopback_server(0, dir.path().into(), BUNDLED_CATALOG).await?;
    let client = Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(5))
        .build()?;
    let base = format!("http://{}/api/v1", handle.local_addr());
    for (path, method, origin, status) in [
        (
            "config",
            "PATCH",
            "tauri://localhost",
            StatusCode::NO_CONTENT,
        ),
        (
            "models/wan-2.1/switch",
            "POST",
            "https://tauri.localhost",
            StatusCode::NO_CONTENT,
        ),
        (
            "config",
            "POST",
            "tauri://localhost",
            StatusCode::METHOD_NOT_ALLOWED,
        ),
        ("config", "PATCH", "null", StatusCode::FORBIDDEN),
    ] {
        let response = client
            .request(Method::OPTIONS, format!("{base}/{path}"))
            .header("origin", origin)
            .header("access-control-request-method", method)
            .header("access-control-request-headers", "content-type")
            .send()
            .await?;
        assert_eq!(response.status(), status);
        if status.is_success() {
            assert_eq!(response.headers()["access-control-allow-origin"], origin);
        } else {
            assert!(!response
                .headers()
                .contains_key("access-control-allow-origin"));
        }
    }
    // A browser can send simple requests without a preflight. Deny them
    // before even starting a Service operation, not just reading its response.
    let denied = client
        .post(format!("{base}/auth/logout"))
        .header("origin", "https://foreign.example")
        .send()
        .await?;
    assert_eq!(denied.status(), StatusCode::FORBIDDEN);
    let protected = client
        .patch(format!("{base}/config"))
        .header("origin", "https://foreign.example")
        .json(&serde_json::json!({"backupToDrive":true}))
        .send()
        .await?;
    assert_eq!(protected.status(), StatusCode::FORBIDDEN);
    let config = client
        .get(format!("{base}/config"))
        .send()
        .await?
        .json::<serde_json::Value>()
        .await?;
    assert_eq!(config["backupToDrive"], false);
    drop(client);
    handle.shutdown().await
}

#[tokio::test]
async fn websocket_checks_origin_before_upgrade_and_closes_on_shutdown() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let handle = start_loopback_server(0, dir.path().into(), BUNDLED_CATALOG).await?;
    let url = format!("ws://{}/ws/events", handle.local_addr());
    let mut denied = url.as_str().into_client_request()?;
    denied
        .headers_mut()
        .insert("origin", "https://foreign.example".parse()?);
    let failed = timeout(Duration::from_secs(5), connect_async(denied)).await?;
    assert!(
        matches!(failed, Err(Error::Http(response)) if response.status()==StatusCode::FORBIDDEN)
    );

    let mut local = url.as_str().into_client_request()?;
    local
        .headers_mut()
        .insert("origin", "http://tauri.localhost".parse()?);
    let (mut ws, reply) = timeout(Duration::from_secs(5), connect_async(local)).await??;
    assert_eq!(reply.status(), StatusCode::SWITCHING_PROTOCOLS);
    handle.shutdown().await?;
    let close = timeout(Duration::from_secs(5), ws.next()).await?;
    assert!(
        matches!(close, Some(Ok(Message::Close(Some(reason)))) if reason.code == CloseCode::Away)
    );
    Ok(())
}
