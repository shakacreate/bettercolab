//! Wire DTOs for the bundled OpenAPI 3.1 contract and WebSocket schema.
//!
//! Optional is not nullable: omission is valid; explicit null is rejected.
//! Open dictionaries are reserved for payloads the contracts define as objects
//! without a fixed shape (notably manifest and generation parameters).
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Map, Value};
use std::collections::BTreeMap;

pub type Object = Map<String, Value>;

fn present<'de, T: Deserialize<'de>, D: Deserializer<'de>>(d: D) -> Result<Option<T>, D::Error> {
    T::deserialize(d).map(Some)
}

macro_rules! wire {
    ($name:ident { $($key:ident: $ty:ty),* $(,)? } $(optional { $($opt:ident: $otyp:ty),* $(,)? })?) => {
        #[derive(Debug, Clone, Serialize, Deserialize)]
        #[serde(rename_all = "camelCase", deny_unknown_fields)]
        pub struct $name {
            $(pub $key: $ty,)*
            $($(
                #[serde(default, deserialize_with = "present", skip_serializing_if = "Option::is_none")]
                pub $opt: Option<$otyp>,
            )*)?
        }
    };
}

macro_rules! choices {
    ($name:ident { $($variant:ident => $lit:literal),+ $(,)? }) => {
        #[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
        // Serde's default externally tagged enum decoder also accepts
        // {"variant": null}; the contract requires a string literal.
        #[serde(try_from = "String")]
        pub enum $name { $(#[serde(rename = $lit)] $variant,)+ }
        impl TryFrom<String> for $name {
            type Error = &'static str;
            fn try_from(s: String) -> Result<Self, &'static str> {
                match s.as_str() {
                    $($lit => Ok(Self::$variant),)+
                    _ => Err(concat!("invalid ", stringify!($name), " literal")),
                }
            }
        }
    };
}

choices!(HealthState { Ok => "ok" });
choices!(GpuTier {
    T4 => "T4", L4 => "L4", A100Small => "A100_40G", A100Large => "A100_80G",
    H100 => "H100", G4 => "G4", Auto => "AUTO",
});
choices!(ConnectionState {
    Disconnected => "disconnected", Connecting => "connecting",
    Connected => "connected", Error => "error",
});
choices!(FileStatus {
    Verified => "verified", Missing => "missing", SizeMismatch => "size_mismatch",
    PartialResidual => "partial_residual", HashMismatch => "hash_mismatch",
});
choices!(StageId {
    Auth => "auth", Instance => "instance", Drive => "drive",
    Verify => "verify", Deploy => "deploy", Tunnel => "tunnel",
});
choices!(StageStatus {
    Pending => "pending", Running => "running", Done => "done", Blocked => "blocked", Error => "error",
});
choices!(PipelineStatus {
    Idle => "idle", Running => "running", Ready => "ready", Blocked => "blocked", Error => "error",
});
choices!(OutputType { Video => "video", Image => "image", Audio => "audio" });
choices!(JobStatus {
    Queued => "queued", Running => "running", DownloadingResult => "downloading_result",
    Completed => "completed", Failed => "failed", Cancelled => "cancelled",
});
choices!(LogLevel { Info => "INFO", Warn => "WARN", Error => "ERROR" });

fn default_high_mem() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ColabConnect {
    pub gpu_tier: GpuTier,
    #[serde(default = "default_high_mem")]
    pub high_mem: bool,
}

wire!(VariantSelection { variant_id: String });
wire!(DownloadSelection { variant_id: String } optional { backup_local: bool });
choices!(RemovalScope { Drive => "drive", Local => "local", Both => "both" });
wire!(UninstallSelection { variant_id: String, scope: RemovalScope } optional { clean_residuals_only: bool });
choices!(MaintenanceAction { ClearCache => "clear_cache", ResetConfig => "reset_config" });
wire!(MaintenanceRequest { action: MaintenanceAction });
wire!(MaintenanceResult { deleted_files: u64, freed_bytes: u64, config: AppConfig });
wire!(UninstallResult { deleted_files: u64, freed_bytes: u64, verify_report: VerifyReport, colab_status: ColabStatus });
wire!(UninstallEvent { model_id: String, variant_id: String, scope: RemovalScope, clean_residuals_only: bool,
    deleted_files: u64, freed_bytes: u64, verify_report: VerifyReport, colab_status: ColabStatus });
wire!(DeploySelection {
    model_id: String,
    variant_id: String
});
wire!(JobInput {
    model_id: String, variant_id: String, task_id: String, params: Object,
} optional { backup_to_drive: bool });
wire!(AppConfigPatch {} optional {
    network_proxy_url: String, drive_models_root: String, local_output_dir: String, backup_to_drive: bool,
    default_model_id: String, default_variant_id: String, preferred_gpu_tier: String,
    idle_timeout_minutes: i64, onboarding_completed: bool,
});

wire!(Health {
    status: HealthState,
    version: String,
    cli_ready: bool
});
choices!(AuthMethod { Auto => "auto", Adc => "adc", Custom => "custom", Native => "native" });
choices!(AuthLoginMethod { Auto => "auto", Adc => "adc", Custom => "custom" });
wire!(AuthLogin {} optional { method: AuthLoginMethod });
wire!(AuthStatus { authenticated: bool } optional {
    email: String, drive_mounted: bool, auth_method: AuthMethod, adc_available: bool,
    custom_client_configured: bool, login_pending: bool
});
wire!(AppConfig {
    drive_models_root: String,
    local_output_dir: String,
    backup_to_drive: bool,
    default_model_id: String,
    default_variant_id: String,
    preferred_gpu_tier: String,
    idle_timeout_minutes: i64,
    onboarding_completed: bool,
} optional { network_proxy_url: String });
wire!(ColabStatus {
    state: ConnectionState, gpu_tier: String, vram_total_gb: f64, vram_used_gb: f64,
    ram_total_gb: f64, ram_used_gb: f64, drive_total_gb: f64, drive_used_gb: f64,
    cu_remaining: f64, cu_burn_rate_per_hour: f64, idle_remaining_seconds: i64,
} optional { gpu_name: String, active_model_id: String, active_variant_id: String, tunnel_port: u16 });
wire!(FileVerifyItem {
    file_id: String, filename: String, drive_path: String,
    expected_bytes: u64, actual_bytes: u64, status: FileStatus,
} optional { has_part_file: bool });
wire!(VerifyReport {
    model_id: String, variant_id: String, passed: bool, verified_count: u64, total_count: u64,
    missing_bytes: u64, checked_at: String, files: Vec<FileVerifyItem>,
} optional { block_reason: String });
wire!(ModelWithVerifyState { manifest: Object, verify_by_variant: BTreeMap<String, VerifyReport> });
wire!(ModelList { models: Vec<ModelWithVerifyState> });
wire!(PipelineStage { id: StageId, label: String, status: StageStatus }
    optional { message: String, duration_ms: u64 });
wire!(PipelineState { overall_status: PipelineStatus, stages: Vec<PipelineStage> }
    optional { target_model_id: String, target_variant_id: String });
wire!(GenerationJob {
    id: String, model_id: String, variant_id: String, task_id: String, output_type: OutputType,
    status: JobStatus, progress: f64, params: Object, created_at: String,
} optional {
    step_label: String, eta_seconds: i64, local_output_path: String,
    drive_backup_path: String, error_message: String,
});
wire!(JobList { jobs: Vec<GenerationJob> });
wire!(GalleryItem {
    id: String, model_id: String, model_name: String, variant_id: String, task_id: String,
    recipe_version: String, output_type: OutputType, local_path: String, drive_backed_up: bool,
    params: Object, created_at: String,
} optional { drive_backup_path: String, preview_url: String });
wire!(Gallery { items: Vec<GalleryItem> });
wire!(LogEntry {
    id: String,
    timestamp: String,
    level: LogLevel,
    source: String,
    message: String
});
wire!(LogEntries { entries: Vec<LogEntry> });

wire!(TelemetryTick {
    vram_used_gb: f64, vram_total_gb: f64, ram_used_gb: f64, ram_total_gb: f64,
    drive_used_gb: f64, drive_total_gb: f64, cu_remaining: f64, idle_remaining_seconds: i64,
} optional { cu_burn_rate_per_hour: f64 });
wire!(DownloadProgress {
    model_id: String, variant_id: String, current_file: String, overall_percent: f64, speed_mbps: f64,
} optional { file_percent: f64, eta_seconds: i64 });
wire!(VerifyResult {
    model_id: String, variant_id: String, passed: bool, verified_count: u64, total_count: u64,
} optional { block_reason: String });
wire!(JobProgress { job_id: String, progress: f64, step_label: String } optional { eta_seconds: i64 });

// The event schema puts the timestamp next to an adjacently tagged payload.
// Keep the envelope separate so unknown fields remain errors.
choices!(EventType {
    Telemetry => "telemetry.tick", Pipeline => "pipeline.update", Download => "download.progress",
    Verify => "verify.result", Switched => "model.switched", Uninstalled => "model.uninstalled", Progress => "job.progress",
    Completed => "job.completed", Failed => "job.failed", Log => "log.entry",
});

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Envelope {
    #[serde(rename = "type")]
    pub event_type: EventType,
    pub timestamp: String,
    pub payload: Object,
}

pub fn valid_event(value: &Value) -> bool {
    if !value.is_object() {
        return false;
    }
    let Ok(event) = Envelope::deserialize(value) else {
        return false;
    };
    if chrono::DateTime::parse_from_rfc3339(&event.timestamp).is_err() {
        return false;
    }
    let v = Value::Object(event.payload);
    match event.event_type {
        EventType::Telemetry => TelemetryTick::deserialize(&v).is_ok(),
        EventType::Download => DownloadProgress::deserialize(&v).is_ok(),
        EventType::Verify => VerifyResult::deserialize(&v).is_ok(),
        EventType::Uninstalled => UninstallEvent::deserialize(&v).is_ok(),
        EventType::Progress => JobProgress::deserialize(&v).is_ok(),
        // These five payloads are defined only as objects by the WS schema.
        EventType::Pipeline
        | EventType::Switched
        | EventType::Completed
        | EventType::Failed
        | EventType::Log => true,
    }
}
