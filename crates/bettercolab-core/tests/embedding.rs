//! Native Tauri entry, shutdown and resource ownership beyond the 12 gates.
use bettercolab_core::{start_loopback_server, BUNDLED_CATALOG};
use futures_util::StreamExt;
use std::{net::Ipv4Addr, path::PathBuf, time::Duration};
use tokio::{net::TcpListener, time::timeout};

#[tokio::test]
async fn invalid_catalog_and_relative_state_fail_at_boot() {
    let dir = tempfile::tempdir().unwrap();
    for input in ["{", "{}", r#"{"models":[]}"#] {
        assert!(start_loopback_server(0, dir.path().to_owned(), input)
            .await
            .is_err());
    }
    assert!(
        start_loopback_server(0, PathBuf::from("relative"), BUNDLED_CATALOG)
            .await
            .is_err()
    );
}

#[tokio::test]
async fn local_port_is_exclusive_and_reusable_after_shutdown() {
    let dir = tempfile::tempdir().unwrap();
    let h = start_loopback_server(0, dir.path().to_owned(), BUNDLED_CATALOG)
        .await
        .unwrap();
    let addr = h.local_addr();
    assert_eq!(addr.ip(), Ipv4Addr::LOCALHOST);
    assert!(!h.is_finished());
    assert!(
        start_loopback_server(addr.port(), dir.path().to_owned(), BUNDLED_CATALOG)
            .await
            .is_err()
    );
    h.shutdown().await.unwrap();
    let h = start_loopback_server(addr.port(), dir.path().to_owned(), BUNDLED_CATALOG)
        .await
        .unwrap();
    h.shutdown().await.unwrap();
}

#[tokio::test]
async fn drop_requests_shutdown_even_with_websocket_alive() {
    let dir = tempfile::tempdir().unwrap();
    let h = start_loopback_server(0, dir.path().to_owned(), BUNDLED_CATALOG)
        .await
        .unwrap();
    let addr = h.local_addr();
    let (mut ws, _) = tokio_tungstenite::connect_async(format!("ws://{addr}/ws/events"))
        .await
        .unwrap();
    drop(h);
    timeout(Duration::from_secs(3), async {
        while let Some(Ok(msg)) = ws.next().await {
            if msg.is_close() {
                break;
            }
        }
        while TcpListener::bind(addr).await.is_err() {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .expect("dropping the handle must stop the listener and WebSocket");
}
