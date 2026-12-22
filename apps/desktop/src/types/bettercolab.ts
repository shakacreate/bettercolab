export type Modality = 'video' | 'image' | 'audio' | 'multimodal';
export type OutputType = 'video' | 'image' | 'audio';
export type GpuTier = 'T4' | 'L4' | 'A100_40G' | 'A100_80G' | 'H100' | 'G4' | 'AUTO';
export type ConcreteGpuTier = Exclude<GpuTier, 'AUTO'>;
export type NavPage = 'studio' | 'warehouse' | 'gallery' | 'deploy';
export type BackendMode = 'mock' | 'live';

export interface CustomNodePin {
  name: string;
  repoUrl: string;
  commit: string;
}

export interface PinnedEnv {
  engine: 'comfyui' | 'diffusers' | 'custom';
  repoUrl: string;
  engineCommit: string;
  customNodes?: CustomNodePin[];
  pythonPackages: string[];
}

export interface ModelFileSpec {
  id: string;
  filename: string;
  driveRelativePath: string;
  downloadUrl: string;
  sizeBytes: number;
  sha256?: string;
  role: 'checkpoint' | 'diffusion_model' | 'text_encoder' | 'vae' | 'audio_codec' | 'lora' | 'config';
}

export interface ModelVariant {
  id: string;
  label: string;
  quantization: 'BF16' | 'FP16' | 'FP8' | 'INT8' | 'NF4' | 'GGUF';
  minVramGb: number;
  recommendedGpus: ConcreteGpuTier[];
  totalSizeBytes: number;
  files: ModelFileSpec[];
}

export interface TaskInputOption {
  label: string;
  value: string | number;
}

export interface TaskInputSchema {
  key: string;
  label: string;
  type: 'textarea' | 'text' | 'image' | 'audio' | 'video' | 'select' | 'slider' | 'number' | 'switch';
  required?: boolean;
  placeholder?: string;
  helpText?: string;
  defaultValue?: string | number | boolean;
  min?: number;
  max?: number;
  step?: number;
  options?: TaskInputOption[];
}

export interface ModelTask {
  variantId?: string;
  id: string;
  label: string;
  description?: string;
  outputType: OutputType;
  inputs: TaskInputSchema[];
  gpuPresets: Partial<Record<ConcreteGpuTier, Record<string, string | number | boolean>>>;
}

export interface ModelManifest {
  id: string;
  recipeStatus?: 'verified_for_gpu' | 'template_needs_pin';
  name: string;
  vendor?: string;
  license?: string;
  modality: Modality;
  summary: string;
  recommendedFor: string[];
  recipeVersion: string;
  pinnedEnv: PinnedEnv;
  variants: ModelVariant[];
  tasks: ModelTask[];
}

export type FileVerifyStatus =
  | 'verified'
  | 'missing'
  | 'size_mismatch'
  | 'partial_residual'
  | 'hash_mismatch';

export interface FileVerifyItem {
  fileId: string;
  filename: string;
  drivePath: string;
  expectedBytes: number;
  actualBytes: number;
  hasPartFile: boolean;
  status: FileVerifyStatus;
}

export interface VerifyReport {
  modelId: string;
  variantId: string;
  passed: boolean;
  verifiedCount: number;
  totalCount: number;
  missingBytes: number;
  checkedAt: string;
  blockReason?: string;
  files: FileVerifyItem[];
}

export type UninstallScope = 'drive' | 'local' | 'both';
export interface UninstallRequest {
  variantId: string;
  scope: UninstallScope;
  cleanResidualsOnly?: boolean;
}
export interface UninstallResult {
  deletedFiles: number;
  freedBytes: number;
  verifyReport: VerifyReport;
  colabStatus: ColabStatus;
}
export type MaintenanceAction = 'clear_cache' | 'reset_config';
export interface MaintenanceResult {
  deletedFiles: number;
  freedBytes: number;
  config: AppConfig;
}

export type AuthMethod = 'auto' | 'adc' | 'custom';
export interface AuthStatus {
  authMethod?: Exclude<AuthMethod,'auto'>;
  adcAvailable?: boolean;
  customClientConfigured?: boolean;
  authenticated: boolean;
  email?: string;
  driveMounted?: boolean;
}

