//! Single-consumer job queue. Remote paths come from the engine, never from
//! user parameters. Local publication precedes the optional nonfatal backup.
use super::*;

pub(super) struct Queued {
    input: Value,
    cancel: CancellationToken,
    backup: bool,
}

fn extension_for(kind: &str, ext: &str) -> bool {
    match kind {
        "image" => matches!(
            ext,
            "png" | "webp" | "jpg" | "jpeg" | "avif" | "bmp" | "tiff"
        ),
        "video" => matches!(ext, "mp4" | "mov" | "mkv" | "webm" | "gif" | "avi" | "webp"),
        "audio" => matches!(ext, "wav" | "flac" | "ogg" | "opus" | "mp3" | "m4a" | "aac"),
        _ => false,
    }
}
fn index(dir: &Path) -> anyhow::Result<PathBuf> {
    let index = dir.join("bettercolab_meta");
    ensure!(!index.is_symlink(), "gallery index may not be a symlink");
    Ok(index)
}
fn read_gallery(dir: &Path) -> anyhow::Result<Vec<Value>> {
    let mut items = vec![];
    let entries = match std::fs::read_dir(index(dir)?) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(items),
        Err(e) => return Err(e.into()),
    };
    for e in entries.flatten() {
        let path = e.path();
        if path.extension().is_none_or(|e| e != "json") || path.is_symlink() || !path.is_file() {
            continue;
        }
        let Ok(data) = std::fs::read(&path) else {
            continue;
        };
        let Ok(row) = serde_json::from_slice::<models::GalleryItem>(&data) else {
            continue;
        };
        let target = Path::new(&row.local_path);
        if path.file_stem().and_then(|s| s.to_str()) == Some(row.id.as_str())
            && target.parent() == Some(dir)
            && target.is_file()
            && !target.is_symlink()
        {
            items.push(json!(row));
        }
    }
    items.sort_by(|a, b| b["createdAt"].as_str().cmp(&a["createdAt"].as_str()));
    Ok(items)
}

impl Service {
    pub(super) async fn gallery(&self) -> Response {
        let dir = PathBuf::from(self.memory().config["localOutputDir"].as_str().unwrap());
        let items = tokio::task::spawn_blocking(move || read_gallery(&dir))
            .await
            .map_err(|_| bad(500))?
            .map_err(|_| bad(500))?;
        ok(json!({"items":items}))
    }

    pub(super) fn submit(&self, request: &Value) -> Response {
        let form = models::JobInput::deserialize(request).map_err(|_| bad(400))?;
        // Queue insertion and worker election occur under the same mutex. The
        // first job reserves the mutation lane before observing the active model.
        let lane = self.0.lane.clone().try_lock_owned().ok();
        let mut input = self.selection(&form.model_id, &form.variant_id)?;
        let task = input["manifest"]["tasks"]
            .as_array()
            .unwrap()
            .iter()
            .find(|t| t["id"] == form.task_id)
            .ok_or_else(|| bad(400))?;
        let mut m = self.memory();
        if m.active
            || self.0.shutdown.is_cancelled()
            || (lane.is_none() && m.cancellations.is_empty())
            || m.runtime["state"] != "connected"
            || m.runtime["activeModelId"] != form.model_id
            || m.runtime["activeVariantId"] != form.variant_id
        {
            return Err(bad(409));
        }
        if m.cancellations.len() >= 64 {
            return Err(bad(429));
        }
        let params = catalog::job_params(
            task,
            &request["params"],
            m.runtime["gpuTier"].as_str().unwrap_or_default(),
        )
        .map_err(|_| bad(400))?;
        let id = uuid();
        let job = json!({"id":id,"modelId":form.model_id,"variantId":form.variant_id,"taskId":form.task_id,
            "outputType":task["outputType"],"status":"queued","progress":0,"params":params,"createdAt":now()});
        let cancel = CancellationToken::new();
        m.touched = Instant::now();
        m.cancellations.insert(id.clone(), cancel.clone());
        m.jobs.push_front(job.clone());
        if m.jobs.len() > 500 {
            if let Some(idx) = m.jobs.iter().rposition(|job| {
                matches!(
                    job["status"].as_str(),
                    Some("completed" | "failed" | "cancelled")
                )
            }) {
                m.jobs.remove(idx);
            }
        }
        // A per-job boolean can veto backup, not override a global opt-out.
        let backup = m.config["backupToDrive"] == true && form.backup_to_drive != Some(false);
        input["job"] = job.clone();
        m.pending.push_back(Queued {
            input,
            cancel,
            backup,
        });
        self.emit(
            "job.progress",
            json!({"jobId":id,"progress":0,"stepLabel":"排队中"}),
        );
        if let Some(guard) = lane {
            let svc = self.clone();
            tokio::spawn(async move {
                svc.consume(guard).await;
            });
        }
        Ok((202, job))
    }

