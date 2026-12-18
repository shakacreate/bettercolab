//! Boot the real entry point, read the loopback health endpoint and stop.
//! No login, Drive operation or GPU allocation occurs.
use anyhow::{ensure, Result};
use bettercolab_core::{start_loopback_server, BUNDLED_CATALOG};
use serde_json::Value;

#[tokio::main]
async fn main() -> Result<()> {
    let app_data = tempfile::tempdir()?;
    let server = start_loopback_server(0, app_data.path().to_owned(), BUNDLED_CATALOG).await?;
    let client = reqwest::Client::builder().no_proxy().build()?;
    let base = format!("http://{}/api/v1", server.local_addr());
    let health: Value = client
        .get(format!("{base}/health"))
        .send()
        .await?
        .error_for_status()?
        .json()
        .await?;
    ensure!(health["status"] == "ok", "bad health response");
    let models: Value = client
        .get(format!("{base}/models"))
        .send()
        .await?
        .error_for_status()?
        .json()
        .await?;
    let n = models["models"].as_array().map_or(0, Vec::len);
    ensure!(n > 0, "empty embedded catalog");
    println!("{}: {}; catalog={n}", server.local_addr(), health);
    server.shutdown().await?;
    Ok(())
}
