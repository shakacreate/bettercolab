//! BetterColab's in-process control plane. Opening a listener does not log into
//! Google, request a runtime, download weights or start any third-party process.
//!
//! Retain the returned handle for the app lifetime and explicitly await shutdown
//! before exiting to get a confirmed release result. Drop requests shutdown,
//! but no asynchronous cleanup is guaranteed if the OS kills the process.
#![forbid(unsafe_code)]
pub mod api;
pub mod deploy;
pub mod models;
mod managed_files;
pub mod service;
pub mod transport;

use anyhow::{Context, Result};
use service::Service;
use std::{
    net::{Ipv4Addr, SocketAddr},
    path::PathBuf,
    sync::Arc,
    time::Duration,
};
use tokio::{net::TcpListener, task::JoinHandle};
use tokio_util::sync::CancellationToken;
use transport::{GoogleTransport, OAuthPlatform};

pub const DEFAULT_PORT: u16 = 8765;
/// Unchanged sample data. It is deliberately not deployable until pinned.
pub const BUNDLED_CATALOG: &str = include_str!("../contracts/catalog.v1.json");

/// The rustls-tls convenience feature normally links ring. The no-provider
/// WebPKI variant lets us install a pure Rust implementation instead. Never
/// override a provider already chosen by the host application.
pub fn install_tls_provider() -> Result<()> {
    anyhow::ensure!(
        graviola::util::is_cpu_supported(),
        "This device lacks the CPU features required by the Rust TLS provider"
    );
    if rustls::crypto::CryptoProvider::get_default().is_none() {
        let _ = rustls_graviola::default_provider().install_default();
    }
    Ok(())
}

#[must_use = "Keep the handle alive for the lifetime of your app"]
pub struct ServerHandle {
    addr: SocketAddr,
    stop: CancellationToken,
    task: Option<JoinHandle<Result<()>>>,
}

impl ServerHandle {
    pub fn local_addr(&self) -> SocketAddr {
        self.addr
    }
    pub fn port(&self) -> u16 {
        self.addr.port()
    }
    pub fn is_finished(&self) -> bool {
        self.task.as_ref().is_none_or(JoinHandle::is_finished)
    }
    /// Signal the service to stop and wait for the billable VM to be released.
    /// Errors must be surfaced to the owner, not treated as proof of release.
    pub async fn shutdown(mut self) -> Result<()> {
        self.stop.cancel();
        if let Some(task) = self.task.take() {
            task.await.context("loopback task aborted")??;
        }
        Ok(())
    }
}

impl Drop for ServerHandle {
    fn drop(&mut self) {
        self.stop.cancel();
    }
}

/// Launch the contract-compatible server on IPv4 loopback. Pass DEFAULT_PORT
/// for production defaults, or 0 for an OS-selected ephemeral port.
pub async fn start_loopback_server(
    port: u16,
    state_dir: PathBuf,
    catalog_json: &str,
) -> Result<ServerHandle> {
    install_tls_provider()?;
    let service = Service::new(state_dir, catalog_json).await?;
    start_with_service(port, service).await
}

/// Production Android entry: Tauri supplies its native browser/Google identity
/// and credential store. It does not expose a second OAuth control API.
pub async fn start_with_platform(
    port: u16,
    state_dir: PathBuf,
    catalog_json: &str,
    platform: Arc<dyn OAuthPlatform>,
) -> Result<ServerHandle> {
    install_tls_provider()?;
    let transport = Arc::new(GoogleTransport::with_platform(&state_dir, platform)?);
    let service = Service::with_transport(state_dir, catalog_json, transport).await?;
    start_with_service(port, service).await
}

/// Useful for host adapters and offline tests. To avoid TCP entirely, the host
/// may instead pass the same service to api::router and own service.shutdown().
pub async fn start_with_service(port: u16, service: Service) -> Result<ServerHandle> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, port))
        .await
        .context("failed to bind BetterColab on IPv4 loopback")?;
    let addr = listener.local_addr()?;
    let stop = CancellationToken::new();
    let shutting_down = stop.clone();
    let task = tokio::spawn(async move {
        use std::future::IntoFuture;
        let endpoint = axum::serve(listener, api::router(service.clone()))
            .with_graceful_shutdown(shutting_down.clone().cancelled_owned())
            .into_future();
        tokio::pin!(endpoint);
        let service_stop = service.shutdown_token();
        tokio::select! {
            result = &mut endpoint => {
                service.shutdown().await?;
                result.context("loopback server exited")
            }
            _ = async {
                tokio::select! { _ = shutting_down.cancelled() => (), _ = service_stop.cancelled() => () }
            } => {
                shutting_down.cancel();
                // Graceful HTTP drain must not delay billable VM release,
                // e.g. when a local client has left a partial request open.
                let (release, drain)=tokio::join!(service.shutdown(),
                    tokio::time::timeout(Duration::from_secs(5), &mut endpoint));
                release?;
                drain.context("loopback drain timed out")?.context("loopback shutdown")
            }
        }
    });
    Ok(ServerHandle {
        addr,
        stop,
        task: Some(task),
    })
}