    pub(super) async fn cancel(&self, id: &str) -> Response {
        let mut m = self.memory();
        let Some(row) = m.jobs.iter().find(|j| j["id"] == id) else {
            return Err(bad(404));
        };
        match row["status"].as_str() {
            Some("queued") => {
                m.pending.retain(|q| q.input["job"]["id"] != id);
                m.cancellations.remove(id);
                if let Some(j) = m.jobs.iter_mut().find(|j| j["id"] == id) {
                    j["status"] = json!("cancelled");
                    j["stepLabel"] = json!("已取消");
                    self.emit(
                        "job.progress",
                        json!({"jobId":id,"progress":j["progress"],"stepLabel":"已取消"}),
                    );
                }
            }
            Some("running") => {
                if let Some(signal) = m.cancellations.get(id) {
                    signal.cancel();
                }
            }
            Some("cancelled") => (),
            _ => return Err(bad(409)),
        }
        ok(Value::Null)
    }
    fn job_progress(&self, id: &str, status: &str, n: u64, label: &str) {
        let mut m = self.memory();
        if let Some(row) = m.jobs.iter_mut().find(|j| j["id"] == id) {
            row["status"] = json!(status);
            row["progress"] = json!(n);
            row["stepLabel"] = json!(label);
            self.emit(
                "job.progress",
                json!({"jobId":id,"progress":n,"stepLabel":label}),
            );
        }
    }
    async fn consume(&self, guard: OwnedMutexGuard<()>) {
        loop {
            let (q, id) = {
                let mut m = self.memory();
                let Some(q) = m.pending.pop_front() else {
                    drop(guard);
                    return;
                };
                // Pop and mark running atomically relative to a cancellation.
                let id = q.input["job"]["id"].as_str().unwrap().to_owned();
                if let Some(row) = m.jobs.iter_mut().find(|j| j["id"] == id) {
                    row["status"] = json!("running");
                    row["progress"] = json!(1);
                    row["stepLabel"] = json!("正在生成");
                }
                self.emit(
                    "job.progress",
                    json!({"jobId":id,"progress":1,"stepLabel":"正在生成"}),
                );
                (q, id)
            };
            let result = self.execute(&q).await;
            let mut m = self.memory();
            m.cancellations.remove(&id);
            m.touched = Instant::now();
            if let Some(j) = m.jobs.iter_mut().find(|j| j["id"] == id) {
                j.as_object_mut().unwrap().remove("etaSeconds");
                match result {
                    Ok(Some(item)) => {
                        j["status"] = json!("completed");
                        j["progress"] = json!(100);
                        j["stepLabel"] = json!("已保存");
                        j["localOutputPath"] = item["localPath"].clone();
                        if let Some(path) = item.get("driveBackupPath") {
                            j["driveBackupPath"] = path.clone();
                        }
                        self.emit(
                            "job.progress",
                            json!({"jobId":id,"progress":100,"stepLabel":"已保存"}),
                        );
                        self.emit("job.completed", j.clone());
                    }
                    Ok(None) => {
                        j["status"] = json!("cancelled");
                        j["stepLabel"] = json!("已取消");
                        self.emit(
                            "job.progress",
                            json!({"jobId":id,"progress":j["progress"],"stepLabel":"已取消"}),
                        );
                    }
                    Err(_) => {
                        j["status"] = json!("failed");
                        j["stepLabel"] = json!("失败");
                        j["errorMessage"] =
                            json!("生成或回传失败，请检查引擎、输出目录和会话状态。");
                        self.emit("job.failed", j.clone());
                    }
                }
            }
            if m.pending.is_empty() {
                drop(guard);
                return;
            }
        }
    }
    async fn execute(&self, q: &Queued) -> Result<Option<Value>, Reply> {
        let input = &q.input;
        let id = input["job"]["id"].as_str().unwrap();
        if self.0.shutdown.is_cancelled() || q.cancel.is_cancelled() {
            return Ok(None);
        }
        let result = tokio::select! {
            biased;
            _=q.cancel.cancelled()=>None,
            _=self.0.shutdown.cancelled()=>None,
            output=self.run("generate",input)=>Some(output?),
        };
        let Some(result) = result else {
            self.run("cancel", input).await?;
            return Ok(None);
        };
        self.job_progress(id, "downloading_result", 95, "回传成品");
        let item = self.publish(input, &result, q.backup).await?;
        Ok(Some(item))
    }

