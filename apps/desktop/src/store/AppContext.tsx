import React, { createContext, useContext, useEffect, useMemo, useRef, useState } from 'react';
import {
  CATALOG_MODELS,
  hasBuiltinWorkflow,
  GPU_TIER_SPECS,
  INITIAL_GALLERY_ITEMS,
  buildVerifyReport,
  formatBytes,
  createInitialVerifyMap
} from '../data/catalog';
import { ApiError, apiClient } from '../services/apiClient';
import { buildFallbackGpuQueue } from '../utils/connectStage';
import type {
  AppConfig,
  AuthStatus, AuthMethod,
  BackendMode,
  ColabStatus,
  ConcreteGpuTier, GpuTier,
  DownloadProgressState,
  GalleryItem,
  GenerationJob, QueueSettings, Shot,
  MaintenanceAction, MaintenanceResult, UninstallRequest, UninstallResult,
  LogEntry,
  ModelManifest,
  ModelVariant,
  NavPage,
  PipelineStage,
  PipelineState,
  VerifyReport, WsEventEnvelope
} from '../types/bettercolab';

interface ToastMessage {
  id: string;
  tone: 'ok' | 'warn' | 'danger' | 'info';
  text: string;
}

export type WeightStorageTarget = 'cloud_drive' | 'local_and_drive';

interface AppContextValue {
  navPage: NavPage;
  professional: boolean;
  easySource: 'drive'|'hf';
  setEasySource: (s:'drive'|'hf')=>void;
  setProfessional: (v:boolean)=>void;
  effectiveOutput: string;
  setEffectiveOutput: (v:string)=>void;
  language: string;
  setLanguage: (id:string) => void;
  extraDrive: {kind:string;alias:string};
  setExtraDrive: (drive:{kind:string;alias:string})=>void;
  cloudBusy: boolean;
  setCloudBusy: (busy:boolean) => void;
  refreshRuntime: () => Promise<void>;
  setNavPage: (page: NavPage) => void;
  backendMode: BackendMode;
  setBackendMode: (mode: BackendMode) => void;
  backendUrl: string;
  setBackendUrl: (url: string) => void;
  privacyBlur: boolean;
  setPrivacyBlur: (v: boolean) => void;
  autoFillExamplePrompt: boolean;
  setAutoFillExamplePrompt: (v: boolean) => void;
  fillExamplePrompt: () => void;
  weightStorageTarget: WeightStorageTarget;
  setWeightStorageTarget: (v: WeightStorageTarget) => void;
  autoFallbackGpu: boolean;
  setAutoFallbackGpu: (v: boolean) => void;
  gpuPickerOpen: boolean;
  setGpuPickerOpen: (v: boolean) => void;
  onboardingOpen: boolean;
  setOnboardingOpen: (v: boolean) => void;
  settingsOpen: boolean;
  setSettingsOpen: (v: boolean) => void;
  cleanupTarget: {modelId: string; variantId: string} | null;
  setCleanupTarget: (target: {modelId: string; variantId: string} | null) => void;
  uninstall: (modelId: string, request: UninstallRequest) => Promise<void>;
  maintainConfig: (action: MaintenanceAction) => Promise<void>;
  verifyDrawerTarget: { modelId: string; variantId: string } | null;
  verifyingTarget: { modelId: string; variantId: string } | null;
  openVerifyDrawer: (modelId: string, variantId: string) => void;
  closeVerifyDrawer: () => void;

  auth: AuthStatus;
  config: AppConfig;
  updateConfig: (patch: Partial<AppConfig>) => void;
  colab: ColabStatus;
  vramHistory: number[];
  models: ModelManifest[];
  verifyMap: Record<string, Record<string, VerifyReport>>;
  activeModel: ModelManifest;
  activeVariant: ModelVariant;
  activeTaskId: string;
  setActiveTaskId: (taskId: string) => void;
  draftParams: Record<string, string | number | boolean>;
  setDraftParams: React.Dispatch<React.SetStateAction<Record<string, string | number | boolean>>>;
  mediaPreviews: Record<string, string>;
  setMediaPreview: (slotKey: string, url: string) => void;
  clearMediaPreview: (slotKey: string) => void;
  verifyProgressNote: string;
  switchingModel: boolean;

  pipeline: PipelineState;
  downloadProgress: DownloadProgressState | null;
  jobs: GenerationJob[];
  queue: QueueSettings;
  changeQueue: (change: Partial<QueueSettings>) => Promise<void>;
  changeGallery: (ids: string[], action: 'favorite' | 'unfavorite' | 'archive') => Promise<void>;
  gallery: GalleryItem[];
  logs: LogEntry[];
  connectionProgress: string;
  connectionFailure: string;
  toast: ToastMessage | null;
  dismissToast: () => void;

  selectGpuTier: (tier: ConcreteGpuTier) => void;
  connectColab: (tier?: GpuTier, options?: { silentError?: boolean }) => Promise<boolean>;
  disconnectColab: (options?: { silent?: boolean; keepPreparing?: boolean; internal?: boolean }) => Promise<boolean>;
  retryConnectColab: (tier?: GpuTier, onlyConnect?: boolean) => Promise<void>;
  replaceIdleGpu: (tier: ConcreteGpuTier) => Promise<void>;
  cancellingConnection: boolean;
  preparingEnv: boolean;
  autoConnectAndPrepare: (modelId: string, variantId: string) => Promise<void>;
  accountOpen: boolean;
  setAccountOpen: (v: boolean) => void;
  authBusy: 'login'|'logout'|'cancel'|null;
  authNotice: string;
  refreshAuthStatus: () => Promise<AuthStatus | null>;
  loginGoogle: (method?: AuthMethod, switchFirst?: boolean) => Promise<void>;
  logoutGoogle: () => Promise<void>;
  cancelLogin: () => Promise<void>;
  saveProxy: (url: string) => Promise<void>;
  switchModel: (modelId: string, variantId: string) => Promise<boolean>;
  importWorkflow: (file: File) => Promise<void>;
  verifyVariant: (modelId: string, variantId: string) => Promise<VerifyReport>;
  startDownload: (modelId: string, variantId: string, onlyMissing: boolean) => Promise<void>;
  startDeploy: (modelId: string, variantId: string, simulateBroken?: boolean) => Promise<void>;
  applyGpuPreset: () => void;
  stitch: (batch: string) => Promise<void>;
  redraw: (item: GalleryItem) => Promise<void>;
  submitJob: (count?: number, overrides?: GenerationJob["params"], shots?: Shot[]) => Promise<void>;
  cancelJob: (jobId: string) => void;
  loadGalleryParamsToStudio: (item: GalleryItem) => void;
  appendLog: (level: LogEntry['level'], source: string, message: string) => void;
}

const STORAGE_KEY = 'bettercolab.v1.preferences';
const DRAFT_STORAGE_KEY = 'bettercolab.v1.drafts';
const TEXT_PROMPT_KEYS = new Set(['prompt', 'negativePrompt', 'text']);

const DEFAULT_CONFIG: AppConfig = {
  driveModelsRoot: 'MyDrive/BetterColab/models',
  localOutputDir: 'D:\\BetterColab\\Outputs',
  backupToDrive: true,
  defaultModelId: 'wan-2.1',
  defaultVariantId: '1.3b-bf16',
  preferredGpuTier: 'A100_40G',
  idleTimeoutMinutes: 30,
  onboardingCompleted: true
};

const INITIAL_STAGES: PipelineStage[] = [
  { id: 'auth', label: 'Google 账号鉴权', status: 'done', message: 'OAuth2 令牌有效', durationMs: 320 },
  { id: 'instance', label: 'Colab 实例申请', status: 'done', message: 'A100 40GB 已就绪', durationMs: 4180 },
  { id: 'drive', label: 'Drive 权重挂载', status: 'done', message: 'MyDrive/BetterColab/models 已挂载', durationMs: 910 },
  { id: 'verify', label: '权重清单强校验', status: 'done', message: '5/5 文件字节校验 100% 通过', durationMs: 640 },
  { id: 'deploy', label: '锁版本环境部署', status: 'done', message: 'ComfyUI @ 8a4f92c1 锁定对齐', durationMs: 11200 },
  { id: 'tunnel', label: '本地 SSH 隧道就绪', status: 'done', message: '127.0.0.1:8188 安全隧道联通', durationMs: 530 }
];

function buildDefaultParamsForTask(
  model: ModelManifest,
  taskId: string,
  autoFillExample = false
): Record<string, string | number | boolean> {
  const task = model.tasks.find((t) => t.id === taskId) ?? model.tasks[0];
  const next: Record<string, string | number | boolean> = {};
  for (const input of task.inputs) {
    const isPromptText =
      input.type === 'textarea' || (input.type === 'text' && TEXT_PROMPT_KEYS.has(input.key));
    if (isPromptText && !autoFillExample && !task.id.startsWith("import-")) {
      next[input.key] = '';
    } else if (input.defaultValue !== undefined) {
      next[input.key] = input.defaultValue;
    } else if (input.type === 'switch') {
      next[input.key] = false;
    } else {
      next[input.key] = '';
    }
  }
  return next;
}

const AppContext = createContext<AppContextValue | null>(null);

