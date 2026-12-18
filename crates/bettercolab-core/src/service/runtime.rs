//! Leases, bounded non-overlapping telemetry sampling and idempotent release.
use super::*;

const METRICS: [&str; 8] = [
    "vramTotalGb",
    "vramUsedGb",
    "ramTotalGb",
    "ramUsedGb",
    "driveTotalGb",
    "driveUsedGb",
    "cuRemaining",
    "cuBurnRatePerHour",
];

pub(super) fn fresh() -> Value {
    let mut r = json!({"state":"disconnected","gpuTier":"AUTO","idleRemainingSeconds":0});
    for f in METRICS {
        r[f] = json!(0);
    }
    r
}
pub(super) fn observe(runtime: &mut Value, obs: &Value) {
    for f in METRICS {
        if obs[f].as_f64().is_some_and(|v| v.is_finite() && v >= 0.) {
            runtime[f] = obs[f].clone();
        }
    }
    if let Some(name) = obs["gpuName"].as_str() {
        runtime["gpuName"] = json!(name.chars().take(200).collect::<String>());
    }
    if let Some(gpu) = obs.get("gpuTier") {
        if models::GpuTier::deserialize(gpu).is_ok() {
            runtime["gpuTier"] = gpu.clone();
        }
    }
    if obs["tunnelPort"]
        .as_u64()
        .is_some_and(|p| (1..=65535).contains(&p))
    {
        runtime["tunnelPort"] = obs["tunnelPort"].clone();
    }
}
fn remaining(m: &Memory) -> u64 {
    if m.runtime["state"] == "disconnected" {
        return 0;
    }
    let limit = m.config["idleTimeoutMinutes"].as_u64().unwrap_or(30) * 60;
    if m.active || !m.cancellations.is_empty() {
        limit
    } else {
        limit.saturating_sub(m.touched.elapsed().as_secs())
    }
}

