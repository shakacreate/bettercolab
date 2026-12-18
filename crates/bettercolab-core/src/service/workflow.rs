//! The cache is for display only. Neither the 409 boundary nor the load step
//! may consume a cached result; every gate reads the mounted Drive again.
use super::*;

pub(super) fn initial() -> Value {
    let stages = [
        ("auth", "Google 授权"),
        ("instance", "Colab 实例"),
        ("drive", "挂载 Drive"),
        ("verify", "权重校验"),
        ("deploy", "部署锁定环境"),
        ("tunnel", "本地转发与健康检查"),
    ];
    json!({"overallStatus":"idle","stages":stages.into_iter().map(|(id,label)|
        json!({"id":id,"label":label,"status":"pending"})).collect::<Vec<_>>()})
}

impl Service {
    fn stage(&self, n: usize, status: &str, overall: &str) {
        let mut m = self.memory();
        m.pipeline["overallStatus"] = json!(overall);
        m.pipeline["stages"][n]["status"] = json!(status);
        self.emit("pipeline.update", m.pipeline.clone());
    }
    fn fail_stage(&self, n: usize, e: Reply) -> Reply {
        if e.0 == 409 && e.1["passed"] == false {
            self.stage(n, "blocked", "blocked");
        } else {
            self.stage(n, "error", "error");
        }
        e
    }
    pub(super) async fn verify(&self, input: &Value) -> Result<Value, Reply> {
        let mid = input["manifest"]["id"].as_str().unwrap();
        let vid = input["variant"]["id"].as_str().unwrap();
        if let Some(map) = self.memory().checks[mid].as_object_mut() {
            map.remove(vid);
        }
        self.log("INFO", "verify", "VERIFYING：正在校验 Drive 全部文件。");
        let observed = self.run("stat", input).await?;
        let report = catalog::report(input, &observed).map_err(|_| bad(502))?;
        let mut payload = json!({});
        for key in [
            "modelId",
            "variantId",
            "passed",
            "verifiedCount",
            "totalCount",
            "blockReason",
        ] {
            if let Some(value) = report.get(key) {
                payload[key] = value.clone();
            }
        }
        self.memory().checks[mid][vid] = report.clone();
        self.emit("verify.result", payload);
        Ok(report)
    }
    async fn gate(&self, input: &Value) -> Result<(), Reply> {
        let report = self.verify(input).await?;
        if report["passed"] != true {
            return Err((409, report));
        }
        Ok(())
    }
    async fn download(&self, mut input: Value) -> Result<(), Reply> {
        let observed = self.run("stat", &input).await?;
        let pre = catalog::report(&input, &observed).map_err(|_| bad(502))?;
        let files: Vec<_> = input["variant"]["files"]
            .as_array()
            .unwrap()
            .iter()
            .zip(pre["files"].as_array().unwrap())
            .filter(|(_, s)| s["status"] != "verified")
            .map(|(f, _)| f.clone())
            .collect();
        input["files"] = json!(files);
        self.log("INFO", "download", "DOWNLOADING：仅同步缺失或损坏的文件。");
        let transfer = if files.is_empty() {
            Ok(Value::Null)
        } else {
            self.run("download", &input).await
        };
        // Even failed transfers should refresh the repair list and residuals.
        let checked = self.gate(&input).await;
        transfer?;
        checked?;
        if input["backupLocal"] == true {
            self.log(
                "INFO",
                "local-mirror",
                "Drive 权重已校验，正在同步并校验本地副本。",
            );
            self.run("mirror", &input).await?;
            self.log("INFO", "local-mirror", "本地权重副本已通过完整性校验。");
        }
        Ok(())
    }
    async fn initialize(&self, input: &Value) -> Result<(), Reply> {
        let mut pipeline = initial();
        pipeline["targetModelId"] = input["manifest"]["id"].clone();
        pipeline["targetVariantId"] = input["variant"]["id"].clone();
        self.memory().pipeline = pipeline;
        self.stage(0, "running", "running");
        let auth = self
            .run("auth_status", &Value::Null)
            .await
            .map_err(|e| self.fail_stage(0, e))?;
        if auth["authenticated"] != true {
            return Err(self.fail_stage(0, bad(401)));
        }
        self.stage(0, "done", "running");
        self.stage(1, "running", "running");
        if !self.connected() {
            self.allocate(&json!({"gpuTier":input["config"]["preferredGpuTier"],"highMem":true}))
                .await
                .map_err(|e| self.fail_stage(1, e))?;
        }
        self.stage(1, "done", "running");
        self.stage(2, "running", "running");
        let auth = self
            .run("auth_status", &Value::Null)
            .await
            .map_err(|e| self.fail_stage(2, e))?;
        if auth["driveMounted"] != true {
            return Err(self.fail_stage(2, bad(502)));
        }
        self.stage(2, "done", "running");
        self.stage(3, "running", "running");
        self.gate(input).await.map_err(|e| self.fail_stage(3, e))?;
        self.stage(3, "done", "running");
        let available = self.status()["vramTotalGb"].as_f64().unwrap_or(0.);
        if available < input["variant"]["minVramGb"].as_f64().unwrap_or(4.) {
            self.log("WARN", "deploy", "当前设备的显存低于配方要求。");
            return Err(self.fail_stage(4, bad(400)));
        }
        Ok(())
    }
    async fn load(&self, input: &Value) -> Result<(), Reply> {
        let status = self.status();
        let mid = &input["manifest"]["id"];
        let vid = &input["variant"]["id"];
        if status["activeModelId"] == *mid && status["activeVariantId"] == *vid {
            self.stage(4, "done", "running");
            self.stage(5, "done", "ready");
            return Ok(());
        }
        // Run another fresh gate after handing work to a background task;
        // never unload the old model if preflight or this check fails.
        self.gate(input).await.map_err(|e| self.fail_stage(3, e))?;
        self.stage(4, "running", "running");
        if status.get("activeModelId").is_some() {
            self.run("unload", input)
                .await
                .map_err(|e| self.fail_stage(4, e))?;
            let mut m = self.memory();
            let runtime = m.runtime.as_object_mut().unwrap();
            for key in ["activeModelId", "activeVariantId", "tunnelPort"] {
                runtime.remove(key);
            }
        }
        if let Err(e) = self.run("deploy", input).await {
            let _ = self.run("unload", input).await;
            return Err(self.fail_stage(4, e));
        }
        self.stage(4, "done", "running");
        self.stage(5, "running", "running");
        // Long installations can outlive Drive changes: block activation too.
        let activated = async {
            self.gate(input).await?;
            let tunnel = self.run("tunnel", input).await?;
            tunnel["tunnelPort"]
                .as_u64()
                .filter(|p| (1..=65535).contains(p))
                .ok_or_else(|| bad(502))
        }
        .await;
        let port = match activated {
            Ok(port) => port,
            Err(e) => {
                let _ = self.run("unload", input).await;
                return Err(self.fail_stage(5, e));
            }
        };
        {
            let mut m = self.memory();
            m.runtime["activeModelId"] = mid.clone();
            m.runtime["activeVariantId"] = vid.clone();
            m.runtime["tunnelPort"] = json!(port);
        }
        self.emit("model.switched", json!({"modelId":mid,"variantId":vid}));
        self.stage(5, "done", "ready");
        Ok(())
    }

