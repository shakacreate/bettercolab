import type {
  AppConfig,
  AuthStatus, AuthMethod,
  ColabStatus,
  GalleryItem,
  GenerationJob, QueueSettings,
  GpuTier,
  LogEntry,
  MaintenanceAction, MaintenanceResult, UninstallRequest, UninstallResult,
  ModelManifest,
  PipelineState,
  VerifyReport,
  WsEventEnvelope
} from '../types/bettercolab';

export class ApiError extends Error {
  status: number;
  verifyReport?: VerifyReport;

  constructor(message: string, status: number, verifyReport?: VerifyReport) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.verifyReport = verifyReport;
  }
}

function stripNullish<T extends Record<string, unknown>>(obj: T): Partial<T> {
  const out: Partial<T> = {};
  for (const [k, v] of Object.entries(obj)) {
    if (v !== undefined && v !== null) {
      out[k as keyof T] = v as T[keyof T];
    }
  }
  return out;
}

export type Profile = {id:string; provider:string; label:string};
export type CloudMachine = {id:string; gpu:string; status:string; ssh:string; target:string};
export type CloudModel = {id:string; filename:string; sizeBytes:number; source:string; revision:string; sha256:string};

const defaultBackend = /^http:\/\/(127\.0\.0\.1|localhost):8765$/;
let desktopOrigin: string | undefined;

// The port comes from the desktop's private child pipe, never localStorage.
// Keep the saved default stable across restarts, including settings probes.
export function setDesktopPort(port: number) {
  if (!Number.isInteger(port) || port < 1024 || port > 65535 || desktopOrigin) {
    throw new Error('无效的本地服务端口');
  }
  desktopOrigin = `http://127.0.0.1:${port}`;
  apiClient.setBaseUrl(desktopOrigin);
}

export function effectiveBackend(url: string) {
  const origin = url.replace(/\/+$/, '');
  return desktopOrigin && defaultBackend.test(origin) ? desktopOrigin : origin;
}

export class BetterColabApiClient {
  private baseUrl: string;

  constructor(baseUrl = 'http://127.0.0.1:8765') {
    this.baseUrl = effectiveBackend(baseUrl);
  }

  setBaseUrl(url: string) {
    this.baseUrl = effectiveBackend(url);
  }

  private isAccountBackend() {
    return desktopOrigin ? this.baseUrl === desktopOrigin : defaultBackend.test(this.baseUrl);
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    if (!this.baseUrl) throw new Error('本地后端地址无效。');
    const resp = await fetch(`${this.baseUrl}${path}`, {
      headers: {
        'Content-Type': 'application/json',
        ...(init?.headers ?? {})
      },
      ...init
    });

    const rawText = await resp.text();
    let parsed: unknown = undefined;
    if (rawText.trim()) {
      try {
        parsed = JSON.parse(rawText);
      } catch {
        parsed = undefined;
      }
    }

    if (!resp.ok) {
      const obj = (parsed && typeof parsed === 'object' ? parsed : {}) as Record<string, unknown>;
      const verifyReport =
        resp.status === 409 && Array.isArray(obj.files) ? (obj as unknown as VerifyReport) : undefined;
      const detail =
        (typeof obj.blockReason === 'string' && obj.blockReason) ||
        (typeof obj.detail === 'string' && obj.detail) ||
        `HTTP ${resp.status}`;
      throw new ApiError(detail, resp.status, verifyReport);
    }

    if (resp.status === 204 || !rawText.trim()) {
      return undefined as T;
    }
    return parsed as T;
  }

  accounts(action:string, provider='google', accountId='', label='', apiKey?:string) {
    if (!this.isAccountBackend())
      throw new Error('仅支持默认本机后端管理账号。');
    return this.request<{accounts:Profile[];instances?:CloudMachine[]}>('/api/v1/accounts', {
      method:'POST', body:JSON.stringify({action,provider,accountId,label,apiKey}), redirect:'error', cache:'no-store'
    });
  }

  cloudUnload() {
    return this.request<{unloaded:boolean}>('/api/v1/cloud/unload', {method:'POST'});
  }

  cloudModels() {
    return this.request<{models:CloudModel[]}>('/api/v1/cloud/models');
  }

  cloudInstances(provider:string, apiKey:string) {
    if (!this.isAccountBackend())
      throw new Error('平台密钥只能通过默认本机后端查询。');
    return this.request<{instances:CloudMachine[]}>('/api/v1/cloud/instances', {
      method:'POST', body:JSON.stringify({provider,apiKey}), redirect:'error', cache:'no-store'
    });
  }