impl Service {
    pub(super) fn status(&self) -> Value {
        let m = self.memory();
        let mut status = m.runtime.clone();
        status["idleRemainingSeconds"] = json!(remaining(&m));
        status
    }
    pub(super) fn connected(&self) -> bool {
        self.memory().runtime["state"] == "connected"
    }
    pub(super) async fn lifecycle(&self, op: &str, body: &Value) -> Response {
        let _lease = self.lease()?;
        match op {
            "login" => {
                if !matches!(
                    self.memory().runtime["state"].as_str(),
                    Some("disconnected" | "error")
                ) {
                    return Err(bad(409));
                }
                ok(self.run("login", body).await?)
            }
            "logout" => {
                self.release(false).await?;
                self.run("logout", &Value::Null).await?;
                ok(Value::Null)
            }
            "disconnect" => {
                if self.memory().runtime["state"] == "disconnected" {
                    // A previous process may have left a recorded assignment.
                    self.run("disconnect", &Value::Null).await?;
                    ok(self.status())
                } else {
                    self.release(false).await
                }
            }
            "connect" => self.allocate(body).await,
            _ => Err(bad(404)),
        }
    }
    pub(super) async fn allocate(&self, body: &Value) -> Response {
        models::ColabConnect::deserialize(body).map_err(|_| bad(400))?;
        if self.connected() {
            let r = self.status();
            return if body["gpuTier"] == "AUTO" || body["gpuTier"] == r["gpuTier"] {
                ok(r)
            } else {
                Err(bad(409))
            };
        }
        if self.memory().runtime["state"] != "disconnected" {
            return Err(bad(409));
        }
        {
            let mut m = self.memory();
            m.epoch += 1;
            m.runtime["state"] = json!("connecting");
            m.runtime["gpuTier"] = body["gpuTier"].clone();
        }
        match self.run("connect", body).await {
            Ok(obs)
                if obs.is_object()
                    && obs.get("state").is_none_or(|v| v == "connected")
                    && obs["driveMounted"] != false =>
            {
                let mut m = self.memory();
                observe(&mut m.runtime, &obs);
                m.runtime["state"] = json!("connected");
            }
            _ => {
                self.memory().runtime["state"] = json!("error");
                // Partial allocation must not wait for the idle deadline.
                let _ = self.release(false).await;
                return Err(bad(502));
            }
        }
        self.log("INFO", "runtime", "已接入 Colab 实例。");
        ok(self.status())
    }
    async fn release(&self, idle: bool) -> Response {
        if self.memory().runtime["state"] == "disconnected" {
            return ok(self.status());
        }
        if let Err(e) = self.run("disconnect", &Value::Null).await {
            self.memory().runtime["state"] = json!("error");
            return Err(e);
        }
        {
            let mut m = self.memory();
            m.epoch += 1;
            m.runtime = fresh();
            m.checks = json!({});
            m.pipeline = workflow::initial();
            m.warned_sample = false;
            m.sampling = false;
        }
        self.log(
            "INFO",
            "runtime",
            if idle {
                "闲置超时，实例已释放。"
            } else {
                "实例已释放。"
            },
        );
        ok(self.status())
    }
    pub(super) fn start_ticker(&self) {
        // Establish the first deadline before spawn, even under virtual time.
        let weak = Arc::downgrade(&self.0);
        let stop = self.0.shutdown.clone();
        let period = Duration::from_secs(2);
        let mut ticks = tokio::time::interval_at(Instant::now() + period, period);
        ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        tokio::spawn(async move {
            loop {
                tokio::select! { _=stop.cancelled()=>break, _=ticks.tick()=>{} }
                let Some(inner) = weak.upgrade() else { break };
                let svc = Service(inner);
                if !svc.connected() && svc.memory().runtime["state"] != "error" {
                    continue;
                }
                let tick = {
                    let m = svc.memory();
                    let mut data = json!({"idleRemainingSeconds":remaining(&m)});
                    for k in METRICS {
                        data[k] = m.runtime[k].clone();
                    }
                    data
                };
                if svc.connected() {
                    svc.emit("telemetry.tick", tick.clone());
                }
                if tick["idleRemainingSeconds"] == 0 {
                    if let Ok(_guard) = svc.0.lane.clone().try_lock_owned() {
                        // Re-check after taking the operation lane. A heartbeat
                        // arriving just before expiry must not lose the session.
                        let should_release = {
                            let mut m = svc.memory();
                            let expire = remaining(&m) == 0 && m.runtime["state"] != "disconnected";
                            if expire {
                                m.active = true;
                            }
                            expire
                        };
                        if should_release {
                            let _ = svc.release(true).await;
                            let mut m = svc.memory();
                            m.active = false;
                        }
                    }
                } else {
                    svc.refresh_metrics();
                }
            }
        });
    }
    fn refresh_metrics(&self) {
        let epoch = {
            let mut m = self.memory();
            if m.sampling || m.runtime["state"] != "connected" {
                return;
            }
            m.sampling = true;
            m.epoch
        };
        let svc = self.clone();
        tokio::spawn(async move {
            let result = tokio::time::timeout(
                Duration::from_secs(15),
                svc.0.backend.run("sample", &Value::Null, svc.emitter()),
            )
            .await;
            let mut m = svc.memory();
            if epoch != m.epoch {
                return;
            }
            m.sampling = false;
            match result {
                Ok(Ok(v)) if v.is_object() => {
                    observe(&mut m.runtime, &v);
                    m.warned_sample = false;
                }
                _ if !m.warned_sample => {
                    m.warned_sample = true;
                    drop(m);
                    svc.log("WARN", "telemetry", "遥测暂不可用，保留上次采样值。");
                }
                _ => (),
            }
        });
    }

    /// Close the command lane before releasing. Failing to confirm release
    /// propagates to the embedding app instead of claiming success.
    pub async fn shutdown(&self) -> anyhow::Result<()> {
        self.0.shutdown.cancel();
        let _guard = self.0.lane.lock().await;
        self.release(false)
            .await
            .map_err(|_| anyhow::anyhow!("Colab release was not confirmed"))?;
        Ok(())
    }
}