export const AppProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const savedPrefs = useMemo(() => {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      return raw
        ? (JSON.parse(raw) as Partial<
            AppConfig & {
              backendMode: BackendMode;
              backendUrl: string;
              privacyBlur: boolean;
              autoFillExamplePrompt: boolean;
              weightStorageTarget: WeightStorageTarget;
              autoFallbackGpu: boolean;
            }
          >)
        : {};
    } catch {
      return {};
    }
  }, []);

  const [config, setConfig] = useState<AppConfig>({ ...DEFAULT_CONFIG, ...savedPrefs });
  const isNative = Boolean((window as unknown as {__TAURI_INTERNALS__?:unknown}).__TAURI_INTERNALS__);
  const [backendMode, setBackendMode] = useState<BackendMode>(savedPrefs.backendMode ?? (isNative ? 'live' : 'mock'));
  const [backendUrl, setBackendUrl] = useState<string>(savedPrefs.backendUrl ?? 'http://127.0.0.1:8765');
  const [privacyBlur, setPrivacyBlur] = useState<boolean>(savedPrefs.privacyBlur ?? false);
  const [autoFillExamplePrompt, setAutoFillExamplePrompt] = useState<boolean>(
    savedPrefs.autoFillExamplePrompt ?? false
  );
  const [weightStorageTarget, setWeightStorageTarget] = useState<WeightStorageTarget>(
    savedPrefs.weightStorageTarget ?? 'cloud_drive'
  );
  const [autoFallbackGpu, setAutoFallbackGpu] = useState<boolean>(savedPrefs.autoFallbackGpu ?? false);

  const [easySource,setEasySource] = useState<'drive'|'hf'>('drive');
  const [professional,setProfessional] = useState(false);
  const [effectiveOutput,setEffectiveOutput] = useState('');
  const [language, setLanguage] = useState('');
  const [extraDrive,setExtraDrive]=useState({kind:'',alias:''});
  const [cloudBusy, setCloudBusy] = useState(false);
  useEffect(()=>{ if (backendMode !== 'live') setLanguage(''); },[backendMode]);
  const [navPage, setNavPage] = useState<NavPage>('studio');
  const [gpuPickerOpen, setGpuPickerOpen] = useState<boolean>(false);
  const [onboardingOpen, setOnboardingOpen] = useState<boolean>(false);
  const [settingsOpen, setSettingsOpen] = useState<boolean>(false);
  const [cleanupTarget, setCleanupTarget] = useState<{modelId: string; variantId: string} | null>(null);
  const [verifyDrawerTarget, setVerifyDrawerTarget] = useState<{ modelId: string; variantId: string } | null>(null);

  const [accountOpen, setAccountOpen] = useState(false);
  const [authBusy, setAuthBusy] = useState<'login'|'logout'|'cancel'|null>(null);
  const [authNotice, setAuthNotice] = useState('');
  const authAttempt = useRef<AbortController | null>(null);
  const [auth, setAuth] = useState<AuthStatus>({authenticated:false, driveMounted:false});

  // Invalidate late HTTP reads after a newer WS snapshot, account switch or runtime command.
  const statusRevision = useRef(0);
  const runtimeCommand = useRef(0);
  const pendingCommand = useRef<'connect' | 'disconnect' | null>(null);
  const [cancellingConnection, setCancellingConnection] = useState(false);
  const liveConnect = useRef<{tier: GpuTier; accepted: Promise<void>; markAccepted: () => void} | null>(null);
  const observeConnect = (s: Partial<ColabStatus>) => {
    const attempt = liveConnect.current;
    if (attempt && (s.state === 'connecting' || s.state === 'connected') &&
        (attempt.tier === 'AUTO' || s.gpuTier === attempt.tier)) attempt.markAccepted();
  };
  const authEpoch = useRef(0);
  const preferredTier = useRef(config.preferredGpuTier);
  preferredTier.current = config.preferredGpuTier;

  const readRuntimeStatus = async () => {
    const revision = ++statusRevision.current;
    const status = await apiClient.getColabStatus();
    if (revision === statusRevision.current) {
      observeConnect(status);
      colabStateRef.current = status.state;
      setColab(status);
    }
    return status;
  };

  const initialGpu = (config.preferredGpuTier === 'AUTO' ? 'A100_40G' : config.preferredGpuTier) as ConcreteGpuTier;
  const initialSpec = GPU_TIER_SPECS[initialGpu];

  const [colab, setColab] = useState<ColabStatus>(() => backendMode === 'live' ? {
    state: 'disconnected', gpuTier: config.preferredGpuTier, vramTotalGb: 0, vramUsedGb: 0,
    ramTotalGb: 0, ramUsedGb: 0, driveTotalGb: 0, driveUsedGb: 0, cuRemaining: 0,
    cuBurnRatePerHour: 0, idleRemainingSeconds: 0
  } : {
    state: 'connected',
    gpuTier: initialGpu,
    gpuName: initialSpec.label,
    vramTotalGb: initialSpec.vramGb,
    vramUsedGb: Math.min(initialSpec.vramGb - 4, 24.6),
    ramTotalGb: initialSpec.ramGb,
    ramUsedGb: 28.4,
    driveTotalGb: 200,
    driveUsedGb: 64.2,
    cuRemaining: 84.6,
    cuBurnRatePerHour: initialSpec.cuPerHour,
    idleRemainingSeconds: config.idleTimeoutMinutes * 60,
    activeModelId: config.defaultModelId,
    activeVariantId: config.defaultVariantId,
    tunnelPort: 8188
  });

  const [vramHistory, setVramHistory] = useState<number[]>([
    18.2, 19.8, 21.0, 23.4, 24.1, 24.8, 24.4, 24.6, 24.5, 24.9, 24.7, 24.6
  ]);

  const [models, setModels] = useState<ModelManifest[]>(CATALOG_MODELS);
  const [verifyMap, setVerifyMap] = useState<Record<string, Record<string, VerifyReport>>>(() =>
    backendMode === 'mock' ? createInitialVerifyMap() : {}
  );
  useEffect(() => {
    if (backendMode === 'live' && colab.state !== 'connected') setVerifyMap({});
  }, [backendMode, colab.state]);

  const [activeModelId, setActiveModelId] = useState<string>(config.defaultModelId);
  const [activeVariantId, setActiveVariantId] = useState<string>(config.defaultVariantId);

  const selectedModel = useMemo(
    () => models.find((m) => m.id === activeModelId) ?? models[0],
    [models, activeModelId]
  );
  const activeVariant = useMemo(
    () => selectedModel.variants.find((v) => v.id === activeVariantId) ?? selectedModel.variants[0],
    [selectedModel, activeVariantId]
  );
  const activeModel = useMemo(
    () => ({...selectedModel, tasks: selectedModel.tasks.filter(t => !t.variantId || t.variantId === activeVariant.id)}),
    [selectedModel, activeVariant]
  );

  const [activeTaskIdState, setActiveTaskIdState] = useState<string>(activeModel.tasks[0].id);
  const activeTaskId = useMemo(
    () => (activeModel.tasks.some((t) => t.id === activeTaskIdState) ? activeTaskIdState : activeModel.tasks[0].id),
    [activeModel, activeTaskIdState]
  );
  const currentDraftKey = `${activeModel.id}::${activeVariant.id}::${activeTaskId}`;

  const [draftsByKey, setDraftsByKey] = useState<Record<string, Record<string, string | number | boolean>>>(() => {
    try {
      const raw = localStorage.getItem(DRAFT_STORAGE_KEY);
      const parsed = raw ? (JSON.parse(raw) as unknown) : null;
      return parsed && typeof parsed === 'object' ? (parsed as Record<string, Record<string, string | number | boolean>>) : {};
    } catch {
      return {};
    }
  });

  const defaultParamsForCurrent = useMemo(
    () => ({
      ...buildDefaultParamsForTask(activeModel, activeTaskId, autoFillExamplePrompt),
      ...(colab.gpuTier === 'T4' ? activeModel.tasks.find(t => t.id === activeTaskId)?.gpuPresets.T4 : {})
    }),
    [activeModel, activeTaskId, autoFillExamplePrompt, colab.gpuTier]
  );

  const draftParams = useMemo(
    () => ({ ...defaultParamsForCurrent, ...(draftsByKey[currentDraftKey] ?? {}) }),
    [defaultParamsForCurrent, draftsByKey, currentDraftKey]
  );

  const setDraftParams: React.Dispatch<React.SetStateAction<Record<string, string | number | boolean>>> = (
    updater
  ) => {
    setDraftsByKey((prev) => {
      const currentMerged = { ...defaultParamsForCurrent, ...(prev[currentDraftKey] ?? {}) };
      const next = typeof updater === 'function' ? updater(currentMerged) : updater;
      return { ...prev, [currentDraftKey]: next };
    });
  };

  const [mediaPreviewsByKey, setMediaPreviewsByKey] = useState<Record<string, Record<string, string>>>({});
  const mediaPreviewsRef = useRef(mediaPreviewsByKey);
  mediaPreviewsRef.current = mediaPreviewsByKey;

  useEffect(
    () => () => {
      for (const slots of Object.values(mediaPreviewsRef.current)) {
        for (const url of Object.values(slots)) {
          URL.revokeObjectURL(url);
        }
      }
    },
    []
  );

  const setMediaPreview = (slotKey: string, url: string) => {
    setMediaPreviewsByKey((prev) => {
      const group = prev[currentDraftKey] ?? {};
      const old = group[slotKey];
      if (old && old !== url) URL.revokeObjectURL(old);
      return { ...prev, [currentDraftKey]: { ...group, [slotKey]: url } };
    });
  };

  const clearMediaPreview = (slotKey: string) => {
    setMediaPreviewsByKey((prev) => {
      const group = prev[currentDraftKey];
      if (!group || !(slotKey in group)) return prev;
      URL.revokeObjectURL(group[slotKey]);
      const nextGroup = { ...group };
      delete nextGroup[slotKey];
      return { ...prev, [currentDraftKey]: nextGroup };
    });
  };

  const [verifyProgressNote, setVerifyProgressNote] = useState('');
  const [switchingModel, setSwitchingModel] = useState(false);

  const [pipeline, setPipeline] = useState<PipelineState>({
    overallStatus: 'ready',
    targetModelId: config.defaultModelId,
    targetVariantId: config.defaultVariantId,
    stages: INITIAL_STAGES
  });

  const [downloadProgress, setDownloadProgress] = useState<DownloadProgressState | null>(null);
  const [queue, setQueue] = useState<QueueSettings>({ pending: [], paused: false, pauseOnError: false, autoDisconnect: false, releasing: false });
  const queueVersion = useRef(0);
  const refreshJobs = async () => {
    const version = ++queueVersion.current;
    const result = await apiClient.getJobs();
    if (version !== queueVersion.current) return;
    setJobs(result.jobs.reverse());
    if (result.queue) setQueue(result.queue);
  };
  const changeQueue = async (change: Partial<QueueSettings>) => {
    try {
      await apiClient.changeQueue(change);
      await refreshJobs();
    } catch (error) {
      showToast('warn', (error as Error).message);
      void refreshJobs().catch(() => {});
    }
  };
  const changeGallery = async (ids: string[], action: 'favorite' | 'unfavorite' | 'archive') => {
    try {
      setGallery((await apiClient.changeGallery(ids, action)).items);
    } catch (error) {
      showToast('warn', (error as Error).message);
    }
  };
  const [jobs, setJobs] = useState<GenerationJob[]>([]);
  const [gallery, setGallery] = useState<GalleryItem[]>(INITIAL_GALLERY_ITEMS);
  const [connectionProgress, setConnectionProgress] = useState('');
  const [connectionFailure, setConnectionFailure] = useState('');
  const [logs, setLogs] = useState<LogEntry[]>([
    {
      id: 'log-1',
      timestamp: '16:58:01',
      level: 'INFO',
      source: 'colab_runtime',
      message: '已通过本地 OAuth2 + SSH 端口转发接管 NVIDIA A100 40GB 实例 (127.0.0.1:8188)'
    },
    {
      id: 'log-2',
      timestamp: '16:58:03',
      level: 'INFO',
      source: 'weight_verifier',
      message: 'MiniMax H3 (int8) 5/5 文件字节校验 100% 通过，Manifest Gate 放行'
    },
    {
      id: 'log-3',
      timestamp: '16:58:12',
      level: 'WARN',
      source: 'weight_verifier',
      message: '检测到 MiniMax H3 (fp8) 存在 1 个 .part 残留及 1 个缺失文件，已锁定禁止部署直至补齐'
    }
  ]);

  const [toast, setToast] = useState<ToastMessage | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  const [preparingEnv, setPreparingEnv] = useState(false);
  const [verifyingTarget, setVerifyingTarget] = useState<{ modelId: string; variantId: string } | null>(null);
  const pendingAutoDeployRef = useRef<{ modelId: string; variantId: string } | null>(null);
  const autoRecoveringRef = useRef(false);
  const userCancelledRef = useRef(false);
  const cardAcquiredRef = useRef(false);
  const autoFallbackGpuRef = useRef(autoFallbackGpu);
  autoFallbackGpuRef.current = autoFallbackGpu;
  const activeVariantMinVramRef = useRef(activeVariant.minVramGb);
  activeVariantMinVramRef.current = activeVariant.minVramGb;
  const lastConnectErrorRef = useRef<{ status?: number; message: string } | null>(null);
  const colabStateRef = useRef<ColabStatus['state']>('disconnected');
  colabStateRef.current = colab.state;

  const showToast = (tone: ToastMessage['tone'], text: string) => {
    setToast({ id: String(Date.now()), tone, text });
    if (toastTimerRef.current) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => setToast(null), 4200);
  };

  const appendLog = (level: LogEntry['level'], source: string, message: string) => {
    const now = new Date();
    const timestamp = now.toTimeString().slice(0, 8);
    setLogs((prev) => [
      { id: `log-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`, timestamp, level, source, message },
      ...prev.slice(0, 199)
    ]);
  };

  // Covers login, restored sessions, refresh/cancel reconciliation and backend changes.
  // Socket transitions supersede reads; no polling loop is needed for CU updates.
  useEffect(() => {
    if (backendMode !== 'live' || !auth.authenticated) return;
    void readRuntimeStatus().catch(() => {});
  }, [backendMode, auth.authenticated, auth.email]);

  // 持久化本地配置与创作草稿
  useEffect(() => {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          ...config,
          backendMode,
          backendUrl,
          privacyBlur,
          autoFillExamplePrompt,
          weightStorageTarget,
          autoFallbackGpu
        })
      );
    } catch {
      // 忽略写入异常
    }
  }, [config, backendMode, backendUrl, privacyBlur, autoFillExamplePrompt, weightStorageTarget, autoFallbackGpu]);

  useEffect(() => {
    try {
      localStorage.setItem(DRAFT_STORAGE_KEY, JSON.stringify(draftsByKey));
    } catch {
      // 忽略写入配额异常
    }
  }, [draftsByKey]);

  // 同步 Live 后端地址并监听 WebSocket
  useEffect(() => {
    ++authEpoch.current;
    ++runtimeCommand.current;
    ++statusRevision.current;
    pendingCommand.current = null;
    setCancellingConnection(false);
    try {
      const u = new URL(backendUrl);
      if (!['http:', 'https:'].includes(u.protocol) || !['localhost','127.0.0.1','[::1]'].includes(u.hostname) ||
          u.pathname !== '/' || u.search || u.hash || u.username || u.password) throw new Error();
      apiClient.setBaseUrl(u.origin);
    } catch {
      apiClient.setBaseUrl(''); // disabled until a valid loopback URL is applied
      setAuth({authenticated:false}); showToast('danger','后端地址必须是本机 HTTP(S) 回环地址。'); return;
    }
    setAuth({authenticated:false, driveMounted:false});
    setAuthBusy(null); setAuthNotice('');
    if (backendMode !== 'live') return;
    // Clear demo account/runtime state immediately on a real connection attempt.
    setColab(prev => ({...prev,state:'disconnected',activeModelId:undefined,activeVariantId:undefined,
      gpuUtilization:undefined,vramTotalGb:0,vramUsedGb:0,ramTotalGb:0,ramUsedGb:0,driveTotalGb:0,driveUsedGb:0,cuRemaining:0,cuBurnRatePerHour:0,idleRemainingSeconds:0,tunnelPort:undefined}));
    setVerifyMap({}); setLogs([]); setJobs([]); setGallery([]);
    setPipeline({overallStatus:'idle',stages:[]});
    let cancelled = false;
    let hydrated = false;
    const mountedAt = Date.now();
    let retryRefreshTimer = 0;
    const refresh = async () => {
      try {
        await apiClient.health();
        const epoch = authEpoch.current;
        const couldRefreshAuth = !authAttempt.current;
        const authRes = await apiClient.getAuthStatus();
        if (cancelled) return;
        if (couldRefreshAuth && epoch === authEpoch.current && !authAttempt.current) setAuth(authRes);
        const [cfgRes, colabRes, modelsRes, deployRes, jobsRes, galleryRes, logsRes] =
          await Promise.all([
            apiClient.getConfig(),
            readRuntimeStatus(),
            apiClient.getModels(),
            apiClient.getDeployStatus(),
            apiClient.getJobs(),
            apiClient.getGallery(),
            apiClient.getLogs()
          ]);
        if (cancelled) return;
        hydrated = true;
        window.clearTimeout(retryRefreshTimer);
        setConfig(cfgRes);
        if (modelsRes.models.length) {
          setModels(modelsRes.models.map((m) => m.manifest));
          setActiveModelId(colabRes.activeModelId ?? cfgRes.defaultModelId);
          setActiveVariantId(colabRes.activeVariantId ?? cfgRes.defaultVariantId);
        }
        const nextVerify: Record<string, Record<string, VerifyReport>> = {};
        for (const item of modelsRes.models) {
          nextVerify[item.manifest.id] = item.verifyByVariant;
        }
        setVerifyMap(colabRes.state === 'connected' ? nextVerify : {});
        setPipeline(deployRes);
        setJobs(jobsRes.jobs.reverse());
        if (jobsRes.queue) setQueue(jobsRes.queue);
        setGallery(galleryRes.items);
        // REST returns oldest first. WS entries are prepended.
        const recent = logsRes.entries.slice().reverse();
        setLogs(recent);
        if (colabRes.state === 'connecting') {
          const latest = recent.find(entry => entry.source === 'colab');
          if (latest?.level === 'INFO') setConnectionProgress(latest.message);
        }
      } catch (err) {
        if (cancelled) return;
        // 原生桌面版冷启动时 sidecar 解包绑定端口需 1-3 秒，期间静默重试避免误报
        if (isNative && !hydrated && Date.now() - mountedAt < 15000) {
          window.clearTimeout(retryRefreshTimer);
          retryRefreshTimer = window.setTimeout(() => {
            if (!cancelled && !hydrated) void refresh();
          }, 1000);
          return;
        }
        showToast('danger', `连接本地后端失败：${(err as Error).message}`);
      }
    };
    const onEvent = (evt: WsEventEnvelope) => {
      if (cancelled) return;
      const p = evt.payload;
      if (evt.type === 'telemetry.tick') {
        const tick = p as unknown as Partial<ColabStatus>;
        if (tick.drivePromptId || tick.state === 'connected') cardAcquiredRef.current = true;
        if (tick.state === 'disconnected') cardAcquiredRef.current = false;
        ++statusRevision.current;
        observeConnect(tick);
        // WS telemetry omits optional model/tunnel details. Keep them while online;
        // clear old instance identity when a release is acknowledged.
        setColab(prev => tick.state === 'disconnected'
          ? {...prev, activeModelId: undefined, activeVariantId: undefined, gpuName: undefined, tunnelPort: undefined, gpuUtilization: undefined, ...tick}
          : {...prev, gpuUtilization: undefined, ...tick});
        if (tick.state === 'disconnected' || tick.state === 'error') {
          if (!autoRecoveringRef.current) {
            pendingAutoDeployRef.current = null;
            setPreparingEnv(false);
          }
          setVerifyingTarget(null);
          setVerifyProgressNote('');
          setDownloadProgress(null);
        }
        if (typeof tick.vramUsedGb === 'number') {
          setVramHistory((prev) => [...prev.slice(-19), tick.vramUsedGb!]);
        }
      } else if (evt.type === 'pipeline.update') {
        const nextPipeline = p as unknown as PipelineState;
        setPipeline(nextPipeline);
        if (nextPipeline.overallStatus === 'error') {
          const failed = nextPipeline.stages.find(stage => stage.status === 'error');
          showToast('danger', (failed?.label ?? '部署') + '失败 · ' + (failed?.message || '请查看部署与诊断'));
          void readRuntimeStatus().catch(() => {});
        }
        if (nextPipeline.overallStatus === 'ready') {
          setColab((prev) => ({
            ...prev,
            activeModelId: nextPipeline.targetModelId ?? prev.activeModelId,
            activeVariantId: nextPipeline.targetVariantId ?? prev.activeVariantId
          }));
          void readRuntimeStatus().catch(() => {});
        }
        if (
          nextPipeline.overallStatus === 'ready' ||
          nextPipeline.overallStatus === 'error' ||
          nextPipeline.overallStatus === 'blocked'
        ) {
          pendingAutoDeployRef.current = null;
          setPreparingEnv(false);
          setVerifyProgressNote('');
          setDownloadProgress(null);
        }
      } else if (evt.type === 'download.progress') {
        const dp = p as unknown as {
          modelId: string;
          variantId: string;
          currentFile: string;
          filePercent?: number;
          overallPercent: number;
          speedMbps: number;
          etaSeconds?: number;
        };
        setDownloadProgress(
          dp.overallPercent >= 100
            ? null
            : {
                active: true,
                modelId: dp.modelId,
                variantId: dp.variantId,
                currentFile: dp.currentFile,
                filePercent: dp.filePercent ?? dp.overallPercent,
                overallPercent: dp.overallPercent,
                speedMbps: dp.speedMbps,
                etaSeconds: dp.etaSeconds ?? 0
              }
        );
      } else if (evt.type === 'verify.result') {
        const vr = p as unknown as VerifyReport;
        setVerifyProgressNote('');
        setVerifyMap((prev) => ({
          ...prev,
          [vr.modelId]: { ...(prev[vr.modelId] ?? {}), [vr.variantId]: vr }
        }));
        const pending = pendingAutoDeployRef.current;
        if (pending && pending.modelId === vr.modelId && pending.variantId === vr.variantId) {
          pendingAutoDeployRef.current = null;
          deployLock.current = false;
          setPreparingEnv(false);
          if (vr.passed) {
            showToast('ok', '权重校验 100% 通过，正在自动启动 6 阶段锁版本部署...');
            void startDeploy(vr.modelId, vr.variantId, false);
          } else {
            setVerifyDrawerTarget({ modelId: vr.modelId, variantId: vr.variantId });
            showToast('warn', '权重下载后仍未通过完整校验，请查看缺失清单');
          }
        }
      } else if (evt.type === 'model.uninstalled') {
        const r = p as unknown as UninstallResult & UninstallRequest;
        if (r.scope !== 'local') storeVerifyReport(r.verifyReport);
        setColab(r.colabStatus);
      } else if (evt.type === 'model.switched') {
        const sw = p as unknown as { modelId?: string; variantId?: string };
        if (sw.modelId) setActiveModelId(sw.modelId);
        if (sw.variantId) setActiveVariantId(sw.variantId);
        setColab((prev) => ({
          ...prev,
          activeModelId: sw.modelId ?? prev.activeModelId,
          activeVariantId: sw.variantId ?? prev.activeVariantId
        }));
      } else if (evt.type === 'queue.updated') {
        setQueue(p as unknown as QueueSettings);
        void refreshJobs().catch(() => {});
      } else if (evt.type === 'job.progress') {
        const jp = p as unknown as {
          jobId: string;
          progress: number;
          stepLabel: string;
          etaSeconds?: number;
        };
        setJobs((prev) =>
          prev.map((j) =>
            j.id === jp.jobId
              ? {
                  ...j,
                  startedAt: j.startedAt ?? new Date().toISOString(),
                  status: jp.progress >= 95 ? 'downloading_result' : 'running',
                  progress: Math.max(j.progress, jp.progress),
                  stepLabel: jp.stepLabel,
                  etaSeconds: jp.etaSeconds
                }
              : j
          )
        );
      } else if (evt.type === 'job.completed') {
        void refreshJobs().catch(() => {});
        const jc = p as unknown as {
          jobId: string;
          localOutputPath?: string;
          driveBackupPath?: string;
        };
        setJobs((prev) =>
          prev.map((j) =>
            j.id === jc.jobId
              ? {
                  ...j,
                  status: 'completed',
                  progress: 100,
                  stepLabel: '已完成并回传本地目录',
                  localOutputPath: jc.localOutputPath,
                  driveBackupPath: jc.driveBackupPath
                }
              : j
          )
        );
        apiClient
          .getGallery()
          .then((res) => setGallery(res.items))
          .catch(() => {});
        showToast('ok', '云端生成完成，成品已回传至本地目录');
      } else if (evt.type === 'job.failed') {
        const jf = p as unknown as { jobId: string; errorMessage?: string; message?: string };
        setJobs((prev) =>
          prev.map((j) =>
            j.id === jf.jobId
              ? { ...j, status: 'failed', errorMessage: jf.errorMessage ?? jf.message ?? '执行失败' }
              : j
          )
        );
        showToast('danger', jf.errorMessage ?? jf.message ?? '任务执行失败');
      } else if (evt.type === 'log.entry') {
        const entry = p as unknown as LogEntry;
        if (entry.source === 'colab' && entry.level === 'INFO') {
          setConnectionProgress(entry.message);
          if (/已收到实例|等待内核|启动 Python 内核|核实显卡|Google Drive|Drive 授权|Drive 挂载|SSH|主机密钥|初始监控/i.test(entry.message)) {
            cardAcquiredRef.current = true;
          }
        }
        if (entry.source === 'jobs' && entry.level === 'ERROR') showToast('danger', entry.message);
        if (entry.source === 'verify') setVerifyProgressNote(entry.message);
        if (entry.level === 'ERROR' && entry.source === 'download') {
          showToast('danger', '下载或备份失败 · ' + entry.message);
          pendingAutoDeployRef.current = null;
          setPreparingEnv(false);
          setVerifyProgressNote('');
          setDownloadProgress(null);
        }
        setLogs((prev) => [entry, ...prev.slice(0, 199)]);
      }

    };

    // Cold-started sidecars and mobile reconnects: rehydrate after each socket open.
    let ws: WebSocket | undefined, retry = 0, reconnectTimer = 0;
    const connectEvents = () => {
      if (cancelled) return;
      ws = apiClient.connectWebSocket(onEvent, () => {
        if (!cancelled) reconnectTimer = window.setTimeout(connectEvents, Math.min(10000, 500 * 2 ** Math.min(retry++,5)));
      });
      ws.onopen = () => { retry=0; if (!cancelled) void refresh(); };
    };
    connectEvents();
    // REST remains useful when the websocket is unavailable.
    void refresh();
    // A hidden or unattended open window must not reset the paid GPU idle timer.
    let lastActive = 0;
    const notifyInteraction = (event: Event) => {
      if (event.isTrusted && !document.hidden && ws?.readyState === WebSocket.OPEN && Date.now()-lastActive >= 30000) {
        lastActive=Date.now(); ws.send('heartbeat');
      }
    };
    window.addEventListener('pointerdown',notifyInteraction);
    window.addEventListener('keydown',notifyInteraction);
    return () => {
      ++authEpoch.current; ++runtimeCommand.current; ++statusRevision.current;
      pendingCommand.current = null;
      liveConnect.current?.markAccepted(); liveConnect.current = null;
      cancelled = true; authAttempt.current?.abort(); authAttempt.current = null;
      window.clearTimeout(reconnectTimer); window.clearTimeout(retryRefreshTimer); ws?.close();
      window.removeEventListener('pointerdown',notifyInteraction);
      window.removeEventListener('keydown',notifyInteraction);
    };
  }, [backendMode, backendUrl]);

  // Mock 心跳：每 2 秒刷新显存平滑波动、CU 消耗与闲置看门狗倒计时
  useEffect(() => {
    if (backendMode !== 'mock') return;
    const timer = window.setInterval(() => {
      setColab((prev) => {
        if (prev.state !== 'connected') return prev;
        const hasRunningJob = jobs.some((j) => j.status === 'running' || j.status === 'downloading_result');
        const jitter = (Math.random() - 0.5) * (hasRunningJob ? 1.4 : 0.45);
        const baseTarget = hasRunningJob
          ? Math.min(prev.vramTotalGb * 0.86, prev.vramUsedGb + 0.5)
          : Math.max(3.2, Math.min(prev.vramTotalGb * 0.72, prev.vramUsedGb));
        const nextVram = Number(Math.max(1.8, Math.min(prev.vramTotalGb - 0.8, baseTarget + jitter)).toFixed(1));
        const nextIdle = hasRunningJob ? config.idleTimeoutMinutes * 60 : Math.max(0, prev.idleRemainingSeconds - 2);

        if (nextIdle === 0) {
          appendLog('WARN', 'idle_watchdog', `闲置超过 ${config.idleTimeoutMinutes} 分钟，已自动断开并释放 Colab 实例`);
          showToast('warn', '闲置保护触发，已自动释放 Colab 实例停止计费');
          return {
            ...prev,
            state: 'disconnected',
            vramUsedGb: 0,
            ramUsedGb: 0,
            cuBurnRatePerHour: 0,
            idleRemainingSeconds: 0,
            tunnelPort: undefined
          };
        }

        setVramHistory((h) => [...h.slice(-19), nextVram]);
        return {
          ...prev,
          vramUsedGb: nextVram,
          cuRemaining: Number(Math.max(0, prev.cuRemaining - prev.cuBurnRatePerHour / 1800).toFixed(2)),
          idleRemainingSeconds: nextIdle
        };
      });
    }, 2000);

    return () => window.clearInterval(timer);
  }, [backendMode, jobs, config.idleTimeoutMinutes]);

  const setActiveTaskId = (taskId: string) => {
    setActiveTaskIdState(taskId);
  };

  const fillExamplePrompt = () => {
    const task = activeModel.tasks.find((t) => t.id === activeTaskId) ?? activeModel.tasks[0];
    const patch: Record<string, string | number | boolean> = {};
    for (const input of task.inputs) {
      const isPromptText =
        input.type === 'textarea' || (input.type === 'text' && TEXT_PROMPT_KEYS.has(input.key));
      if (isPromptText && input.defaultValue !== undefined) {
        patch[input.key] = input.defaultValue;
      }
    }
    if (Object.keys(patch).length === 0) {
      showToast('info', '当前任务暂无预置示例提示词');
      return;
    }
    setDraftParams((prev) => ({ ...prev, ...patch }));
    showToast('ok', '已填入示例提示词');
  };

  const updateConfig = (patch: Partial<AppConfig>) => {
    if (patch.driveModelsRoot && patch.driveModelsRoot !== config.driveModelsRoot) setVerifyMap({});
    if (patch.preferredGpuTier) preferredTier.current = patch.preferredGpuTier;
    setConfig((prev) => ({ ...prev, ...patch }));
    if (backendMode === 'live') {
      apiClient.patchConfig(patch).catch((err) => {
        if (patch.experimentalT4H3!==undefined||patch.localOutputDir!==undefined) {
          setConfig(prev=>({...prev,...(patch.experimentalT4H3!==undefined&&prev.experimentalT4H3===patch.experimentalT4H3?{experimentalT4H3:config.experimentalT4H3}:{}),
            ...(patch.localOutputDir!==undefined&&prev.localOutputDir===patch.localOutputDir?{localOutputDir:config.localOutputDir}:{})}));
        }
        if (patch.driveModelsRoot) {
          setConfig(prev => prev.driveModelsRoot === patch.driveModelsRoot
            ? {...prev, driveModelsRoot: config.driveModelsRoot} : prev);
        }
        showToast('danger', (err as Error).message);
      });
    }
  };

  const selectGpuTier = (tier: ConcreteGpuTier) => {
    const spec = GPU_TIER_SPECS[tier];
    updateConfig({ preferredGpuTier: tier });
    if (backendMode === 'mock') setColab((prev) => ({
      ...prev,
      gpuTier: tier,
      gpuName: spec.label,
      vramTotalGb: spec.vramGb,
      ramTotalGb: spec.ramGb,
      vramUsedGb: prev.state === 'connected' ? Math.min(spec.vramGb - 2, Math.max(4.5, prev.vramUsedGb)) : 0,
      cuBurnRatePerHour: prev.state === 'connected' ? spec.cuPerHour : 0
    }));
    appendLog('INFO', 'colab_runtime', `已选择目标显卡预设：${spec.label}`);
  };

  const requireBinding = (purpose: string) => {
    if (backendMode !== 'live' || auth.authenticated) return false;
    setAuthNotice(`请先绑定 Google 邮箱，再${purpose}。授权不会自动申请 GPU 或开始下载。`);
    setAccountOpen(true); return true;
  };

  const connectColab = async (
    selectedTier: GpuTier = preferredTier.current,
    options?: { silentError?: boolean }
  ): Promise<boolean> => {
    if (requireBinding('连接算力') || pendingCommand.current || colabStateRef.current === 'connecting') return false;
    userCancelledRef.current = false;
    cardAcquiredRef.current = false;
    const command = ++runtimeCommand.current;
    ++statusRevision.current;
    pendingCommand.current = 'connect';
    lastConnectErrorRef.current = null;
    setConnectionFailure('');
    setConnectionProgress('');
    colabStateRef.current = 'connecting';
    setColab(prev => ({...prev, state: 'connecting', gpuTier: selectedTier}));
    if (backendMode === 'live') {
      // A separate disconnect POST may reach the sidecar before a submitted
      // connect POST. Remember its actual receipt, not just optimistic UI state.
      let markAccepted!: () => void;
      const accepted = new Promise<void>(resolve => { markAccepted = resolve; });
      const attempt = {tier: selectedTier, accepted, markAccepted};
      liveConnect.current = attempt;
      try {
        const status = await apiClient.connectColab(selectedTier);
        if (command !== runtimeCommand.current) return false;
        ++statusRevision.current;
        colabStateRef.current = status.state;
        setColab(status);
        if (status.state !== 'connected') return false;
        cardAcquiredRef.current = true;
        showToast('ok', '已连接 Colab GPU 运行时');
        return true;
      } catch (err) {
        if (command !== runtimeCommand.current) return false;
        const msg = safeServiceMessage(err);
        lastConnectErrorRef.current = {
          status: err instanceof ApiError ? err.status : undefined,
          message: msg
        };
        setConnectionFailure(msg.split(' [ws=')[0]);
        // 等待后端给出清理结果。已释放的会话无需再让用户重置。
        try {
          const latest = await readRuntimeStatus();
          if (command !== runtimeCommand.current) return false;
          if (latest.state === 'disconnected') cardAcquiredRef.current = false;
        } catch {
          if (command !== runtimeCommand.current) return false;
          colabStateRef.current = 'error';
          setColab(prev => ({ ...prev, state: 'error' }));
        }
        if (!options?.silentError) {
          showToast('danger', `连接 Colab 失败：${msg}`);
        }
        return false;
      } finally {
        attempt.markAccepted(); // the connect request itself has finished
        if (liveConnect.current === attempt) liveConnect.current = null;
        if (command === runtimeCommand.current) pendingCommand.current = null;
      }
    }

    const tier = (selectedTier === 'AUTO' ? 'A100_40G' : selectedTier) as ConcreteGpuTier;
    const spec = GPU_TIER_SPECS[tier];
    appendLog('INFO', 'colab_runtime', `正在通过本地 OAuth2 申请 ${spec.label} 并建立 SSH 隧道...`);

    await new Promise((r) => setTimeout(r, 900));
    if (command !== runtimeCommand.current) return false;
    pendingCommand.current = null;
    const initialVram = Number(Math.min(spec.vramGb * 0.6, activeVariant.minVramGb * 0.92).toFixed(1));
    colabStateRef.current = 'connected';
    setColab((prev) => ({
      ...prev,
      state: 'connected',
      gpuTier: tier,
      gpuName: spec.label,
      vramTotalGb: spec.vramGb,
      vramUsedGb: initialVram,
      ramTotalGb: spec.ramGb,
      ramUsedGb: Number((spec.ramGb * 0.34).toFixed(1)),
      cuBurnRatePerHour: spec.cuPerHour,
      idleRemainingSeconds: config.idleTimeoutMinutes * 60,
      tunnelPort: 8188
    }));
    setVramHistory((prev) => [...prev.slice(-11), initialVram]);
    appendLog('INFO', 'colab_runtime', `连接成功：${spec.label} 已就绪，本地端口 127.0.0.1:8188`);
    showToast('ok', `已连接 ${spec.shortName}，显存与 Drive 监控实时同步中`);
    return true;
  };

  const disconnectColab = async (options?: {
    silent?: boolean;
    keepPreparing?: boolean;
    internal?: boolean;
  }): Promise<boolean> => {
    if (!options?.internal) {
      userCancelledRef.current = true;
    }
    if (pendingCommand.current === 'disconnect') return false;
    const cancelling = pendingCommand.current === 'connect' || colabStateRef.current === 'connecting';
    const command = ++runtimeCommand.current;
    ++statusRevision.current;
    pendingCommand.current = 'disconnect';
    if (cancelling) setCancellingConnection(true);
    pendingAutoDeployRef.current = null;
    if (!options?.keepPreparing) setPreparingEnv(false);
    setDownloadProgress(null);
    if (backendMode === 'live') {
      try {
        const attempt = liveConnect.current;
        if (attempt) {
          // WS is primary; if unavailable, short sidecar-only reads detect acceptance.
          // Never guess that an early 'disconnected' means the queued connect was cancelled.
          let probing = false;
          const controller = new AbortController();
          const probe = async () => {
            if (probing || controller.signal.aborted) return;
            probing = true;
            try {
              const snapshot = await apiClient.getColabStatus(controller.signal);
              if (liveConnect.current === attempt) observeConnect(snapshot);
            } catch { /* Still wait for WS or the original POST, even if this read failed. */ }
            finally { probing = false; }
          };
          const timer = window.setInterval(() => void probe(), 500);
          try { void probe(); await attempt.accepted; }
          finally { window.clearInterval(timer); controller.abort(); }
          if (command !== runtimeCommand.current) return false;
        }
        const wasConnected = colabStateRef.current === 'connected';
        const status = await apiClient.disconnectColab();
        if (command !== runtimeCommand.current) return false;
        ++statusRevision.current;
        colabStateRef.current = status.state;
        setColab(status);
        if (status.state !== 'disconnected') return false;
        cardAcquiredRef.current = false;
        setConnectionFailure('');
        if (!options?.silent) {
          if (wasConnected) showToast('info', '已断开并释放云端 GPU 实例');
          else showToast('info', '本次连接已清理。下次申请前会自动核对云端实例和费率。');
        }
        return true;
      } catch (err) {
        if (command !== runtimeCommand.current) return false;
        void readRuntimeStatus().catch(() => {});
        if (!options?.silent) {
          showToast('danger', `释放实例失败：${safeServiceMessage(err)}`);
        }
        return false;
      } finally {
        if (command === runtimeCommand.current) {
          pendingCommand.current = null;
          setCancellingConnection(false);
        }
      }
    }
    setCancellingConnection(false);
    pendingCommand.current = null;
    colabStateRef.current = 'disconnected';
    setColab((prev) => ({
      ...prev,
      state: 'disconnected',
      vramUsedGb: 0,
      ramUsedGb: 0,
      cuBurnRatePerHour: 0,
      idleRemainingSeconds: 0,
      tunnelPort: undefined
    }));
    appendLog('INFO', 'colab_runtime', '用户主动断开并释放 Colab GPU 实例，停止 CU 计费');
    if (!options?.silent) {
      showToast('info', '已断开并释放云端 GPU 实例');
    }
    return true;
  };

  const safeServiceMessage = (error: unknown) => {
    const msg = error instanceof Error ? error.message : '';
    if (!msg || msg === 'Failed to fetch' || msg.includes('NetworkError')) return '本地服务未响应。请先在设置中检查后端连接。';
    return msg.replace(/https?:\/\/\S+/gi,'[地址已隐藏]')
      .replace(/(?:Bearer\s+|(?:code|token|password|secret)\s*[:=]\s*)[^\s,]+/gi,'[凭据已隐藏]')
      .replace(/[^\s@]+@[^\s@]+\.[^\s@]+/g,'[邮箱已隐藏]').slice(0, 400);
  };
  const authMessage = (error: unknown) => {
    const msg = safeServiceMessage(error);
    if (/^HTTP \d{3}$/.test(msg)) return `授权请求未完成（${msg}），请检查后端连接、Google Cloud CLI 或 OAuth 配置。`;
    if (msg.toLowerCase().includes('abort')) return '已停止等待授权；请关闭未完成的 Google 授权页。';
    return msg;
  };
  const notifyAuth = (tone: 'ok'|'info'|'warn'|'danger', message: string) => {
    setAuthNotice(message); showToast(tone,message);
    appendLog(tone === 'danger' ? 'ERROR' : tone === 'warn' ? 'WARN' : 'INFO','auth',message);
  };
  const runAuth = async (mode: 'login'|'logout'|'switch', method: AuthMethod = 'auto') => {
    if (authAttempt.current) return;
    setAccountOpen(true);
    if (backendMode === 'mock') {
      setAuth({authenticated:mode !== 'logout', ...(mode !== 'logout' ? {email:'creator.demo@gmail.com'} : {}), driveMounted:false});
      notifyAuth('info',mode === 'logout' ? '已退出演示账号。' : '已模拟绑定；没有进行真实 Google 授权。'); return;
    }
    const op = new AbortController();
    const epoch = ++authEpoch.current;
    authAttempt.current = op;
    let timedOut = false;
    const timer = window.setTimeout(() => { timedOut = true; op.abort(); }, 5 * 60_000);
    try {
      if (mode !== 'login') {
        setAuthBusy('logout'); setAuthNotice('正在断开当前账号…');
        await apiClient.logout(op.signal);
        if (authAttempt.current !== op) return;
        setAuth(prev => ({...prev,authenticated:false, email:undefined,authMethod:undefined,driveMounted:false}));
        // Logout releases the instance on supported controllers; do not invent an outcome.
        void readRuntimeStatus().catch(()=>{});
        if (mode === 'logout') { notifyAuth('ok','已登出当前 Google 账号。'); return; }
      }
      setAuthBusy('login');
      const restoring = mode === 'login' && method === 'auto' && !auth.authenticated && Boolean(auth.email);
      setAuthNotice(restoring ? '正在验证系统凭据库中的账号并恢复会话…' : /Android/i.test(navigator.userAgent) ? '正在请求 Google 授权。请在系统账号选择器中选择账号并同意。' : '正在请求 Google 授权。请在系统浏览器中选择账号并完成同意，然后返回这里。');
      appendLog('INFO','auth',restoring ? '正在确认已保存的 Google 账号。' : '已发起 Google 登录，等待授权。');
      const res = await apiClient.login(method, op.signal);
      if (authAttempt.current !== op) return;
      setAuth(res);
      if (!res.authenticated) throw new Error('Google 尚未确认授权，未绑定账号。');
      notifyAuth('ok','Google 邮箱绑定成功。');
    } catch (err) {
      if (authAttempt.current !== op) return;
      notifyAuth('danger',timedOut ? '等待 Google 授权超时。请关闭旧授权页、确认网络，再重新绑定。' : authMessage(err));
      // Reconcile instead of inferring auth status from a rejected request.
      void apiClient.getAuthStatus().then(result => { if (epoch === authEpoch.current && !authAttempt.current) setAuth(result); }).catch(()=>{});
    } finally {
      window.clearTimeout(timer);
      if (authAttempt.current === op) { authAttempt.current=null; setAuthBusy(null); }
    }
  };
  const refreshAuthStatus = async (): Promise<AuthStatus | null> => {
    if (backendMode === 'mock') {
      showToast('info', '当前为演示模式，无需检测本机 Google Cloud CLI。');
      return auth;
    }
    const epoch = authEpoch.current;
    try {
      const res = await apiClient.getAuthStatus();
      if (authAttempt.current || authEpoch.current !== epoch) return null;
      setAuth(res);
      if (res.authenticated) {
        // A manual refresh also works when the auth boolean hasn't changed.
        void readRuntimeStatus().catch(() => {});
        notifyAuth('ok', '当前 Google 账号已绑定，正在同步 CU。');
      } else if (res.email) {
        notifyAuth('info', '检测到已保存的账号，点「确认绑定」即可重新验证。');
      } else if (res.adcAvailable) {
        notifyAuth('ok', '已检测到官方 Google Cloud CLI！现在可直接点击「开始绑定」。');
      } else {
        notifyAuth('warn', '暂未检测到 Google Cloud CLI，请先完成第 1 步安装，或在下方切换高级客户端。');
      }
      return res;
    } catch (err) {
      notifyAuth('danger', authMessage(err));
      return null;
    }
  };
  const cancelLogin = async () => {
    const pending = authAttempt.current;
    if (!pending || authBusy !== 'login') return;
    setAuthBusy('cancel');
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 8000);
    try {
      const result = await apiClient.cancelLogin(controller.signal);
      if (authAttempt.current !== pending) return;
      authAttempt.current=null; pending.abort();
      setAuthBusy(null); setAuth(result);
      notifyAuth(result.authenticated ? 'info':'warn',result.authenticated ? '授权已完成；如需移除请登出。' : '已取消本次绑定，可以关闭 Google 授权页。');
    } catch (err) {
      if (authAttempt.current !== pending) return;
      setAuthBusy('login');
      notifyAuth('warn',err instanceof ApiError && [404,405].includes(err.status)
        ? '当前后端不支持立即取消。请在 Google 页面拒绝授权，或关闭它并等待超时。'
        : `取消尚未确认：${authMessage(err)}`);
    } finally { window.clearTimeout(timer); }
  };
  const saveProxy = async (value: string) => {
    const trimmed = value.trim();
    let url = '';
    if (trimmed) {
      let parsed: URL;
      try { parsed = new URL(trimmed); } catch { throw new Error('请输入完整的 http:// 或 https:// 代理地址。'); }
      if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.hostname || parsed.username || parsed.password ||
          parsed.search || parsed.hash || parsed.pathname !== '/' || /[\s?#@]/.test(trimmed)) {
        throw new Error('代理仅支持 HTTP(S) 主机及端口，请移除账号、密码、路径和参数。');
      }
      url = parsed.origin;
    }
    if (backendMode === 'live') {
      const result = await apiClient.patchConfig({networkProxyUrl:url});
      setConfig(result);
    } else setConfig(prev => ({...prev, networkProxyUrl:url}));
    showToast('ok',backendMode === 'mock' ? '已保存演示网络设置。' : url ? '已保存出站代理地址。' : '已恢复跟随系统代理。');
  };

  const importWorkflow = async (file: File) => {
    try {
      if (file.size > 1024 * 1024) throw new Error('工作流不能超过 1 MiB。');
      const graph: unknown = JSON.parse(await file.text());
      const result = await apiClient.importWorkflow(activeModel.id, activeVariant.id, graph);
      const list = await apiClient.getModels();
      setModels(list.models.map(m => m.manifest));
      setActiveTaskIdState(result.taskId);
      showToast('ok', '已保存为当前变体的自定义任务。部署前会按清单核对权重。');
      if (colab.state === 'connected') {
        const report = await verifyVariant(activeModel.id, activeVariant.id);
        if (!report.passed) setVerifyDrawerTarget({modelId:activeModel.id, variantId:activeVariant.id});
      }
    } catch (err) {
      showToast('danger', err instanceof SyntaxError ? '文件不是有效的 JSON。' : (err as Error).message);
    }
  };

  const verifyVariant = async (modelId: string, variantId: string): Promise<VerifyReport> => {
    setVerifyingTarget({ modelId, variantId });
    try {
      if (backendMode === 'live') {
        const report = await apiClient.verifyModel(modelId, variantId);
        setVerifyMap((prev) => ({
          ...prev,
          [modelId]: { ...(prev[modelId] ?? {}), [variantId]: report }
        }));
        return report;
      }
      const existing = verifyMap[modelId]?.[variantId];
      const refreshed: VerifyReport = { ...existing, checkedAt: new Date().toISOString() };
      setVerifyMap((prev) => ({
        ...prev,
        [modelId]: { ...(prev[modelId] ?? {}), [variantId]: refreshed }
      }));
      appendLog(
        refreshed.passed ? 'INFO' : 'WARN',
        'weight_verifier',
        `校验 ${modelId} (${variantId}): ${refreshed.verifiedCount}/${refreshed.totalCount} 通过`
      );
      return refreshed;
    } finally {
      setVerifyingTarget((prev) =>
        prev?.modelId === modelId && prev?.variantId === variantId ? null : prev
      );
    }
  };

  const switchLock = useRef(false);
  const deployLock = useRef(false);
  const sourceFor = (id:string) => easySource === 'hf' && models.find(m=>m.id===id)?.tasks.some(t=>t.outputType==='image'||t.outputType==='video') ? 'hf' : 'drive';
  const switchModel = async (modelId: string, variantId: string): Promise<boolean> => {
    if (cloudBusy || switchLock.current || deployLock.current || preparingEnv || pipeline.overallStatus === 'running') {
      showToast('info', '当前操作尚未完成，请等待部署结束再切换。');
      return false;
    }
    const model = models.find((m) => m.id === modelId);
    const variant = model?.variants.find((v) => v.id === variantId);
    if (!model || !variant) return false;

    // 当云端尚未加载任何模型时，允许先在工作台切换目标配方以便后续连卡或校验；
    // 只有已在显存加载旧模型时才执行热切换阻断与显存卸载。
    const hasActiveLoadedModel =
      backendMode === 'mock' || (colab.state === 'connected' && Boolean(colab.activeModelId));
    if (!hasActiveLoadedModel) {
      setActiveModelId(modelId);
      setActiveVariantId(variantId);
      const nextTaskId = model.tasks[0].id;
      setActiveTaskIdState(nextTaskId);
      updateConfig({ defaultModelId: modelId, defaultVariantId: variantId });
      setLanguage('');
      setNavPage('studio');
      showToast('info', `已选中 ${model.name} (${variant.quantization})，请在左下角一键连卡并配齐环境`);
      return true;
    }

    const targetReport = verifyMap[modelId]?.[variantId];
    if (backendMode === 'mock' && !targetReport?.passed) {
      appendLog(
        'ERROR',
        'manifest_gate',
        `拒绝切换到 ${modelId}/${variantId}：存在缺失或未完成权重 (${targetReport?.verifiedCount ?? 0}/${targetReport?.totalCount ?? 0})`
      );
      showToast('danger', '该模型权重未通过完整性校验，请先在清单抽屉补齐文件');
      setVerifyDrawerTarget({ modelId, variantId });
      return false;
    }

    switchLock.current = true;
    setSwitchingModel(true);
    if (backendMode === 'live') {
      try {
        await apiClient.switchModel(modelId, variantId, sourceFor(modelId));
      } catch (err) {
        if (err instanceof ApiError && err.verifyReport) {
          setVerifyMap((prev) => ({
            ...prev,
            [modelId]: { ...(prev[modelId] ?? {}), [variantId]: err.verifyReport! }
          }));
          setVerifyDrawerTarget({ modelId, variantId });
        }
        void readRuntimeStatus().catch(() => {});
        switchLock.current = false;
        setSwitchingModel(false);
        showToast('danger', `切换模型被阻断：${(err as Error).message}`);
        return false;
      }
    }

    appendLog('INFO', 'inference_engine', `正在卸载当前模型显存并热切换至 ${model.name} (${variant.quantization})...`);
    if (backendMode === 'mock') {
      setColab((prev) => ({ ...prev, vramUsedGb: prev.state === 'connected' ? 2.1 : 0 }));
      await new Promise((r) => setTimeout(r, 650));
    }

    setActiveModelId(modelId);
    setActiveVariantId(variantId);
    const nextTaskId = model.tasks[0].id;
    setActiveTaskIdState(nextTaskId);
    updateConfig({ defaultModelId: modelId, defaultVariantId: variantId });

    if (backendMode === 'mock') setColab((prev) => ({
      ...prev,
      activeModelId: modelId,
      activeVariantId: variantId,
      idleRemainingSeconds: config.idleTimeoutMinutes * 60,
      vramUsedGb:
        prev.state === 'connected'
          ? Number(Math.min(prev.vramTotalGb - 2, Math.max(5.2, variant.minVramGb * 0.94)).toFixed(1))
          : 0
    }));

    switchLock.current = false;
    setSwitchingModel(false);
    setLanguage('');
    setNavPage('studio');
    appendLog('INFO', 'inference_engine', `模型已切换为 ${model.name} (${variant.quantization}) · 配方 ${model.recipeVersion}`);
    showToast('ok', `已一键切换至 ${model.name} (${variant.quantization})`);
    return true;
  };

  function storeVerifyReport(report: VerifyReport) {
    setVerifyMap(prev => ({
      ...prev, [report.modelId]: { ...prev[report.modelId], [report.variantId]: report }
    }));
  }

  // Live results are authoritative: never fabricate Drive/filesystem changes on failure.
  const uninstall = async (modelId: string, request: UninstallRequest) => {
    const {variantId, scope, cleanResidualsOnly} = request;
    if (backendMode === 'live') {
      const result = await apiClient.uninstallModel(modelId, request);
      if (scope !== 'local') storeVerifyReport(result.verifyReport);
      setColab(result.colabStatus);
      showToast('ok', `已删除 ${result.deletedFiles} 个文件，释放 ${formatBytes(result.freedBytes)}`);
      return;
    }
    const busy = downloadProgress?.active && downloadProgress.modelId === modelId && downloadProgress.variantId === variantId;
    if (busy || (colab.state === 'connected' && colab.activeModelId === modelId && colab.activeVariantId === variantId)) {
      throw new Error('该版本正在下载或运行。请等下载结束，或先切换模型、释放实例。');
    }
    const old = verifyMap[modelId]?.[variantId];
    if (scope !== 'local' && old) {
      const files = old.files.map(file => {
        if (cleanResidualsOnly && !file.hasPartFile && file.status !== 'partial_residual') return file;
        if (cleanResidualsOnly && file.status !== 'partial_residual') return {...file, hasPartFile: false};
        return {...file, actualBytes: 0, hasPartFile: false, status: 'missing' as const};
      });
      const verifiedCount = files.filter(f => f.status === 'verified').length;
      const passed = verifiedCount > 0 && verifiedCount === files.length;
      const missingBytes = files.reduce((n, f) => n + (f.status === 'verified' ? 0 : Math.max(0, f.expectedBytes - f.actualBytes)), 0);
      storeVerifyReport({...old, files, verifiedCount, passed, missingBytes, checkedAt: new Date().toISOString(),
        blockReason: passed ? undefined : '仍有权重未通过完整性校验。'});
      const delta = old.files.reduce((n,f,i) => n + f.actualBytes - files[i].actualBytes, 0);
      setColab(prev => ({...prev, driveUsedGb: Math.max(0, prev.driveUsedGb - delta / 1024 ** 3)}));
    }
    showToast('info', '演示完成；没有访问或删除设备与 Drive 上的文件。');
  };

  const maintainConfig = async (action: MaintenanceAction) => {
    let result: MaintenanceResult | undefined;
    if (backendMode === 'live') result = await apiClient.maintainConfig(action);
    if (action === 'reset_config') {
      const restored = result?.config ?? {...DEFAULT_CONFIG, localOutputDir: config.localOutputDir};
      setConfig(restored);
      setWeightStorageTarget('cloud_drive');
      // Keep privacy masking, connection mode/URL and the currently loaded model intact.
      showToast('ok', '已重置配置，保留原成品目录、隐私开关与连接设置。');
    } else {
      if (backendMode === 'live') {
        if (isNative) {
          // The controller rejects maintenance during active jobs; only clear staged originals once it accepted.
          const {invoke} = await import('@tauri-apps/api/core');
          try {await invoke('clear_staged_inputs');}
          catch {throw new Error('后端运行缓存已清理，但本次素材暂存未确认清除。');}
        }
        // Pull actual post-clear logs; a controller may keep its in-memory history.
        try { setLogs((await apiClient.getLogs()).entries.slice().reverse()); } catch { /* best effort */ }
      } else setLogs([]);
      showToast('ok', result
        ? `已清理 ${result.deletedFiles} 个缓存文件，释放 ${formatBytes(result.freedBytes)}`
        : '已清理演示日志；未删除设备文件。');
    }
  };

  const startDownload = async (modelId: string, variantId: string, onlyMissing: boolean) => {
    if (requireBinding('下载模型权重')) return;
    if (backendMode === 'live') {
      if (colab.state === 'error') {
        if (cardAcquiredRef.current) {
          showToast('warn', '请先核对已分配实例并手动释放，下载操作不会自动换卡。');
          return;
        }
        const resetOk = await disconnectColab();
        if (!resetOk) return;
      }
      if (colab.state !== 'connected') {
        const connected = await connectColab();
        if (!connected) return;
      }
      try {
        if (onlyMissing) {
          await apiClient.resumeMissing(modelId, variantId, weightStorageTarget === 'local_and_drive');
        } else {
          await apiClient.downloadModel(modelId, variantId, weightStorageTarget === 'local_and_drive');
        }
        showToast('info', '已触发云端直下到 Google Drive，进度由后端推送');
      } catch (err) {
        pendingAutoDeployRef.current = null;
        setPreparingEnv(false);
        showToast('danger', `启动下载失败：${(err as Error).message}`);
      }
      return;
    }

    const model = models.find((m) => m.id === modelId)!;
    const variant = model.variants.find((v) => v.id === variantId)!;
    const report = verifyMap[modelId]?.[variantId];
    const targetFiles = onlyMissing
      ? report.files.filter((f) => f.status !== 'verified').map((f) => f.filename)
      : variant.files.map((f) => f.filename);

    if (targetFiles.length === 0) {
      showToast('ok', '所有权重文件均已校验通过，无需重复下载');
      return;
    }

    appendLog(
      'INFO',
      'downloader',
      `${onlyMissing ? '仅断点续传缺失文件' : '启动云端直下到 Drive'}: ${model.name} (${variant.id}) · 共 ${targetFiles.length} 个文件`
    );

    for (let i = 0; i < targetFiles.length; i++) {
      const filename = targetFiles[i];
      for (const pct of [22, 56, 88, 100]) {
        const overall = Math.round(((i + pct / 100) / targetFiles.length) * 100);
        setDownloadProgress({
          active: true,
          modelId,
          variantId,
          currentFile: filename,
          filePercent: pct,
          overallPercent: overall,
          speedMbps: Number((285 + Math.random() * 140).toFixed(1)),
          etaSeconds: Math.max(0, (targetFiles.length - i) * 3 - Math.floor(pct / 35))
        });
        await new Promise((r) => setTimeout(r, 240));
      }
      appendLog('INFO', 'downloader', `文件 ${filename} 写入 Drive 并完成原子重命名`);
    }

    setDownloadProgress(null);
    const verifiedReport = buildVerifyReport(modelId, variant, 'all_verified');
    setVerifyMap((prev) => ({
      ...prev,
      [modelId]: { ...(prev[modelId] ?? {}), [variantId]: verifiedReport }
    }));
    setColab((prev) => ({ ...prev, driveUsedGb: Number((prev.driveUsedGb + 6.4).toFixed(1)) }));
    appendLog(
      'INFO',
      'weight_verifier',
      `${model.name} (${variant.id}) 自动进入 VERIFYING：${verifiedReport.totalCount}/${verifiedReport.totalCount} 文件字节 100% 通过`
    );
    showToast('ok', `${model.name} (${variant.quantization}) 权重已补齐并通过强校验，可一键部署`);
  };

  // 仅在尚未抢到卡且明确为缺卡/配额 时允许顺延备选卡；一旦抢到卡或已进入挂载/SSH 阶段绝不换卡。
  const isFallbackableCardError = (info: { status?: number; message: string } | null) => {
    if (!info || cardAcquiredRef.current || /已拿到|已收到实例|实例已释放|未确认释放/.test(info.message)) return false;
    if (info.status === 401 || info.status === 403) return false;
    if (
      /OpenSSH|SSH|主机密钥|回环|Drive|内核|远端任务超时|未获授权|DENYLISTED|PERMISSION_DENIED|拒绝并发|TOO_MANY_ASSIGNMENTS|CONCURRENT|账号已有|没有可用 Colab 计算单元|已有或尚待核对|未确认释放/i.test(
        info.message
      )
    ) {
      return false;
    }
    if (/尚未确认|分配结果不明|尚待核对|暂未确认/.test(info.message)) return false;
    return /当前不可用|可用资格列表不包含|拒绝本次配额|GPU_UNAVAILABLE|ACCELERATOR_UNAVAILABLE|NO_CAPACITY|OUT_OF_CAPACITY|INSUFFICIENT_CAPACITY|QUOTA_DENIED_REQUESTED_VARIANTS/i.test(
      info.message
    );
  };

  const clearErrorWithGrace = async (explicitRetry = false): Promise<boolean> => {
    for (let attempt = 0; attempt < 3; attempt++) {
      if (userCancelledRef.current || (cardAcquiredRef.current && !explicitRetry)) return false;
      const ok = await disconnectColab({ silent: attempt < 2, keepPreparing: true, internal: true });
      if (ok) return true;
      if (attempt < 2) {
        setConnectionProgress('正在核对上一轮连接，6 秒后再次检查。尚未申请新卡。');
        await new Promise((r) => setTimeout(r, 6500));
      }
    }
    return false;
  };

  const connectWithAutoRecovery = async (overrideTier?: GpuTier): Promise<boolean> => {
    autoRecoveringRef.current = true;
    userCancelledRef.current = false;
    try {
      let currentState = colabStateRef.current;
      if (currentState === 'error') {
        setConnectionProgress('正在安全核对上次会话并重新发起连卡…');
        // 用户主动重试可以清理本次失败的申请。自动顺延仍严格禁止在拿到卡后触发。
        const cleared = await clearErrorWithGrace(true);
        if (!cleared || userCancelledRef.current) return false;
        currentState = 'disconnected';
      }
      if (currentState === 'connected') return true;

      const targetTier = overrideTier ?? preferredTier.current;
      const queue = autoFallbackGpuRef.current && targetTier !== 'T4'
        ? buildFallbackGpuQueue(targetTier, activeVariantMinVramRef.current)
        : [(targetTier === 'AUTO' ? 'L4' : targetTier) as ConcreteGpuTier];
      const primary = queue[0];
      const hasFallbacks = autoFallbackGpuRef.current && queue.length > 1;

      if (overrideTier && overrideTier !== 'AUTO') {
        updateConfig({ preferredGpuTier: overrideTier });
      }

      const firstOk = await connectColab(primary, { silentError: true });
      if (firstOk) return true;
      if (userCancelledRef.current) return false;

      let errInfo = lastConnectErrorRef.current;
      // Transient errors have already been reconciled with the original nbh.
      if (hasFallbacks && isFallbackableCardError(errInfo)) {
        const primaryLabel = GPU_TIER_SPECS[primary].shortName;
        for (const fallbackTier of queue.slice(1)) {
          if (userCancelledRef.current) return false;
          const cleared = await clearErrorWithGrace();
          if (!cleared || userCancelledRef.current) return false;

          const fbSpec = GPU_TIER_SPECS[fallbackTier];
          showToast(
            'info',
            `${primaryLabel} 暂不可用，正在自动顺延尝试 ${fbSpec.shortName}（${fbSpec.cuPerHour} CU/h）…`
          );
          setConnectionProgress(
            `${primaryLabel} 暂不可用，正在按设置尝试 ${fbSpec.shortName}…`
          );
          appendLog(
            'INFO',
            'colab_runtime',
            `${primaryLabel} 分配受阻，按模型最低显存要求自动顺延尝试 ${fbSpec.label}`
          );

          const fbOk = await connectColab(fallbackTier, { silentError: true });
          if (fbOk) {
            updateConfig({ preferredGpuTier: fallbackTier });
            showToast('ok', `已自动顺延并成功连接 ${fbSpec.shortName}`);
            return true;
          }
          if (userCancelledRef.current) return false;
          errInfo = lastConnectErrorRef.current;
          if (!isFallbackableCardError(errInfo)) break;
        }
      }

      if (errInfo && !userCancelledRef.current) {
        showToast('danger', `连接 Colab 失败：${errInfo.message}`);
      }
      return false;
    } finally {
      autoRecoveringRef.current = false;
    }
  };

  const replaceIdleGpu = async (tier: ConcreteGpuTier) => {
    if (backendMode !== 'live' || colabStateRef.current !== 'connected' || pendingCommand.current ||
        tier === colab.gpuTier || switchLock.current || deployLock.current || preparingEnv) return;
    switchLock.current = true;
    setPreparingEnv(true);
    try {
      const [session, tasks, deploy] = await Promise.all([
        apiClient.getColabStatus(), apiClient.getJobs(), apiClient.getDeployStatus()
      ]);
      if (session.state !== 'connected' || session.gpuTier !== colab.gpuTier ||
          pendingCommand.current || deploy.overallStatus === 'running' || downloadProgress || verifyingTarget ||
          tasks.queue.pending.length || tasks.queue.releasing || tasks.queue.recovery ||
          tasks.jobs.some(j => ['queued', 'running', 'downloading_result'].includes(j.status))) {
        showToast('warn', '会话已变化或还有任务，已停止换卡。');
        return;
      }
      // 仅响应用户明确确认的换卡。释放失败或状态不明时，绝不继续申请。
      if (!await disconnectColab({internal:true, keepPreparing:true})) return;
      selectGpuTier(tier);
      await connectColab(tier);
    } catch (err) {
      showToast('danger', '换卡已停止，' + safeServiceMessage(err));
    } finally {
      switchLock.current = false;
      setPreparingEnv(false);
    }
  };

  const retryConnectColab = async (tier?: GpuTier, onlyConnect = false): Promise<void> => {
    if (!onlyConnect && hasBuiltinWorkflow(activeModel.id)) {
      return autoConnectAndPrepare(activeModel.id, activeVariant.id, tier);
    }
    if (requireBinding('重新连接算力')) return;
    setPreparingEnv(true);
    try {
      await connectWithAutoRecovery(tier);
    } finally {
      setPreparingEnv(false);
    }
  };

  const autoConnectAndPrepare = async (modelId: string, variantId: string, tier?: GpuTier) => {
    if (requireBinding('一键连卡并配齐环境') || preparingEnv || deployLock.current || switchLock.current ||
        pendingAutoDeployRef.current || pipeline.overallStatus === 'running') return;
    deployLock.current = backendMode === 'live';
    setPreparingEnv(true);
    try {
      const connected = await connectWithAutoRecovery(tier);
      if (!connected) return;

      if (backendMode === 'live') {
        setVerifyingTarget({ modelId, variantId });
        try {
          await apiClient.startDeploy(modelId, variantId, sourceFor(modelId));
          showToast('ok', '权重校验 100% 通过，正在创作台安装依赖并拉起推理引擎');
        } catch (err) {
          if (sourceFor(modelId) === 'drive' && err instanceof ApiError && err.status === 409 && err.verifyReport) {
            storeVerifyReport(err.verifyReport);
            pendingAutoDeployRef.current = { modelId, variantId };
            await apiClient.resumeMissing(modelId, variantId, weightStorageTarget === 'local_and_drive');
            showToast('info', '已连卡并启动云端补齐缺失权重，字节校验通过后将自动部署环境');
            return;
          }
          throw err;
        } finally {
          setVerifyingTarget((prev) =>
            prev?.modelId === modelId && prev?.variantId === variantId ? null : prev
          );
          setVerifyProgressNote('');
        }
        return;
      }

      const currentReport = verifyMap[modelId]?.[variantId];
      if (!currentReport?.passed) {
        await startDownload(modelId, variantId, Boolean(currentReport && currentReport.verifiedCount > 0));
      }
      await startDeploy(modelId, variantId, false);
    } catch (err) {
      pendingAutoDeployRef.current = null;
      showToast('danger', `一键连卡配环境失败：${(err as Error).message}`);
    } finally {
      deployLock.current = false;
      if (!pendingAutoDeployRef.current) {
        setPreparingEnv(false);
      }
    }
  };

  const startDeploy = async (modelId: string, variantId: string, simulateBroken = false) => {
    if (backendMode === 'live' && simulateBroken) {
      showToast('info','校验演示仅限内置演示模式。'); return;
    }
    if (backendMode === 'live') {
      if (requireBinding('部署模型') || deployLock.current || switchLock.current || pipeline.overallStatus === 'running') return;
      deployLock.current = true;
      try {
        await apiClient.startDeploy(modelId, variantId);
        showToast('info', '正在安装锁定环境并拉起远端推理引擎…');
      } catch (err) {
        if (err instanceof ApiError && err.verifyReport) {
          setVerifyMap((prev) => ({
            ...prev,
            [modelId]: { ...(prev[modelId] ?? {}), [variantId]: err.verifyReport! }
          }));
          setVerifyDrawerTarget({ modelId, variantId });
        }
        showToast('danger', `部署被阻断：${(err as Error).message}`);
      } finally { deployLock.current = false; }
      return;
    }

    const model = models.find((m) => m.id === modelId)!;
    const variant = model.variants.find((v) => v.id === variantId)!;
    const report = simulateBroken
      ? buildVerifyReport(modelId, variant, 'partial_broken')
      : verifyMap[modelId]?.[variantId];

    if (simulateBroken) {
      setVerifyMap((prev) => ({
        ...prev,
        [modelId]: { ...(prev[modelId] ?? {}), [variantId]: report }
      }));
    }

    setNavPage('deploy');
    setPipeline({
      overallStatus: 'running',
      targetModelId: modelId,
      targetVariantId: variantId,
      stages: [
        { id: 'auth', label: 'Google 账号鉴权', status: 'running', message: '核验 OAuth2 令牌...' },
        { id: 'instance', label: 'Colab 实例申请', status: 'pending' },
        { id: 'drive', label: 'Drive 权重挂载', status: 'pending' },
        { id: 'verify', label: '权重清单强校验', status: 'pending' },
        { id: 'deploy', label: '锁版本环境部署', status: 'pending' },
        { id: 'tunnel', label: '本地 SSH 隧道就绪', status: 'pending' }
      ]
    });

    const updateStage = (
      id: PipelineStage['id'],
      patch: Partial<PipelineStage>,
      overall?: PipelineState['overallStatus']
    ) => {
      setPipeline((prev) => ({
        ...prev,
        overallStatus: overall ?? prev.overallStatus,
        stages: prev.stages.map((s) => (s.id === id ? { ...s, ...patch } : s))
      }));
    };

    await new Promise((r) => setTimeout(r, 320));
    updateStage('auth', { status: 'done', message: 'OAuth2 令牌有效', durationMs: 280 });
    updateStage('instance', { status: 'running', message: `连接 ${colab.gpuName ?? 'A100 40GB'}...` });

    await new Promise((r) => setTimeout(r, 420));
    updateStage('instance', { status: 'done', message: 'GPU 运行时在线', durationMs: 3650 });
    updateStage('drive', { status: 'running', message: `挂载 ${config.driveModelsRoot}...` });

    await new Promise((r) => setTimeout(r, 360));
    updateStage('drive', { status: 'done', message: 'Drive 文件系统已挂载', durationMs: 740 });
    updateStage('verify', { status: 'running', message: '逐文件核对字节大小与 .part 残留...' });

    await new Promise((r) => setTimeout(r, 480));
    if (!report?.passed) {
      updateStage(
        'verify',
        {
          status: 'blocked',
          message: `拦截！仅 ${report.verifiedCount}/${report.totalCount} 通过，禁止带病部署`
        },
        'blocked'
      );
      appendLog(
        'ERROR',
        'manifest_gate',
        `部署已在第 4 步被 Manifest Gate 强行阻断：${report.blockReason}`
      );
      showToast('danger', '检测到权重不完整或残留 .part 文件，部署已被强行阻断');
      return;
    }

    updateStage('verify', {
      status: 'done',
      message: `${report.verifiedCount}/${report.totalCount} 文件字节 100% 校验通过`,
      durationMs: 520
    });
    updateStage('deploy', {
      status: 'running',
      message: `锁定 checkout ${model.pinnedEnv.engineCommit.slice(0, 8)}...`
    });

    await new Promise((r) => setTimeout(r, 620));
    updateStage('deploy', {
      status: 'done',
      message: `配方 ${model.recipeVersion} 环境部署完成`,
      durationMs: 9800
    });
    updateStage('tunnel', { status: 'running', message: '建立 SSH -L 127.0.0.1:8188 本地端口转发...' });

    await new Promise((r) => setTimeout(r, 360));
    updateStage(
      'tunnel',
      { status: 'done', message: '本地隧道已就绪 (无公开隧道)', durationMs: 410 },
      'ready'
    );

    await switchModel(modelId, variantId);
  };

  const applyGpuPreset = () => {
    const task = activeModel.tasks.find((t) => t.id === activeTaskId) ?? activeModel.tasks[0];
    const tier = (colab.gpuTier === 'AUTO' ? 'A100_40G' : colab.gpuTier) as ConcreteGpuTier;
    const preset = task.gpuPresets[tier];
    if (!preset) {
      showToast('info', `当前模型对 ${GPU_TIER_SPECS[tier].shortName} 无须额外缩放参数`);
      return;
    }
    setDraftParams((prev) => ({ ...prev, ...preset }));
    appendLog('INFO', 'studio', `已为 ${GPU_TIER_SPECS[tier].shortName} 匹配防 OOM 安全参数预设`);
    showToast('ok', `已一键匹配 ${GPU_TIER_SPECS[tier].shortName} 安全参数预设`);
  };

  const stitch = async (batch: string) => {
    try {
      setGallery((await apiClient.stitch(batch)).items);
      showToast('ok', '已按每段最新版本生成合片');
    } catch (e) { showToast('warn', (e as Error).message); }
  };
  const redraw = async (item: GalleryItem) => {
    try {
      await apiClient.createJob({modelId:item.modelId, variantId:item.variantId, taskId:item.taskId,
        params:{}, redrawId:item.id, backupToDrive:config.backupToDrive});
      showToast('ok', '已单独加入重抽队列');
      await refreshJobs();
    } catch (e) { showToast('warn', (e as Error).message); }
  };

  const submitJob = async (count = 1, overrides?: GenerationJob["params"], shots?: Shot[]) => {
    if (colab.state !== 'connected') {
      showToast('warn', '请先在左侧栏连接一个 Colab GPU 实例');
      return;
    }
    const report = verifyMap[activeModel.id]?.[activeVariant.id];
    const selected = sourceFor(activeModel.id);
    if (backendMode === 'live' && (colab.activeModelId !== activeModel.id ||
        colab.activeVariantId !== activeVariant.id || (colab.activeSource ?? 'drive') !== selected)) {
      showToast('warn', '请先按所选权重来源加载当前模型');
      return;
    }
    if (selected === 'drive' && !report?.passed) {
      showToast('danger', '当前模型权重尚未全部校验通过，已阻止提交推理');
      setVerifyDrawerTarget({ modelId: activeModel.id, variantId: activeVariant.id });
      return;
    }

    const task = activeModel.tasks.find((t) => t.id === activeTaskId) ?? activeModel.tasks[0];
    if (backendMode === 'live') {
      try {
        await apiClient.createJob({
          count, shots,
          modelId: activeModel.id,
          variantId: activeVariant.id,
          taskId: task.id,
          params: overrides ?? draftParams,
          backupToDrive: config.backupToDrive
        });
        await refreshJobs().catch(() => showToast("warn", "已提交，暂时无法刷新队列。"));
      } catch (err) {
        showToast('danger', `提交生成任务失败：${(err as Error).message}`);
      }
      return;
    }

    const jobId = `job-${Date.now().toString().slice(-6)}`;
    const newJob: GenerationJob = {
      id: jobId,
      modelId: activeModel.id,
      variantId: activeVariant.id,
      taskId: task.id,
      outputType: task.outputType,
      status: 'running',
      progress: 8,
      stepLabel: '加载锁定工作流与潜空间初始化...',
      etaSeconds: 18,
      params: { ...draftParams },
      createdAt: new Date().toISOString()
    };
    setJobs((prev) => [newJob, ...prev]);
    setColab((prev) => ({ ...prev, idleRemainingSeconds: config.idleTimeoutMinutes * 60 }));
    appendLog('INFO', 'inference_engine', `任务 ${jobId} (${activeModel.name} · ${task.label}) 开始执行`);

    const phases = [
      { progress: 32, stepLabel: 'DiT / 主干模型去噪采样中 (Step 8/28)...', etaSeconds: 12 },
      { progress: 68, stepLabel: '高精度采样与细节精修中 (Step 21/28)...', etaSeconds: 6 },
      { progress: 90, stepLabel: 'VAE 解码并封装音视频流...', etaSeconds: 2 }
    ];

    for (const phase of phases) {
      await new Promise((r) => setTimeout(r, 750));
      setJobs((prev) =>
        prev.map((j) => (j.id === jobId && j.status !== 'cancelled' ? { ...j, ...phase } : j))
      );
    }

    await new Promise((r) => setTimeout(r, 550));
    setJobs((prev) =>
      prev.map((j) =>
        j.id === jobId && j.status !== 'cancelled'
          ? {
              ...j,
              status: 'downloading_result',
              progress: 96,
              stepLabel: '正在自动回传成品到本地电脑指定目录...',
              etaSeconds: 1
            }
          : j
      )
    );

    await new Promise((r) => setTimeout(r, 520));
    const ext = task.outputType === 'video' ? 'mp4' : task.outputType === 'image' ? 'png' : 'wav';
    const stamp = new Date().toISOString().replace(/-/g, '').replace(/:/g, '').replace('T', '').slice(0, 12);
    const filename = `${stamp}_${activeModel.id}_${jobId}.${ext}`;
    const localPath = `${config.localOutputDir.replace(/\\+$/, '')}\\${filename}`;
    const drivePath = config.backupToDrive
      ? `MyDrive/BetterColab/outputs/${activeModel.id}/${filename}`
      : undefined;

    setJobs((prev) => {
      const target = prev.find((j) => j.id === jobId);
      if (!target || target.status === 'cancelled') return prev;
      return prev.map((j) =>
        j.id === jobId
          ? {
              ...j,
              status: 'completed',
              progress: 100,
              stepLabel: config.backupToDrive ? '已回传本地并同步备份至 Drive' : '已自动回传保存到本地目录',
              etaSeconds: 0,
              localOutputPath: localPath,
              driveBackupPath: drivePath
            }
          : j
      );
    });

    const gradients = [
      'linear-gradient(135deg, #1D4ED8 0%, #0F172A 55%, #0D9488 100%)',
      'linear-gradient(135deg, #7C3AED 0%, #1E1B4B 60%, #DB2777 100%)',
      'linear-gradient(135deg, #0F766E 0%, #1E293B 55%, #CA8A04 100%)'
    ];
    const galleryItem: GalleryItem = {
      id: `gal-${Date.now().toString().slice(-6)}`,
      modelId: activeModel.id,
      modelName: activeModel.name,
      variantId: activeVariant.id,
      taskId: task.id,
      recipeVersion: activeModel.recipeVersion,
      outputType: task.outputType,
      localPath,
      driveBackedUp: config.backupToDrive,
      driveBackupPath: drivePath,
      accentGradient: gradients[Math.floor(Math.random() * gradients.length)],
      params: { ...draftParams },
      createdAt: new Date().toISOString()
    };

    setGallery((prev) => [galleryItem, ...prev]);
    appendLog(
      'INFO',
      'gallery_manager',
      `成品已自动回传本地: ${localPath}${drivePath ? `（同步备份至 ${drivePath}）` : '（未开启 Drive 备份）'}`
    );
    showToast('ok', `生成完成，成品已自动保存至本地目录`);
  };

  const cancelJob = (jobId: string) => {
    if (backendMode === 'live') {
      void apiClient.cancelJob(jobId).then(refreshJobs).catch(err => showToast("warn", err.message));
      return;
    }
    setJobs((prev) =>
      prev.map((j) =>
        j.id === jobId ? { ...j, status: 'cancelled', stepLabel: '用户已取消任务' } : j
      )
    );
    appendLog('WARN', 'inference_engine', `任务 ${jobId} 已被用户中止`);
  };

  const loadGalleryParamsToStudio = (item: GalleryItem) => {
    setActiveModelId(item.modelId);
    setActiveVariantId(item.variantId);
    setActiveTaskIdState(item.taskId);
    const targetKey = `${item.modelId}::${item.variantId}::${item.taskId}`;
    setDraftsByKey((prev) => ({ ...prev, [targetKey]: { ...item.params } }));
    setLanguage('');
    setNavPage('studio');
    showToast('ok', `已将「${item.modelName}」同款配方与参数载入工作台`);
  };

  return (
    <AppContext.Provider
      value={{
        navPage,
        professional,setProfessional,easySource,setEasySource,effectiveOutput,setEffectiveOutput,
        language, setLanguage, cloudBusy, setCloudBusy, extraDrive, setExtraDrive,
        refreshRuntime: async () => { await readRuntimeStatus(); },
        setNavPage,
        backendMode,
        setBackendMode,
        backendUrl,
        setBackendUrl,
        privacyBlur,
        setPrivacyBlur,
        autoFillExamplePrompt,
        setAutoFillExamplePrompt,
        fillExamplePrompt,
        weightStorageTarget,
        setWeightStorageTarget,
        autoFallbackGpu,
        setAutoFallbackGpu,
        gpuPickerOpen,
        setGpuPickerOpen,
        onboardingOpen,
        setOnboardingOpen,
        settingsOpen,
        setSettingsOpen,
        cleanupTarget, setCleanupTarget, uninstall, maintainConfig,
        verifyDrawerTarget,
        verifyingTarget,
        openVerifyDrawer: (modelId, variantId) => {
          setVerifyDrawerTarget({ modelId, variantId });
          const alreadyVerifying =
            verifyingTarget?.modelId === modelId && verifyingTarget?.variantId === variantId;
          const transferring=downloadProgress?.active && downloadProgress.modelId===modelId && downloadProgress.variantId===variantId;
          if (backendMode === 'live' && colab.state === 'connected' && !alreadyVerifying && !transferring) {
            void verifyVariant(modelId, variantId).catch((err) =>
              showToast('danger', `校验失败：${(err as Error).message}`)
            );
          }
        },
        closeVerifyDrawer: () => setVerifyDrawerTarget(null),
        auth,
        config,
        updateConfig,
        // A dormant runtime reports its last requested card, not the saved next card.
        colab: colab.state === 'connected' || colab.state === 'connecting'
          ? colab : {...colab, gpuTier: config.preferredGpuTier},
        vramHistory,
        models,
        verifyMap,
        activeModel,
        activeVariant,
        activeTaskId,
        setActiveTaskId,
        draftParams,
        setDraftParams,
        mediaPreviews: mediaPreviewsByKey[currentDraftKey] ?? {},
        setMediaPreview,
        clearMediaPreview,
        verifyProgressNote,
        switchingModel,
        pipeline,
        downloadProgress,
        jobs, queue, changeQueue, changeGallery, stitch, redraw,
        gallery,
        logs,
        connectionProgress,
        connectionFailure,
        toast,
        dismissToast: () => setToast(null),
        selectGpuTier,
        connectColab,
        disconnectColab,
        retryConnectColab,
        replaceIdleGpu,
        cancellingConnection,
        preparingEnv,
        autoConnectAndPrepare,
        accountOpen, setAccountOpen, authBusy, authNotice, refreshAuthStatus, saveProxy, cancelLogin,
        loginGoogle: (method, switchFirst) => runAuth(switchFirst ? 'switch' : 'login',method),
        logoutGoogle: () => runAuth('logout'),
        switchModel,
        importWorkflow,
        verifyVariant,
        startDownload,
        startDeploy,
        applyGpuPreset,
        submitJob,
        cancelJob,
        loadGalleryParamsToStudio,
        appendLog
      }}
    >
      {children}
    </AppContext.Provider>
  );
};

export function useApp() {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp 必须在 AppProvider 内部调用');
  return ctx;
}