  exportInfo() {
    return this.request<{path:string;fallback:boolean;errors:string[];pending:{id:string;modelId:string;drive:boolean;createdAt:string;path?:string;cloud?:string}[]}>('/api/v1/exports');
  }
  retryExport(id:string) {
    return this.request<{localPath:string}>('/api/v1/exports/'+encodeURIComponent(id)+'/retry',{method:'POST'});
  }
  panel(data?:Record<string,unknown>, signal?:AbortSignal) {
    return this.request<{port?:number;modelId?:string;kind?:string;workflows?:number;opened?:boolean}>('/api/v1/panel',
      data ? {method:'POST',body:JSON.stringify(data),redirect:'error',signal} : {signal});
  }
  cloudRun(target:string, modelId:string, remote:string, seed:boolean, prompt:string,fast=false) {
    return this.request<{text:string; cacheHit:boolean}>('/api/v1/cloud/run', {
      method:'POST', body:JSON.stringify({target,modelId,remote,seed,prompt,fast}), redirect:'error', cache:'no-store'
    });
  }

  localModels() {
    return this.request<{models: LocalModel[]}>('/api/v1/local-llm');
  }

  installLocalModel(modelId: string) {
    return this.request<{models: LocalModel[]}>('/api/v1/local-llm/download', {method:'POST', body:JSON.stringify({modelId})});
  }

  writeLocally(modelId: string, prompt: string) {
    return this.request<{text:string}>('/api/v1/local-llm/generate', {method:'POST', body:JSON.stringify({modelId, prompt})});
  }

  health() {
    return this.request<{ status: string; version: string; cliReady: boolean }>('/api/v1/health');
  }

  getAuthStatus() {
    return this.request<AuthStatus>('/api/v1/auth/status');
  }

  login(method: AuthMethod = 'auto', signal?: AbortSignal) {
    return this.request<AuthStatus>('/api/v1/auth/login', { method: 'POST', body:JSON.stringify({method}), signal });
  }

  cancelLogin(signal?: AbortSignal) {
    return this.request<AuthStatus>('/api/v1/auth/cancel', {method:'POST', signal});
  }

  logout(signal?: AbortSignal) {
    return this.request<void>('/api/v1/auth/logout', { method: 'POST', signal });
  }

  getConfig() {
    return this.request<AppConfig>('/api/v1/config');
  }

  patchConfig(patch: Partial<AppConfig>) {
    return this.request<AppConfig>('/api/v1/config', {
      method: 'PATCH',
      body: JSON.stringify(stripNullish(patch as Record<string, unknown>))
    });
  }

  getColabStatus(signal?: AbortSignal) {
    return this.request<ColabStatus>('/api/v1/colab/status', { signal });
  }

  connectColab(gpuTier: GpuTier, highMem = false) {
    return this.request<ColabStatus>('/api/v1/colab/connect', {
      method: 'POST',
      body: JSON.stringify({ gpuTier, highMem,
        ...(!/Android/i.test(navigator.userAgent) && { manualDrive: true })
      })
    });
  }

  confirmDrive(promptId: string) {
    return this.request<void>('/api/v1/colab/drive-confirm', {
      method: 'POST', body: JSON.stringify({ promptId })
    });
  }

  async driveBrowser(promptId: string, reopen = false, signal?: AbortSignal) {
    const origin = new URL(this.baseUrl);
    if (origin.protocol !== 'http:' || !['127.0.0.1', 'localhost'].includes(origin.hostname)
        || origin.username || origin.password) throw new Error('需要本机后端');
    const entry = await this.request<{ ticket: string; requested: boolean; remainingSeconds: number }>(
      '/api/v1/colab/drive-browser',
      { method: 'POST', body: JSON.stringify({ promptId, reopen }), signal }
    );
    if (!/^[a-f0-9]{32}$/.test(entry.ticket)) throw new Error('本机入口无效');
    return { url: origin.origin + '/api/v1/colab/drive-browser/' + entry.ticket,
      requested: entry.requested, remaining: entry.remainingSeconds };
  }

  disconnectColab() {
    return this.request<ColabStatus>('/api/v1/colab/disconnect', { method: 'POST' });
  }

  importWorkflow(modelId: string, variantId: string, graph: unknown) {
    return this.request<{ taskId: string }>('/api/v1/workflows', {
      method:'POST', body: JSON.stringify({modelId, variantId, graph})
    });
  }

