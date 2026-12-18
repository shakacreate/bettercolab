use super::*;
use crate::managed_files;
use std::path::Path;

fn add(left: u64, right: u64) -> Result<u64, Reply> {
    left.checked_add(right).ok_or_else(|| bad(502))
}
impl Service {
    pub(super) fn maintenance(&self, body: &Value) -> Response {
        let _lease = self.lease().map_err(|_| bad(409))?;
        let r = models::MaintenanceRequest::deserialize(body).map_err(|_| bad(409))?;
        let old = self.memory().config.clone();
        let output = Path::new(old["localOutputDir"].as_str().ok_or_else(|| bad(500))?);
        let (deleted, bytes, config) = match r.action {
            models::MaintenanceAction::ClearCache => {
                let plan =
                    managed_files::temp_cleanup(&self.0.state_dir, output).map_err(|_| bad(409))?;
                let (n, b) = plan.apply().map_err(|_| bad(500))?;
                let mut m = self.memory();
                m.logs.clear();
                m.checks = json!({});
                (n, b, old)
            }
            models::MaintenanceAction::ResetConfig => {
                if self.memory().runtime["state"] != "disconnected" {
                    return Err(bad(409));
                }
                let path = self.0.state_dir.join("config.json");
                managed_files::disjoint(&path, output).map_err(|_| bad(409))?;
                let dir = managed_files::Dir::open(&self.0.state_dir, false)
                    .map_err(|_| bad(409))?
                    .ok_or_else(|| bad(500))?;
                dir.regular("config.json").map_err(|_| bad(409))?;
                let config = json!({"driveModelsRoot":"/content/drive/MyDrive/BetterColab/models",
                    "localOutputDir":old["localOutputDir"],"backupToDrive":false,
                    "defaultModelId":self.0.models[0]["id"],"defaultVariantId":self.0.models[0]["variants"][0]["id"],
                    "preferredGpuTier":"AUTO","idleTimeoutMinutes":30,"onboardingCompleted":false});
                valid_config(&config).map_err(|_| bad(500))?;
                self.0.backend.set_proxy("").map_err(|_| bad(500))?;
                if save_json(&dir.path.join("config.json"), &config).is_err() {
                    let _ = self
                        .0
                        .backend
                        .set_proxy(old["networkProxyUrl"].as_str().unwrap_or(""));
                    return Err(bad(500));
                }
                let mut m = self.memory();
                m.checks = json!({});
                m.config = config.clone();
                (0, 0, config)
            }
        };
        ok(json!({"deletedFiles":deleted,"freedBytes":bytes,"config":config}))
    }

    pub(super) async fn uninstall(&self, mid: &str, body: &Value) -> Response {
        let _lease = self.lease().map_err(|_| bad(409))?;
        let req = models::UninstallSelection::deserialize(body).map_err(|_| bad(409))?;
        let vid = &req.variant_id;
        let only = req.clean_residuals_only.unwrap_or(false);
        let mut input = self.selection(mid, vid)?;
        let state = self.status();
        if state["activeModelId"] == mid
            && (state["activeVariantId"].is_null() || state["activeVariantId"] == *vid)
        {
            return Err(bad(409));
        }
        let local = req.scope != models::RemovalScope::Drive;
        let remote = req.scope != models::RemovalScope::Local;
        if remote
            && (!self.connected()
                || self.run("auth_status", &Value::Null).await?["driveMounted"] != true)
        {
            return Err(bad(409));
        }
        let plan = if local {
            Some(managed_files::plan(&input, only).map_err(|_| bad(409))?)
        } else {
            None
        };
        input["cleanResidualsOnly"] = json!(only);
        let (mut n, mut bytes) = (0, 0);
        if remote {
            // Invalidate cached approvals before a potentially partial remote operation.
            if let Some(checks) = self.memory().checks[mid].as_object_mut() {
                checks.remove(vid);
            }
            let v = self.run("uninstall", &input).await?;
            n = v["deletedFiles"].as_u64().ok_or_else(|| bad(502))?;
            bytes = v["freedBytes"].as_u64().ok_or_else(|| bad(502))?;
        }
        if let Some(plan) = plan {
            let (ln, lb) = plan.apply().map_err(|_| bad(500))?;
            n = add(n, ln)?;
            bytes = add(bytes, lb)?;
        }
        let report = if remote {
            let report = self.verify(&input).await?;
            if let Ok(Ok(obs)) = tokio::time::timeout(
                Duration::from_secs(5),
                self.0.backend.run("sample", &Value::Null, self.emitter()),
            )
            .await
            {
                runtime::observe(&mut self.memory().runtime, &obs);
            }
            report
        } else {
            // A local report describes the mirror even if Drive is offline. It
            // is never written into checks, which stores cloud observations only.
            let snapshot = input.clone();
            let rows = tokio::task::spawn_blocking(move || managed_files::stats(&snapshot))
                .await
                .map_err(|_| bad(500))?
                .map_err(|_| bad(409))?;
            input["config"]["driveModelsRoot"] = json!(self.0.state_dir.join("models"));
            catalog::report(&input, &rows).map_err(|_| bad(500))?
        };
        let result = json!({"deletedFiles":n,"freedBytes":bytes,"verifyReport":report,"colabStatus":self.status()});
        let mut event = result.clone();
        event["modelId"] = json!(mid);
        event["variantId"] = json!(vid);
        event["scope"] = json!(req.scope);
        event["cleanResidualsOnly"] = json!(only);
        self.emit("model.uninstalled", event);
        ok(result)
    }
}