export interface AppConfig {
  networkProxyUrl?: string;
  driveModelsRoot: string;
  cacheWeightsOnSsd?: boolean;
  experimentalT4H3?: boolean;
  localOutputDir: string;
  backupToDrive: boolean;
  defaultModelId: string;
  defaultVariantId: string;
  preferredGpuTier: GpuTier;
  idleTimeoutMinutes: number;
  onboardingCompleted: boolean;
}

export interface ColabStatus {
  drivePromptId?: string;
  state: 'disconnected' | 'connecting' | 'connected' | 'error';
  gpuTier: GpuTier;
  gpuName?: string;
  vramTotalGb: number;
  vramUsedGb: number;
  gpuUtilization?: number;
  ramTotalGb: number;
  ramUsedGb: number;
  driveTotalGb: number;
  driveUsedGb: number;
  cuRemaining: number;
  cuBurnRatePerHour: number;
  idleRemainingSeconds: number;
  activeModelId?: string;
  activeVariantId?: string;
  activeSource?: 'drive'|'hf';
  tunnelPort?: number;
}

export type PipelineStageId = 'auth' | 'instance' | 'drive' | 'verify' | 'deploy' | 'tunnel';
export type PipelineStageStatus = 'pending' | 'running' | 'done' | 'blocked' | 'error';

export interface PipelineStage {
  id: PipelineStageId;
  label: string;
  status: PipelineStageStatus;
  message?: string;
  durationMs?: number;
}

export interface PipelineState {
  overallStatus: 'idle' | 'running' | 'ready' | 'blocked' | 'error';
  targetModelId?: string;
  targetVariantId?: string;
  stages: PipelineStage[];
}

export interface DownloadProgressState {
  active: boolean;
  modelId: string;
  variantId: string;
  currentFile: string;
  filePercent: number;
  overallPercent: number;
  speedMbps: number;
  etaSeconds: number;
}

export interface Shot { prompt: string; sound: string; camera: string; durationSec: number }

export interface QueueSettings {
  pending: string[];
  paused: boolean;
  pauseOnError: boolean;
  autoDisconnect: boolean;
  releasing: boolean;
  recovery?: string;
}

export interface GenerationJob {
  startedAt?: string;
  elapsedSeconds?: number;
  gpuTier?: string;
  batchId?: string;
  segment?: number;
  segmentCount?: number;
  id: string;
  modelId: string;
  variantId: string;
  taskId: string;
  outputType: OutputType;
  status: 'queued' | 'running' | 'downloading_result' | 'completed' | 'failed' | 'cancelled' | 'unconfirmed';
  remoteId?: string;
  cloudState?: 'off'|'waiting'|'saved'|'failed'|'unknown';
  outputSha256?: string;
  outputBytes?: number;
  progress: number;
  stepLabel?: string;
  etaSeconds?: number;
  params: Record<string, string | number | boolean>;
  localOutputPath?: string;
  driveBackupPath?: string;
  errorMessage?: string;
  createdAt: string;
}

export interface GalleryItem {
  batchId?: string;
  segment?: number;
  segmentCount?: number;
  favorite?: boolean;
  id: string;
  modelId: string;
  modelName: string;
  variantId: string;
  taskId: string;
  recipeVersion: string;
  outputType: OutputType;
  localPath: string;
  driveBackedUp: boolean;
  driveBackupPath?: string;
  previewUrl?: string;
  accentGradient?: string;
  params: Record<string, string | number | boolean>;
  createdAt: string;
}

export interface LogEntry {
  id: string;
  timestamp: string;
  level: 'INFO' | 'WARN' | 'ERROR';
  source: string;
  message: string;
}

export interface WsEventEnvelope {
  type:
    | 'telemetry.tick'
    | 'pipeline.update'
    | 'download.progress'
    | 'verify.result'
    | 'model.uninstalled'
    | 'model.switched'
    | 'queue.updated'
    | 'job.progress'
    | 'job.completed'
    | 'job.failed'
    | 'log.entry';
  timestamp: string;
  payload: Record<string, unknown>;
}