    pub(super) async fn workflow(
        &self,
        action: &str,
        mid: &str,
        vid: &str,
        backup: bool,
    ) -> Response {
        let lease = self.lease()?;
        let mut input = self.selection(mid, vid)?;
        input["backupLocal"] = json!(backup);
        if action == "verify" {
            if !self.connected() {
                return Err(bad(400));
            }
            return ok(self.verify(&input).await?);
        }
        if !catalog::pinned(&input)
            || crate::deploy::validate_recipe(
                &input["manifest"],
                &input["variant"],
                input["config"]["driveModelsRoot"].as_str().unwrap(),
            )
            .is_err()
        {
            self.log(
                "WARN",
                "catalog",
                "配方尚未完整锁定，请先核实 Git 提交、依赖和权重版本。未发起云端操作。",
            );
            return Err(bad(400));
        }
        match action {
            "download" | "resume-missing" => {
                if !self.connected() {
                    return Err(bad(400));
                }
                if let Some(map) = self.memory().checks[mid].as_object_mut() {
                    map.remove(vid);
                }
                let service = self.clone();
                tokio::spawn(async move {
                    let _lease = lease;
                    if service.download(input).await.is_err() {
                        service.log("WARN", "download", "同步未通过校验，请核查下载结果。");
                    }
                });
                Ok((202, Value::Null))
            }
            "switch" | "start" => {
                if action == "switch" && !self.connected() {
                    return Err(bad(400));
                }
                // No implicit VM request if local workflow inputs are absent.
                // On an existing VM return the manifest's precise 409 first.
                let had_instance = self.connected();
                if !had_instance && self.0.backend.preflight(&input).await.is_err() {
                    self.log(
                        "WARN",
                        "deploy",
                        "请检查锁定环境与本地工作流。尚未申请实例。",
                    );
                    return Err(bad(400));
                }
                self.initialize(&input).await?;
                if had_instance && self.0.backend.preflight(&input).await.is_err() {
                    self.log(
                        "WARN",
                        "deploy",
                        "请检查锁定环境与本地工作流。未卸载当前模型。",
                    );
                    return Err(self.fail_stage(4, bad(400)));
                }
                if action == "switch" {
                    self.load(&input).await?;
                    return ok(Value::Null);
                }
                let service = self.clone();
                tokio::spawn(async move {
                    let _lease = lease;
                    let _ = service.load(&input).await;
                });
                Ok((202, Value::Null))
            }
            _ => Err(bad(404)),
        }
    }
}
