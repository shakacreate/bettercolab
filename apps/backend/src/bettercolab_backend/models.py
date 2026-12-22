"""Wire models for the supplied OpenAPI 3.1 contract."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

GpuTier = Literal["T4", "L4", "A100_40G", "A100_80G", "H100", "G4", "AUTO"]
OutputType = Literal["video", "image", "audio"]
FileStatus = Literal["verified", "missing", "size_mismatch", "partial_residual", "hash_mismatch"]
StageId = Literal["auth", "instance", "drive", "verify", "deploy", "tunnel"]
StageStatus = Literal["pending", "running", "done", "blocked", "error"]
LogLevel = Literal["INFO", "WARN", "ERROR"]


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def optional_is_not_nullable(cls, value: object) -> object:
        if isinstance(value, Mapping):
            for field in cls.model_fields.keys() & value.keys():
                if value[field] is None:
                    raise ValueError(f"{field} may be omitted but not null")
        return value


class Health(WireModel):
    status: Literal["ok"]
    version: str
    cliReady: bool


class AuthLogin(WireModel):
    method: Literal["auto", "adc", "custom"] = "auto"


class AuthStatus(WireModel):
    authMethod: Literal["adc", "custom"] | None = None
    adcAvailable: bool | None = None
    customClientConfigured: bool | None = None
    authenticated: bool
    email: str | None = None
    driveMounted: bool | None = None


class AppConfig(WireModel):
    networkProxyUrl: str = ""
    driveModelsRoot: str
    cacheWeightsOnSsd: bool = False
    experimentalT4H3: bool = False
    localOutputDir: str
    backupToDrive: bool
    defaultModelId: str
    defaultVariantId: str
    preferredGpuTier: str
    idleTimeoutMinutes: int
    onboardingCompleted: bool


class AppConfigPatch(WireModel):
    networkProxyUrl: str | None = None
    driveModelsRoot: str | None = None
    cacheWeightsOnSsd: bool | None = None
    experimentalT4H3: bool | None = None
    localOutputDir: str | None = None
    backupToDrive: bool | None = None
    defaultModelId: str | None = None
    defaultVariantId: str | None = None
    preferredGpuTier: str | None = None
    idleTimeoutMinutes: int | None = None
    onboardingCompleted: bool | None = None


class DriveConfirm(WireModel):
    promptId: str = Field(pattern=r"^[a-f0-9]{32}$")


class DriveBrowser(DriveConfirm):
    reopen: bool = False


class ColabStatus(WireModel):
    drivePromptId: str | None = None
    state: Literal["disconnected", "connecting", "connected", "error"]
    gpuTier: str
    gpuName: str | None = None
    vramTotalGb: float
    vramUsedGb: float
    gpuUtilization: int | None = None
    ramTotalGb: float
    ramUsedGb: float
    driveTotalGb: float
    driveUsedGb: float
    cuRemaining: float
    cuBurnRatePerHour: float
    idleRemainingSeconds: int
    activeModelId: str | None = None
    activeSource: Literal["drive", "hf"] | None = None
    activeVariantId: str | None = None
    tunnelPort: int | None = None


class ColabConnect(WireModel):
    manualDrive: bool = False
    gpuTier: GpuTier
    highMem: bool = False


class VariantSelection(WireModel):
    variantId: str


class DownloadSelection(VariantSelection):
    backupLocal: bool = False


class DeploySelection(VariantSelection):
    modelId: str


class EasySwitch(VariantSelection):
    source: Literal["drive", "hf"] = "drive"


class EasyDeploy(DeploySelection):
    source: Literal["drive", "hf"] = "drive"


class WorkflowInput(DeploySelection):
    graph: dict[str, JsonValue]


class WorkflowReceipt(WireModel):
    taskId: str


class FileVerifyItem(WireModel):
    fileId: str
    filename: str
    drivePath: str
    expectedBytes: int
    actualBytes: int
    hasPartFile: bool | None = None
    status: FileStatus


class VerifyReport(WireModel):
    modelId: str
    variantId: str
    passed: bool
    verifiedCount: int
    totalCount: int
    missingBytes: int
    checkedAt: str
    blockReason: str | None = None
    files: list[FileVerifyItem]


class ModelWithVerifyState(WireModel):
    manifest: dict[str, JsonValue]
    verifyByVariant: dict[str, VerifyReport]


class ModelList(WireModel):
    models: list[ModelWithVerifyState]


class PipelineStage(WireModel):
    id: StageId
    label: str
    status: StageStatus
    message: str | None = None
    durationMs: int | None = None


class PipelineState(WireModel):
    overallStatus: Literal["idle", "running", "ready", "blocked", "error"]
    targetModelId: str | None = None
    targetVariantId: str | None = None
    stages: list[PipelineStage]


class QueueSettings(WireModel):
    paused: bool = False
    pauseOnError: bool = False
    autoDisconnect: bool = False
    pending: list[str] = Field(default_factory=list)
    releasing: bool = False
    recovery: str = ""


class QueueChange(WireModel):
    paused: bool | None = None
    pauseOnError: bool | None = None
    autoDisconnect: bool | None = None
    pending: list[str] | None = None


class GalleryChange(WireModel):
    ids: list[str] = Field(min_length=1, max_length=128)
    action: Literal["favorite", "unfavorite", "archive"]


class Shot(WireModel):
    prompt: str = Field(min_length=1, max_length=8000)
    camera: str = ""
    sound: str = ""
    durationSec: int = Field(ge=3, le=8)


class JobInput(DeploySelection):
    shots: list[Shot] | None = Field(default=None, min_length=2, max_length=24)
    redrawId: str | None = None
    count: int = Field(default=1, ge=1, le=64)
    autoDisconnect: bool | None = None
    pauseOnError: bool | None = None
    taskId: str
    params: dict[str, JsonValue]
    backupToDrive: bool | None = None


class GenerationJob(WireModel):
    batchId: str | None = None
    segment: int | None = None
    segmentCount: int | None = None
    id: str
    modelId: str
    variantId: str
    taskId: str
    outputType: OutputType
    status: Literal["queued", "running", "downloading_result", "completed", "failed", "cancelled", "unconfirmed"]
    remoteId: str | None = None
    cloudState: Literal["off","waiting","saved","failed","unknown"] | None = None
    outputSha256: str | None = None
    outputBytes: int | None = None
    progress: float
    stepLabel: str | None = None
    etaSeconds: int | None = None
    startedAt: str | None = None
    elapsedSeconds: int | None = None
    gpuTier: str | None = None
    params: dict[str, JsonValue]
    localOutputPath: str | None = None
    driveBackupPath: str | None = None
    errorMessage: str | None = None
    createdAt: str


class JobList(WireModel):
    queue: QueueSettings = Field(default_factory=QueueSettings)
    jobs: list[GenerationJob]


class GalleryItem(WireModel):
    batchId: str | None = None
    segment: int | None = None
    segmentCount: int | None = None
    favorite: bool = False
    id: str
    modelId: str
    modelName: str
    variantId: str
    taskId: str
    recipeVersion: str
    outputType: OutputType
    localPath: str
    driveBackedUp: bool
    driveBackupPath: str | None = None
    previewUrl: str | None = None
    params: dict[str, JsonValue]
    createdAt: str


class Gallery(WireModel):
    items: list[GalleryItem]


class LogEntry(WireModel):
    id: str
    timestamp: str
    level: LogLevel
    source: str
    message: str


class LogEntries(WireModel):
    entries: list[LogEntry]


class UninstallSelection(VariantSelection):
    scope: Literal["drive", "local", "both"]
    cleanResidualsOnly: bool = False


class UninstallResult(WireModel):
    deletedFiles: int
    freedBytes: int
    verifyReport: VerifyReport
    colabStatus: ColabStatus


class MaintenanceSelection(WireModel):
    action: Literal["clear_cache", "reset_config"]


class MaintenanceResult(WireModel):
    deletedFiles: int
    freedBytes: int
    config: AppConfig