    async fn publish(&self, input: &Value, artifact: &Value, backup: bool) -> Result<Value, Reply> {
        let job = &input["job"];
        let mid = job["modelId"].as_str().unwrap();
        let id = job["id"].as_str().unwrap();
        let ext = artifact["extension"]
            .as_str()
            .ok_or_else(|| bad(502))?
            .to_ascii_lowercase();
        if !extension_for(job["outputType"].as_str().unwrap(), &ext)
            || !artifact["remotePath"].is_string()
        {
            return Err(bad(502));
        }
        let dir = Path::new(input["config"]["localOutputDir"].as_str().unwrap());
        let meta = index(dir).map_err(|_| bad(500))?;
        tokio::fs::create_dir_all(&meta)
            .await
            .map_err(|_| bad(500))?;
        let record = meta.join(format!("{id}.json"));
        if record.exists() || record.is_symlink() {
            return Err(bad(409));
        }
        let stamp = Utc::now().format("%Y%m%dT%H%M%S_%fZ").to_string();
        let seed = &job["params"]["seed"];
        let name = format!("{stamp}_{mid}_seed{seed}_{id}.{ext}");
        let target = dir.join(&name);
        // A private, same-filesystem staging directory keeps incomplete media
        // out of both Android's gallery and the returned list.
        let staging = tempfile::Builder::new()
            .prefix(".bettercolab-")
            .tempdir_in(dir)
            .map_err(|_| bad(500))?;
        let partial = staging.path().join("artifact.part");
        let mut transfer = input.clone();
        transfer["remotePath"] = artifact["remotePath"].clone();
        transfer["localPath"] = json!(partial);
        self.run("pull", &transfer).await?;
        if !std::fs::symlink_metadata(&partial).is_ok_and(|m| m.is_file() && m.len() > 0) {
            return Err(bad(502));
        }
        std::fs::File::create_new(&target).map_err(|_| bad(500))?;
        if std::fs::rename(&partial, &target).is_err() {
            let _ = std::fs::remove_file(&target);
            return Err(bad(500));
        }
        let mut item = json!({"id":id,"modelId":mid,"modelName":input["manifest"]["name"],
            "variantId":job["variantId"],"taskId":job["taskId"],"recipeVersion":input["manifest"]["recipeVersion"],
            "outputType":job["outputType"],"localPath":target,"driveBackedUp":false,
            "params":job["params"],"createdAt":job["createdAt"]});
        save_json(&record, &item).map_err(|_| bad(500))?;
        if backup {
            let path = format!("/content/drive/MyDrive/BetterColab/outputs/{mid}/{name}");
            transfer["drivePath"] = json!(path);
            transfer["localPath"] = json!(target);
            if self.run("backup", &transfer).await.is_ok() {
                item["driveBackedUp"] = json!(true);
                item["driveBackupPath"] = json!(path);
                if save_json(&record, &item).is_err() {
                    self.log("WARN", "gallery", "云端已备份，但未能更新本地备份标记。");
                }
            }
        }
        Ok(item)
    }
}