  getModels() {
    return this.request<{
      models: Array<{ manifest: ModelManifest; verifyByVariant: Record<string, VerifyReport> }>;
    }>('/api/v1/models');
  }

  verifyModel(modelId: string, variantId: string) {
    return this.request<VerifyReport>(`/api/v1/models/${modelId}/verify`, {
      method: 'POST',
      body: JSON.stringify({ variantId })
    });
  }

  downloadModel(modelId: string, variantId: string, backupLocal = false) {
    return this.request<void>(`/api/v1/models/${modelId}/download`, {
      method: 'POST',
      body: JSON.stringify({ variantId, ...(backupLocal ? {backupLocal: true} : {}) })
    });
  }

  resumeMissing(modelId: string, variantId: string, backupLocal = false) {
    return this.request<void>(`/api/v1/models/${modelId}/resume-missing`, {
      method: 'POST',
      body: JSON.stringify({ variantId, ...(backupLocal ? {backupLocal: true} : {}) })
    });
  }

  uninstallModel(modelId: string, request: UninstallRequest) {
    return this.request<UninstallResult>(`/api/v1/models/${encodeURIComponent(modelId)}/uninstall`, {
      method: 'POST', body: JSON.stringify(request)
    });
  }

  maintainConfig(action: MaintenanceAction) {
    return this.request<MaintenanceResult>('/api/v1/config/maintenance', {
      method: 'POST', body: JSON.stringify({ action })
    });
  }

  switchModel(modelId: string, variantId: string, source:'drive'|'hf'='drive') {
    return this.request<void>(`/api/v1/models/${modelId}/switch`, {
      method: 'POST',
      body: JSON.stringify({ variantId, source })
    });
  }

  startDeploy(modelId: string, variantId: string, source:'drive'|'hf'='drive') {
    return this.request<void>('/api/v1/deploy/start', {
      method: 'POST',
      body: JSON.stringify({ modelId, variantId, source })
    });
  }

  getDeployStatus() {
    return this.request<PipelineState>('/api/v1/deploy/status');
  }

  getJobs() {
    return this.request<{ jobs: GenerationJob[]; queue: QueueSettings }>('/api/v1/jobs');
  }

  changeQueue(change: Partial<QueueSettings>) {
    return this.request<QueueSettings>('/api/v1/queue', { method: 'PATCH', body: JSON.stringify(change) });
  }

  stitch(batch: string) {
    return this.request<{items: GalleryItem[]}>(`/api/v1/chains/${encodeURIComponent(batch)}/stitch`, {method:'POST'});
  }

  changeGallery(ids: string[], action: 'favorite' | 'unfavorite' | 'archive') {
    return this.request<{items: GalleryItem[]}>('/api/v1/gallery', { method: 'PATCH', body: JSON.stringify({ids, action}) });
  }

  createJob(payload: {
    count?: number;
    shots?: import('../types/bettercolab').Shot[];
    redrawId?: string;
    modelId: string;
    variantId: string;
    taskId: string;
    params: Record<string, string | number | boolean>;
    backupToDrive?: boolean;
  }) {
    return this.request<GenerationJob>('/api/v1/jobs', {
      method: 'POST',
      body: JSON.stringify(stripNullish(payload as Record<string, unknown>))
    });
  }

  cancelJob(jobId: string) {
    return this.request<void>(`/api/v1/jobs/${jobId}/cancel`, { method: 'POST' });
  }

  getGallery() {
    return this.request<{ items: GalleryItem[] }>('/api/v1/gallery');
  }

  getLogs(limit = 200) {
    return this.request<{ entries: LogEntry[] }>(`/api/v1/logs?limit=${limit}`);
  }

  connectWebSocket(onEvent: (event: WsEventEnvelope) => void, onClose?: () => void): WebSocket {
    const wsUrl = this.baseUrl.replace(/^http/, 'ws') + '/ws/events';
    const ws = new WebSocket(wsUrl);
    ws.onmessage = (msg) => {
      try {
        const parsed = JSON.parse(msg.data) as WsEventEnvelope;
        onEvent(parsed);
      } catch {
        // 忽略无效帧
      }
    };
    ws.onclose = () => onClose?.();
    return ws;
  }
}

export type LocalModel = {id:string; source:string; filename:string; sizeBytes:number; downloadedBytes:number; installed:boolean};
export const apiClient = new BetterColabApiClient();
