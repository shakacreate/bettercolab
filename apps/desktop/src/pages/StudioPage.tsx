import { Director, Storyboard } from '../components/Director';
import type { Shot } from '../types/bettercolab';
import { BatchGrid, BatchSettings, QueuePanel } from '../components/QueuePanel';
import React, { useEffect, useState } from 'react';
import {
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Cpu,
  FolderOpen,
  ImagePlus,
  ListChecks,
  Loader2,
  Moon,
  Play,
  SlidersHorizontal,
  Sparkles,
  Sun,
  Wand2,
  X,
  XCircle
} from 'lucide-react';
import { formatBytes, GPU_TIER_SPECS, getCompatibility, hasBuiltinWorkflow } from '../data/catalog';
import { useApp } from '../store/AppContext';
import type { ConcreteGpuTier, OutputType } from '../types/bettercolab';
import { parseConnectPhase } from '../utils/connectStage';

function formatElapsedSeconds(createdAt?: string, nowMs = Date.now()): string {
  if (!createdAt) return '00:00';
  const started = Date.parse(createdAt);
  if (!Number.isFinite(started)) return '00:00';
  const totalSec = Math.max(0, Math.floor((nowMs - started) / 1000));
  const min = Math.floor(totalSec / 60);
  const sec = totalSec % 60;
  return `${String(min).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
}

const StageMediaPreview: React.FC<{
  localPath?: string;
  outputType: OutputType;
  privacyBlur: boolean;
}> = ({ localPath, outputType, privacyBlur }) => {
  const [src, setSrc] = useState<string>('');
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let active = true;
    setFailed(false);
    setSrc('');
    const tauriWindow = window as unknown as { __TAURI_INTERNALS__?: unknown };
    if (!localPath || privacyBlur || !tauriWindow.__TAURI_INTERNALS__) return;
    void import('@tauri-apps/api/core')
      .then(({ convertFileSrc }) => {
        if (active) setSrc(convertFileSrc(localPath));
      })
      .catch(() => {
        if (active) setFailed(true);
      });
    return () => {
      active = false;
    };
  }, [localPath, privacyBlur]);

  if (!src || failed) return null;
  if (outputType === 'video') {
    return (
      <video
        src={src}
        controls
        playsInline
        preload="metadata"
        onError={() => setFailed(true)}
        className="w-full max-h-[340px] rounded-xl bg-black object-contain"
      />
    );
  }
  if (outputType === 'image') {
    return (
      <img
        src={src}
        alt="生成成品预览"
        onError={() => setFailed(true)}
        className="w-full max-h-[340px] rounded-xl bg-black/25 object-contain"
      />
    );
  }
  return (
    <div className="w-full rounded-xl bg-black/30 p-3">
      <audio src={src} controls onError={() => setFailed(true)} className="w-full" />
    </div>
  );
};

async function openFolderViaTauriOrNotify(path: string, fallbackNotify: () => void) {
  try {
    const tauriWindow = window as unknown as { __TAURI_INTERNALS__?: unknown };
    if (tauriWindow.__TAURI_INTERNALS__) {
      const { invoke } = await import('@tauri-apps/api/core');
      await invoke('open_local_folder', { path });
      return;
    }
  } catch {
    // 浏览器预览模式降级提示
  }
  fallbackNotify();
}

export const StudioPage: React.FC = () => {
  const {
    activeModel,
    activeVariant,
    activeTaskId,
    setActiveTaskId,
    draftParams,
    setDraftParams,
    mediaPreviews,
    setMediaPreview,
    clearMediaPreview,
    fillExamplePrompt,
    applyGpuPreset,
    submitJob,
    cancelJob,
    jobs,
    colab,
    config,
    backendMode,
    privacyBlur,
    updateConfig,
    verifyMap,
    verifyingTarget,
    verifyProgressNote,
    openVerifyDrawer,
    importWorkflow,
    autoConnectAndPrepare,
    startDeploy,
    switchModel,
    pipeline,
    preparingEnv,
    downloadProgress,
    connectionProgress,
    logs,
    setNavPage,
    setGpuPickerOpen,
    appendLog
  } = useApp();

  const [darkStage, setDarkStage] = useState(true);
  const [parts, setParts] = useState(['','','','']);
  const [shots, setShots] = useState<Shot[]>([]);
  useEffect(() => { setParts(['','','','']); setShots([]); }, [activeModel.id, activeVariant.id, activeTaskId]);
  const [count, setCount] = useState(1);
  const [submitting, setSubmitting] = useState(false);
  const [mobileAdvancedOpen, setMobileAdvancedOpen] = useState(false);

  const currentTask = activeModel.tasks.find((t) => t.id === activeTaskId) ?? activeModel.tasks[0];
  const currentGpu = (colab.gpuTier === 'AUTO' ? 'A100_40G' : colab.gpuTier) as ConcreteGpuTier;
  const compat = getCompatibility(activeVariant.minVramGb, currentGpu);
  const currentVerify = verifyMap[activeModel.id]?.[activeVariant.id];
  const workflowSupported = hasBuiltinWorkflow(activeModel.id) || currentTask.id.startsWith("import-");
  const isModelLoaded =
    backendMode === 'mock' ||
    (colab.state === 'connected' &&
      colab.activeModelId === activeModel.id &&
      colab.activeVariantId === activeVariant.id &&
      pipeline.overallStatus === 'ready');
  const deployRunning = preparingEnv || pipeline.overallStatus === 'running';
  const isVerifyingCurrent =
    verifyingTarget?.modelId === activeModel.id && verifyingTarget?.variantId === activeVariant.id;
  const isDownloadingCurrent = Boolean(
    downloadProgress?.active &&
      downloadProgress.modelId === activeModel.id &&
      downloadProgress.variantId === activeVariant.id
  );
  const activeStage = pipeline.stages.find((s) => s.status === 'running');
  const isPreparingCurrent =
    backendMode === 'live' &&
    (colab.state === 'connecting' ||
      preparingEnv ||
      isVerifyingCurrent ||
      isDownloadingCurrent ||
      pipeline.overallStatus === 'running');
  const needsEnvPrepare = backendMode === 'live' && workflowSupported && !isModelLoaded;

  const preparingPhase = parseConnectPhase(
    connectionProgress,
    GPU_TIER_SPECS[currentGpu].shortName,
    Boolean(colab.drivePromptId)
  );

  const latestDeployLog = activeStage?.id === 'deploy'
    ? logs.find((entry) => entry.source === 'deploy')?.message
    : undefined;

  const preparingSummary = (() => {
    if (colab.state === 'connecting') {
      return `${preparingPhase.headline}（${preparingPhase.detail}）`;
    }
    if (isDownloadingCurrent && downloadProgress) {
      return `正在云端补齐权重：${downloadProgress.currentFile}（${downloadProgress.overallPercent}% · ${downloadProgress.speedMbps} MB/s）`;
    }
    if (isVerifyingCurrent) {
      return (
        verifyProgressNote ||
        `正在校验 ${activeModel.name}（${activeVariant.quantization}）Google Drive 权重…`
      );
    }
    if (activeStage) {
      const stageDetail = activeStage.message || latestDeployLog;
      return `第 ${pipeline.stages.findIndex((s) => s.id === activeStage.id) + 1}/${pipeline.stages.length} 步：${activeStage.label}${stageDetail ? `（${stageDetail}）` : '…'}`;
    }
    return `正在为 ${activeModel.name}（${activeVariant.quantization}）准备云端环境…`;
  })();

  const preparingPercent = (() => {
    if (colab.state === 'connecting') {
      return preparingPhase.percent;
    }
    if (isDownloadingCurrent && downloadProgress) {
      return Math.max(5, Math.min(99, Math.round(downloadProgress.overallPercent)));
    }
    if (isVerifyingCurrent) {
      const m = verifyProgressNote.match(/(\d+(?:\.\d+)?)%/);
      if (m) return Math.max(8, Math.min(95, Math.round(Number(m[1]))));
      const stepMatch = verifyProgressNote.match(/第\s*(\d+)\/(\d+)\s*项/);
      if (stepMatch) {
        const cur = Number(stepMatch[1]);
        const tot = Math.max(1, Number(stepMatch[2]));
        return Math.max(8, Math.min(95, Math.round((cur / tot) * 100)));
      }
      return 35;
    }
    if (pipeline.stages.length > 0) {
      const doneCount = pipeline.stages.filter((s) => s.status === 'done').length;
      const activeIdx = pipeline.stages.findIndex((s) => s.status === 'running');
      const weighted = doneCount + (activeIdx >= 0 ? 0.5 : 0);
      return Math.max(8, Math.min(95, Math.round((weighted / pipeline.stages.length) * 100)));
    }
    return 25;
  })();

  const latestCompleted = jobs.find((j) => j.status === 'completed') ?? null;
  const runningJob = jobs.find((j) => j.status === 'running' || j.status === 'downloading_result') ?? null;
  const stageJob = runningJob ?? latestCompleted;

  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    if (!runningJob) return;
    setNowMs(Date.now());
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [runningJob?.id]);

  const primaryInputs = currentTask.inputs.filter(
    (f) => f.type === 'textarea' || f.type === 'image' || f.type === 'audio' || f.type === 'video'
  );
  const secondaryInputs = currentTask.inputs.filter(
    (f) => f.type !== 'textarea' && f.type !== 'image' && f.type !== 'audio' && f.type !== 'video'
  );

  const handleParamChange = (key: string, val: string | number | boolean) => {
    setDraftParams((prev) => ({ ...prev, [key]: val }));
  };

  const native = Boolean((window as unknown as {__TAURI_INTERNALS__?:unknown}).__TAURI_INTERNALS__);
  const [stagingError,setStagingError] = useState('');
  const [staging,setStaging] = useState(false);
  const [dragOverKey, setDragOverKey] = useState<string | null>(null);
  const stageKey = React.useRef(0);

  React.useEffect(() => {
    stageKey.current++;
    setStaging(false);
    setStagingError('');
    setDragOverKey(null);
  }, [activeModel.id, activeVariant.id, activeTaskId, backendMode]);

  const matchesMediaKind = (file: File, kind: string): boolean => {
    if (kind === 'image') {
      return file.type.startsWith('image/') || /\.(png|jpe?g|webp|avif|bmp|tiff?)$/i.test(file.name);
    }
    if (kind === 'video') return /\.mp4$/i.test(file.name);
    if (kind === 'audio') {
      return file.type.startsWith('audio/') || /\.(wav|flac|ogg|opus|mp3|m4a|aac)$/i.test(file.name);
    }
    return true;
  };

  const clearMediaSlot = (key: string) => {
    ++stageKey.current;
    setStaging(false);
    setStagingError('');
    clearMediaPreview(key);
    handleParamChange(key, '');
  };

  const handleFileSelect = async (key: string, kind:string, list: FileList | null) => {
    const file=list?.[0];
    if (!file) return;
    if (!matchesMediaKind(file, kind)) {
      setStagingError(kind === 'video' ? '请选择 MP4 视频。' : kind === 'image' ? '请拖入或选择 PNG / JPG / WEBP / BMP 等图片文件。' : '请拖入或选择 WAV / MP3 / FLAC 等音频文件。');
      return;
    }
    if (backendMode === 'mock') {
      handleParamChange(key, file.name);
      if (kind === 'image') {
        setMediaPreview(key, URL.createObjectURL(file));
      }
      return;
    }
    const seq=++stageKey.current;
    // Never accidentally submit an earlier selection after staging the replacement fails.
    handleParamChange(key,'');
    clearMediaPreview(key);
    setStagingError(''); setStaging(true);
    try {
      if (!native) throw new Error('浏览器预览请填写运行本地后端的设备上的绝对路径。');
      if (!file.size || file.size > 16 * 1024 * 1024) throw new Error('请选择非空且不超过 16 MiB 的素材。');
      const {invoke}=await import('@tauri-apps/api/core');
      const path=await invoke<string>('stage_input',await file.arrayBuffer(),{headers:{'x-bc-media-kind':kind}});
      if (seq === stageKey.current) {
        handleParamChange(key, path);
        if (kind === 'image') {
          setMediaPreview(key, URL.createObjectURL(file));
        }
      }
    } catch(e) {if(seq===stageKey.current) setStagingError(typeof e==='string' ? e : e instanceof Error ? e.message : '素材暂存失败。');}
    finally {if(seq===stageKey.current) setStaging(false);}
  };

  const prompt = [draftParams.prompt, ...parts].filter(Boolean).join('，').trim();
  const missingRequired = shots.some(v => !v.prompt.trim()) ||
    (currentTask.id === 'flf2v' && !draftParams.firstFrame && !draftParams.lastFrame) ||
    (currentTask.id === 'ref2v' && !draftParams.refImage && !draftParams.refAudio && !draftParams.refVideo) ||
    primaryInputs.some(
    (f) => f.required && !(f.key === 'prompt' && (prompt || shots.length)) && !String(draftParams[f.key] ?? '').trim()
  );

  const generateBlockReason = !workflowSupported
    ? `${activeModel.name} 暂未配备内置推理适配，请切换至 MiniMax H3 / Wan 2.1 / Qwen Image 2.1 / FLUX.1-dev`
    : staging
      ? '正在暂存本机素材，请稍候…'
      : isPreparingCurrent
        ? preparingSummary
        : needsEnvPrepare
          ? '请先点击左下角「一键连卡并配齐环境」准备云端算力，就绪后即可开始生成'
          : missingRequired
            ? '请先填写带 * 号的提示词或上传所需素材文件'
            : null;

  const onRunClick = async () => {
    if (generateBlockReason) return;
    setSubmitting(true);
    try {
      await submitJob(shots.length ? 1 : count, 'prompt' in draftParams ? {...draftParams, prompt} : draftParams,
        shots.length ? shots : undefined);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="flex flex-col gap-5 pb-6">
      {stagingError && <p role="alert" className="rounded-2xl px-4 py-2 text-[14px]" style={{backgroundColor:'var(--danger-soft)',color:'var(--danger)'}}>{stagingError}</p>}
      {/* 页面抬头条：Google 风格清晰页标 + 一键换算力卡 + 一键匹配预设 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex items-center flex-wrap gap-2.5">
            <span
              className="inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-[13px] font-bold"
              style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent-on-soft)' }}
            >
              <Sparkles className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              <span>创作台</span>
            </span>

            <h1 className="text-[22px] font-bold tracking-tight" style={{ color: 'var(--text-primary)' }}>
              {activeModel.name} · {currentTask.label}
            </h1>

            <span
              className="rounded-full px-3 py-0.5 text-[13px] font-semibold"
              style={{
                backgroundColor:
                  compat.level === 'ok'
                    ? 'var(--ok-soft)'
                    : compat.level === 'warn'
                      ? 'var(--warn-soft)'
                      : 'var(--danger-soft)',
                color:
                  compat.level === 'ok'
                    ? 'var(--ok)'
                    : compat.level === 'warn'
                      ? 'var(--warn)'
                      : 'var(--danger)'
              }}
            >
              {compat.label}
            </span>
          </div>
          <p className="text-[14px] mt-1" style={{ color: 'var(--text-secondary)' }}>
            {currentTask.description ?? activeModel.summary}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2 w-full lg:w-auto">
          <div
            className="flex lg:hidden items-center gap-1 rounded-full p-1 border overflow-x-auto max-w-full"
            style={{ backgroundColor: 'var(--bg-subtle)', borderColor: 'var(--border-default)' }}
          >
            {activeModel.tasks.map((task) => (
              <button
                key={task.id}
                type="button"
                onClick={() => setActiveTaskId(task.id)}
                className="rounded-full px-3.5 py-1.5 text-[14px] font-semibold whitespace-nowrap shrink-0"
                style={{
                  backgroundColor: task.id === currentTask.id ? 'var(--bg-surface)' : 'transparent',
                  color: task.id === currentTask.id ? 'var(--accent-on-soft)' : 'var(--text-secondary)'
                }}
              >
                {task.label}
              </button>
            ))}
          </div>

          {backendMode === 'live' && activeModel.pinnedEnv.engine === 'comfyui' && <>
            <label className="cursor-pointer rounded-full border px-3 py-2 text-sm hover:bg-[var(--bg-subtle)]">
              导入 API 工作流
              <input className="hidden" type="file" accept="application/json,.json" onChange={e => {
                const file = e.target.files?.[0];
                if (file) void importWorkflow(file);
                e.target.value = '';
              }}/>
            </label>
            {activeModel.tasks.some(t => t.variantId) && <select aria-label="已保存的工作流"
              className="bg-transparent rounded-xl border p-2 text-sm" value={activeTaskId} onChange={e=>setActiveTaskId(e.target.value)}>
              {activeModel.tasks.map(t => <option key={t.id} value={t.id}>{t.label}</option>)}
            </select>}
          </>}
          <button
            type="button"
            onClick={() => openVerifyDrawer(activeModel.id, activeVariant.id)}
            className="inline-flex items-center gap-1.5 rounded-full border px-3.5 py-2 text-[14px] font-semibold transition-colors hover:bg-[var(--bg-subtle)]"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)', color: 'var(--text-primary)' }}
          >
            <ListChecks className="w-4 h-4" style={{ color: 'var(--accent)' }} />
            <span>查看权重清单</span>
          </button>

          <button
            type="button"
            onClick={() => setGpuPickerOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-full border px-3.5 py-2 text-[14px] font-semibold transition-colors hover:bg-[var(--bg-subtle)]"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)', color: 'var(--text-primary)' }}
          >
            <Cpu className="w-4 h-4" style={{ color: 'var(--accent)' }} />
            <span>换算力卡 ({GPU_TIER_SPECS[currentGpu].shortName})</span>
          </button>

          <button
            type="button"
            onClick={applyGpuPreset}
            className="inline-flex items-center gap-1.5 rounded-full border px-4 py-2 text-[14px] font-semibold transition-colors hover:bg-[var(--bg-subtle)]"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)', color: 'var(--text-primary)' }}
          >
            <Wand2 className="w-4 h-4" style={{ color: 'var(--accent)' }} />
            <span>匹配 {GPU_TIER_SPECS[currentGpu].shortName} 安全预设</span>
          </button>
        </div>
      </div>

      {/* 精简状态栏：仅在不兼容、正在配置（含首次安心进度条）或确有缺失文件时展示 */}
      {backendMode === 'live' && !workflowSupported ? (
        <div
          className="rounded-3xl border p-4 flex flex-wrap items-center justify-between gap-3"
          style={{ backgroundColor: 'var(--warn-soft)', borderColor: 'var(--warn-border, var(--border-default))' }}
        >
          <div className="text-[14px] font-medium" style={{ color: 'var(--warn)' }}>
            {activeModel.name}（{activeVariant.quantization}）尚未内置推理工作流，将在后续版本补齐，暂不支持部署与生成。
          </div>
          <button
            type="button"
            onClick={() => void switchModel('wan-2.1', '1.3b-bf16')}
            className="rounded-full px-4 py-2 text-[14px] font-semibold text-white shrink-0"
            style={{ backgroundColor: 'var(--accent)' }}
          >
            切换到 Wan 2.1 (1.3B BF16)
          </button>
        </div>
      ) : isPreparingCurrent ? (
        <div
          className="rounded-3xl border p-4 flex flex-col gap-3"
          style={{ backgroundColor: 'var(--accent-soft)', borderColor: 'var(--accent-border)' }}
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5 min-w-0 flex-1">
              <Loader2 className="w-4 h-4 shrink-0 animate-spin" style={{ color: 'var(--accent)' }} />
              <span
                className={`text-[14px] font-semibold truncate ${privacyBlur && (colab.state === 'connecting' || activeStage?.id === 'deploy') ? 'privacy-blur' : ''}`}
                style={{ color: 'var(--accent-on-soft)' }}
              >
                {preparingSummary}
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-2 shrink-0">
              <span className="text-[13px] font-bold tabular-nums" style={{ color: 'var(--accent)' }}>
                {preparingPercent}%
              </span>
              <button
                type="button"
                onClick={() => openVerifyDrawer(activeModel.id, activeVariant.id)}
                className="rounded-full border px-3.5 py-1.5 text-[13px] font-semibold"
                style={{
                  backgroundColor: 'var(--bg-surface)',
                  borderColor: 'var(--accent-border)',
                  color: 'var(--accent)'
                }}
              >
                查看文件清单
              </button>
              <button
                type="button"
                onClick={() => setNavPage('deploy')}
                className="rounded-full px-3.5 py-1.5 text-[13px] font-semibold text-white"
                style={{ backgroundColor: 'var(--accent)' }}
              >
                查看实时日志
              </button>
            </div>
          </div>
          <div className="w-full h-2.5 rounded-full overflow-hidden bg-white/80">
            <div
              className="h-full rounded-full transition-all duration-500"
              style={{ width: `${preparingPercent}%`, backgroundColor: 'var(--accent)' }}
            />
          </div>
          <div className="text-[13px]" style={{ color: 'var(--text-secondary)' }}>
            提示：已改用 Colab 本地高速 SSD（支持 uv 极速安装），通常 1～2 分钟即可完成；权重校验凭证仍保存在 Google Drive，后续重连或换卡无需重复校验。
          </div>
        </div>
      ) : backendMode === 'live' && currentVerify && !currentVerify.passed ? (
        <div
          className="rounded-3xl border p-4 flex flex-wrap items-center justify-between gap-3"
          style={{ backgroundColor: 'var(--danger-soft)', borderColor: 'var(--danger-border)' }}
        >
          <div className="text-[14px] font-medium" style={{ color: 'var(--danger)' }}>
            Drive 权重核对：{currentVerify.verifiedCount}/{currentVerify.totalCount} 项通过，还需补齐约{' '}
            {formatBytes(currentVerify.missingBytes)}。
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => openVerifyDrawer(activeModel.id, activeVariant.id)}
              className="rounded-full border px-4 py-2 text-[14px] font-semibold"
              style={{
                backgroundColor: 'var(--bg-surface)',
                borderColor: 'var(--danger-border)',
                color: 'var(--danger)'
              }}
            >
              查看缺失清单
            </button>
            <button
              type="button"
              onClick={() => void autoConnectAndPrepare(activeModel.id, activeVariant.id)}
              className="rounded-full px-4 py-2 text-[14px] font-semibold text-white"
              style={{ backgroundColor: 'var(--danger)' }}
            >
              一键补齐缺失权重
            </button>
          </div>
        </div>
      ) : backendMode === 'live' && colab.state === 'connected' && !isModelLoaded ? (
        <div
          className="rounded-3xl border p-4 flex flex-wrap items-center justify-between gap-3"
          style={{ backgroundColor: 'var(--accent-soft)', borderColor: 'var(--accent-border)' }}
        >
          <div className="text-[14px] font-medium" style={{ color: 'var(--accent-on-soft)' }}>
            已连接 {GPU_TIER_SPECS[currentGpu].shortName}，{currentVerify?.passed ? '权重已通过校验，' : ''}点击右侧即可完成环境安装与推理引擎拉起。
          </div>
          <button
            type="button"
            disabled={deployRunning}
            onClick={() =>
              currentVerify?.passed
                ? void startDeploy(activeModel.id, activeVariant.id, false)
                : void autoConnectAndPrepare(activeModel.id, activeVariant.id)
            }
            className="rounded-full px-4 py-2 text-[14px] font-semibold text-white disabled:opacity-60 shrink-0"
            style={{ backgroundColor: 'var(--accent)' }}
          >
            {currentVerify?.passed ? '启动推理引擎' : '校验并启动引擎'}
          </button>
        </div>
      ) : null}

      {/* 舒展双栏主体：取消任何内部小框滚动条，随页面自然流畅展开 */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start">
        {/* 左栏（占 6 列，宽敞舒展）：Manifest 驱动的参数创作面板 */}
        <section
          className="xl:col-span-6 rounded-[24px] border p-5 md:p-6 flex flex-col gap-5 shadow-[var(--shadow-xs)]"
          style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
        >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2.5 text-[17px] font-bold" style={{ color: 'var(--text-primary)' }}>
              <SlidersHorizontal className="w-5 h-5" style={{ color: 'var(--accent)' }} />
              <span>创作提示词与参数设置</span>
            </div>
            <span
              className="rounded-full px-2.5 py-0.5 text-[13px] font-semibold"
              style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-secondary)' }}
            >
              {activeVariant.quantization}
            </span>
          </div>

          {/* 核心输入：大提示词框 + 首尾帧/参考图上传 */}
          <div className="flex flex-col gap-4">
            {primaryInputs.map((field) => {
              const value = draftParams[field.key];
              if (field.type === 'textarea') {
                const hasExampleBtn = field.key === 'prompt' && field.defaultValue !== undefined;
                return (
                  <div key={field.key} className="flex flex-col gap-2">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                        {field.label}
                        {field.required && <span className="ml-1 text-[var(--danger)]">*</span>}
                      </span>
                      {hasExampleBtn && (
                        <button
                          type="button"
                          onClick={fillExamplePrompt}
                          className="rounded-full border px-2.5 py-0.5 text-[12px] font-medium transition-colors hover:bg-[var(--bg-subtle)]"
                          style={{ borderColor: 'var(--border-default)', color: 'var(--accent)' }}
                        >
                          填入示例
                        </button>
                      )}
                    </div>
                    {field.key === 'prompt' && currentTask.outputType === 'video' && <Director parts={parts} change={setParts}
                      refs={currentTask.id === 'ref2v'} append={tag => handleParamChange('prompt', (String(value || '') + ' ' + tag).trim())}/>}
                    <textarea
                      rows={5}
                      value={String(value ?? '')}
                      placeholder={field.placeholder}
                      onChange={(e) => handleParamChange(field.key, e.target.value)}
                      className="w-full rounded-2xl border px-4 py-3 text-[15px] leading-relaxed outline-none focus:border-[var(--accent)]"
                      style={{
                        backgroundColor: 'var(--bg-canvas)',
                        borderColor: 'var(--border-default)',
                        color: 'var(--text-primary)'
                      }}
                    />
                  </div>
                );
              }

              const chosenName = String(value ?? '');
              const isDragActive = dragOverKey === field.key;
              const previewUrl = field.type === 'image' ? mediaPreviews[field.key] : undefined;
              return (
                <div key={field.key} className="flex flex-col gap-1.5">
                  <span className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                    {field.label}
                    {field.required && <span className="ml-1 text-[var(--danger)]">*</span>}
                  </span>
                  <label
                    tabIndex={0}
                    onDragEnter={(e) => {
                      e.preventDefault();
                      setDragOverKey(field.key);
                    }}
                    onDragOver={(e) => {
                      e.preventDefault();
                      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
                      if (dragOverKey !== field.key) setDragOverKey(field.key);
                    }}
                    onDragLeave={(e) => {
                      if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                        setDragOverKey(null);
                      }
                    }}
                    onDrop={(e) => {
                      e.preventDefault();
                      setDragOverKey(null);
                      void handleFileSelect(field.key, field.type, e.dataTransfer.files);
                    }}
                    onPaste={(e) => {
                      const files = e.clipboardData?.files;
                      if (files && files.length > 0) {
                        e.preventDefault();
                        void handleFileSelect(field.key, field.type, files);
                      }
                    }}
                    className="rounded-2xl border-2 border-dashed p-4 flex items-center justify-between gap-3 cursor-pointer transition-colors hover:bg-[var(--bg-subtle)] outline-none focus:border-[var(--accent)]"
                    style={{
                      borderColor: isDragActive || chosenName ? 'var(--accent)' : 'var(--border-strong)',
                      backgroundColor: isDragActive ? 'var(--accent-soft)' : undefined
                    }}
                  >
                    <div className="flex items-center gap-3 min-w-0">
                      {previewUrl && !privacyBlur ? (
                        <img
                          src={previewUrl}
                          alt={field.label}
                          className="w-12 h-12 rounded-xl object-cover shrink-0 border"
                          style={{ borderColor: 'var(--border-default)' }}
                        />
                      ) : (
                        <div
                          className="w-10 h-10 rounded-full flex items-center justify-center shrink-0"
                          style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent)' }}
                        >
                          <ImagePlus className="w-5 h-5" />
                        </div>
                      )}
                      <div className="min-w-0">
                        <div className="text-[14px] font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                          {isDragActive
                            ? '松开鼠标即可直接导入素材'
                            : chosenName
                              ? (privacyBlur ? '已选择素材（已打码）' : chosenName.split(/[\\/]/).pop())
                              : '点击浏览或直接拖拽 / 粘贴本机素材'}
                        </div>
                        <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                          {backendMode === 'live' && native
                            ? '支持直接拖入文件框，本机暂存且仅在提交生成时传往实例（上限 16 MiB）'
                            : field.helpText ?? '拖入或选择与此任务匹配的素材'}
                        </div>
                      </div>
                    </div>
                    {backendMode === 'live' && !native ? <input
                      aria-label={`${field.label}本地绝对路径`} type={privacyBlur ? 'password' : 'text'}
                      value={chosenName} placeholder="本地后端可读取的绝对路径"
                      onClick={(e) => e.stopPropagation()}
                      className="rounded-xl border p-2 min-w-0 text-[14px]" onChange={e=>handleParamChange(field.key,e.target.value)}
                    /> : <input
                      disabled={staging} type="file"
                      accept={field.type === 'image' ? 'image/*' : field.type === 'video' ? 'video/mp4' : 'audio/*'}
                      className="hidden"
                      onChange={(e) => {
                        void handleFileSelect(field.key, field.type, e.target.files);
                        e.target.value = '';
                      }}
                    />}
                    <div className="flex items-center gap-1.5 shrink-0">
                      {chosenName && (
                        <button
                          type="button"
                          aria-label={`清除${field.label}`}
                          onClick={(e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            clearMediaSlot(field.key);
                          }}
                          className="w-8 h-8 rounded-full inline-flex items-center justify-center border hover:bg-[var(--danger-soft)]"
                          style={{ borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
                        >
                          <X className="w-4 h-4" />
                        </button>
                      )}
                      <span
                        className="rounded-full px-3.5 py-1.5 text-[13px] font-semibold shrink-0"
                        style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-primary)' }}
                      >
                        {backendMode === 'live' && !native ? '本地路径' : '浏览/拖入'}
                      </span>
                    </div>
                  </label>
                </div>
              );
            })}
          </div>

          {/* 次要参数：手机端可折叠，桌面端以干净 2 列网格直接平铺（绝不藏进小滚动条！） */}
          {secondaryInputs.length > 0 && (
            <>
              <button
                type="button"
                onClick={() => setMobileAdvancedOpen((o) => !o)}
                className="md:hidden w-full rounded-full border px-4 py-2.5 flex items-center justify-between text-[14px] font-semibold"
                style={{ backgroundColor: 'var(--bg-subtle)', borderColor: 'var(--border-default)', color: 'var(--text-primary)' }}
              >
                <span>高级参数（分辨率 / 时长 / 步数等）</span>
                {mobileAdvancedOpen ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
              </button>

              <div className={`${mobileAdvancedOpen ? 'grid' : 'hidden'} md:grid grid-cols-1 sm:grid-cols-2 gap-4`}>
                {secondaryInputs.map((field) => {
                  const value = draftParams[field.key];
                  if (field.type === 'select') {
                    return (
                      <label key={field.key} className="flex flex-col gap-1.5">
                        <span className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                          {field.label}
                        </span>
                        <select
                          value={String(value ?? field.defaultValue ?? '')}
                          onChange={(e) => handleParamChange(field.key, e.target.value)}
                          className="rounded-2xl border px-3.5 py-2.5 text-[14px] font-medium outline-none"
                          style={{
                            backgroundColor: 'var(--bg-canvas)',
                            borderColor: 'var(--border-default)',
                            color: 'var(--text-primary)'
                          }}
                        >
                          {field.options?.map((opt) => (
                            <option key={String(opt.value)} value={String(opt.value)}>
                              {opt.label}
                            </option>
                          ))}
                        </select>
                      </label>
                    );
                  }

                  if (field.type === 'slider') {
                    const numVal = Number(value ?? field.defaultValue ?? field.min ?? 0);
                    return (
                      <div
                        key={field.key}
                        className="rounded-2xl border px-3.5 py-2.5 flex flex-col gap-1.5"
                        style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
                      >
                        <div className="flex items-center justify-between text-[14px]">
                          <span className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                            {field.label}
                          </span>
                          <span className="font-bold tabular-nums" style={{ color: 'var(--accent)' }}>
                            {numVal}
                          </span>
                        </div>
                        <input
                          type="range"
                          min={field.min ?? 1}
                          max={field.max ?? 100}
                          step={field.step ?? 1}
                          value={numVal}
                          onChange={(e) => handleParamChange(field.key, Number(e.target.value))}
                          className="w-full accent-[var(--accent)]"
                        />
                      </div>
                    );
                  }

                  if (field.type === 'switch') {
                    return (
                      <label
                        key={field.key}
                        className="rounded-2xl border px-3.5 py-2.5 flex items-center justify-between cursor-pointer"
                        style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
                      >
                        <span className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                          {field.label}
                        </span>
                        <input
                          type="checkbox"
                          checked={Boolean(value)}
                          onChange={(e) => handleParamChange(field.key, e.target.checked)}
                          className="w-5 h-5 accent-[var(--accent)]"
                        />
                      </label>
                    );
                  }

                  return (
                    <label
                      key={field.key}
                      className={`flex flex-col gap-1.5 ${field.type === 'text' ? 'sm:col-span-2' : ''}`}
                    >
                      <span className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                        {field.label}
                      </span>
                      <input
                        type={field.type === 'number' ? 'number' : 'text'}
                        value={String(value ?? '')}
                        onChange={(e) =>
                          handleParamChange(
                            field.key,
                            field.type === 'number' ? Number(e.target.value) : e.target.value
                          )
                        }
                        className="rounded-2xl border px-3.5 py-2.5 text-[14px] outline-none"
                        style={{
                          backgroundColor: 'var(--bg-canvas)',
                          borderColor: 'var(--border-default)',
                          color: 'var(--text-primary)'
                        }}
                      />
                    </label>
                  );
                })}
              </div>
            </>
          )}

          {/* 成品回传策略 & Google 药丸大号提交按钮 */}
          <div className="pt-4 border-t flex flex-col gap-3.5" style={{ borderColor: 'var(--border-default)' }}>
            <div
              className="rounded-2xl px-4 py-3 flex flex-wrap items-center justify-between gap-2 text-[13px]"
              style={{ backgroundColor: 'var(--bg-subtle)' }}
            >
              <div className="min-w-0">
                <div className="font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                  成品自动保存到本地：<span className={privacyBlur ? 'privacy-blur' : ''}>{config.localOutputDir}</span>
                </div>
                <div style={{ color: 'var(--text-muted)' }}>
                  生成结束立刻回传到本地设备，实例断开绝不丢失
                </div>
              </div>
              <label className="inline-flex items-center gap-2 shrink-0 cursor-pointer font-semibold">
                <input
                  type="checkbox"
                  checked={config.backupToDrive}
                  onChange={(e) => updateConfig({ backupToDrive: e.target.checked })}
                  className="w-4 h-4 accent-[var(--accent)]"
                />
                <span>同时存一份到云端 Drive</span>
              </label>
            </div>

            {backendMode === 'live' && activeModel.id === 'minimax-h3' && ['t2v','i2v'].includes(currentTask.id) &&
              <Storyboard shots={shots} change={setShots}/>}
            {backendMode === 'live' && <BatchSettings count={shots.length ? 1 : count} setCount={setCount} duration={shots.reduce((n,s)=>n+s.durationSec,0)}/>}
            {generateBlockReason && (
              <div
                className="rounded-2xl px-3.5 py-2 text-[13px] font-medium"
                style={{ backgroundColor: 'var(--warn-soft)', color: 'var(--warn)' }}
              >
                {generateBlockReason}
              </div>
            )}

            <button
              type="button"
              disabled={submitting || Boolean(generateBlockReason)}
              onClick={onRunClick}
              className="w-full inline-flex items-center justify-center gap-2 rounded-full px-6 py-3.5 text-[16px] font-bold text-white shadow-[var(--shadow-sm)] transition-all disabled:opacity-50"
              style={{ backgroundColor: 'var(--accent)' }}
            >
              {isPreparingCurrent ? (
                <Loader2 className="w-5 h-5 animate-spin" />
              ) : (
                <Play className="w-5 h-5 fill-current" />
              )}
              <span>
                {submitting
                  ? '正在排队推理...'
                  : isPreparingCurrent
                    ? '环境准备中…'
                    : generateBlockReason
                      ? `需先完成准备（${currentTask.label}）`
                      : `开始生成（${currentTask.label}）`}
              </span>
            </button>
          </div>
        </section>

        {/* 右栏（占 6 列，宽屏吸顶跟随）：电影感大画幅预览舞台 + 实时队列 */}
        <section className="xl:col-span-6 flex flex-col gap-4 xl:sticky xl:top-0">
          <div
            className="rounded-[24px] border p-5 flex flex-col gap-3.5 min-h-[460px] shadow-[var(--shadow-xs)]"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
          >
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 text-[17px] font-bold" style={{ color: 'var(--text-primary)' }}>
                <Sparkles className="w-5 h-5" style={{ color: 'var(--accent)' }} />
                <span>实时渲染预览舞台</span>
              </div>

              <button
                type="button"
                onClick={() => setDarkStage((d) => !d)}
                className="inline-flex items-center gap-1.5 rounded-full border px-3.5 py-1.5 text-[13px] font-medium"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  borderColor: 'var(--border-default)',
                  color: 'var(--text-secondary)'
                }}
              >
                {darkStage ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
                <span>{darkStage ? '浅色画框' : '影院暗幕'}</span>
              </button>
            </div>

            {/* 舞台画布 */}
            <div
              className="flex-1 min-h-[360px] rounded-2xl border flex flex-col items-center justify-center p-6 relative overflow-hidden transition-colors"
              style={{
                backgroundColor: darkStage ? 'var(--stage-dark)' : 'var(--stage-light)',
                borderColor: darkStage ? 'var(--stage-dark-border)' : 'var(--border-default)'
              }}
            >
              {!stageJob ? (
                <div className="text-center max-w-[440px] flex flex-col items-center gap-3">
                  <div
                    className="w-14 h-14 rounded-full flex items-center justify-center"
                    style={{
                      backgroundColor: darkStage ? 'rgba(255,255,255,0.08)' : 'var(--bg-surface)',
                      color: 'var(--accent)'
                    }}
                  >
                    <Sparkles className="w-7 h-7" />
                  </div>
                  <div
                    className="text-[18px] font-bold"
                    style={{ color: darkStage ? '#F8FAFC' : 'var(--text-primary)' }}
                  >
                    {backendMode === 'mock' || isModelLoaded
                      ? '创作台已就绪'
                      : isPreparingCurrent
                        ? '正在准备云端环境…'
                        : '等待一键准备环境'}
                  </div>
                  <p
                    className="text-[14px] leading-relaxed"
                    style={{ color: darkStage ? '#9AA0A6' : 'var(--text-secondary)' }}
                  >
                    {backendMode === 'mock' || isModelLoaded ? (
                      <>
                        左侧已载入 <strong>{activeModel.name}</strong> 的「{currentTask.label}」面板。点击「开始生成」后，将在{' '}
                        {GPU_TIER_SPECS[currentGpu].shortName} 上执行并自动回传到本地目录。
                      </>
                    ) : (
                      <>
                        已选定 <strong>{activeModel.name}</strong>（{activeVariant.quantization}）。先写好左侧提示词与素材，点击左下角<strong>「一键连卡并配齐环境」</strong>即可自动连卡并部署。
                      </>
                    )}
                  </p>
                </div>
              ) : stageJob.status === 'running' || stageJob.status === 'downloading_result' ? (
                <div className="w-full max-w-[480px] flex flex-col gap-4 text-center">
                  <div
                    className="text-[18px] font-bold"
                    style={{ color: darkStage ? '#F8FAFC' : 'var(--text-primary)' }}
                  >
                    正在云端生成 · {Math.round(stageJob.progress)}%
                  </div>
                  <div className="w-full h-3 rounded-full overflow-hidden bg-slate-700/40">
                    <div
                      className="h-full rounded-full transition-all duration-300"
                      style={{ width: `${stageJob.progress}%`, backgroundColor: 'var(--accent)' }}
                    />
                  </div>
                  <div
                    className="text-[14px] font-medium"
                    style={{ color: darkStage ? '#CBD5E1' : 'var(--text-secondary)' }}
                  >
                    {stageJob.stepLabel} · 已耗时 {formatElapsedSeconds(stageJob.createdAt, nowMs)}
                    {stageJob.etaSeconds ? ` · 预计剩余 ${stageJob.etaSeconds} 秒` : ''}
                  </div>
                  {stageJob.progress < 18 && (
                    <div
                      className="rounded-xl px-3.5 py-2 text-[13px] leading-relaxed"
                      style={{
                        backgroundColor: darkStage ? 'rgba(255,255,255,0.08)' : 'var(--accent-soft)',
                        color: darkStage ? '#CBD5E1' : 'var(--accent-on-soft)'
                      }}
                    >
                      首次出片需从 Drive 加载大模型进内存（约 2～4 分钟），期间显存会逐步爬升，属正常预热过程，同会话后续生成将大幅提速。
                    </div>
                  )}
                  <button
                    type="button"
                    onClick={() => cancelJob(stageJob.id)}
                    className="mx-auto inline-flex items-center gap-1.5 rounded-full border border-white/20 px-4 py-2 text-[13px] font-semibold text-rose-400 hover:bg-rose-500/10"
                  >
                    <XCircle className="w-4 h-4" />
                    <span>中止任务</span>
                  </button>
                </div>
              ) : (
                <div className="w-full h-full flex flex-col justify-between gap-4">
                  <div
                    className="flex-1 rounded-2xl p-5 flex flex-col justify-between gap-3 text-white relative overflow-hidden"
                    style={{
                      background: 'linear-gradient(135deg, #0B57D0 0%, #131314 58%, #188038 100%)'
                    }}
                  >
                    <div className="flex items-center justify-between">
                      <span className="rounded-full bg-white/15 backdrop-blur px-3 py-1 text-[13px] font-semibold">
                        {activeModel.name} · {stageJob.outputType.toUpperCase()} 成品预览
                      </span>
                      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/25 px-3 py-1 text-[13px] font-semibold text-emerald-200">
                        <CheckCircle2 className="w-4 h-4" />
                        <span>已回传本地</span>
                      </span>
                    </div>

                    <StageMediaPreview
                      localPath={stageJob.localOutputPath}
                      outputType={stageJob.outputType}
                      privacyBlur={privacyBlur}
                    />

                    <div className="py-1">
                      <div className="text-[17px] font-bold mb-1">
                        任务 {stageJob.id} 渲染完成
                      </div>
                      <div className="text-[13px] text-slate-200 line-clamp-2 max-w-[560px]">
                        提示词：{String(stageJob.params.prompt ?? stageJob.params.text ?? '')}
                      </div>
                    </div>

                    <div className="text-[13px] font-mono text-slate-200/90 flex flex-wrap items-center justify-between gap-2 bg-black/25 rounded-xl px-3.5 py-2.5">
                      <span className="truncate">{stageJob.localOutputPath}</span>
                      {stageJob.driveBackupPath && (
                        <span className="text-emerald-300 shrink-0">Drive 已同步备份</span>
                      )}
                    </div>
                  </div>

                  <div className="flex items-center justify-end gap-2">
                    <button
                      type="button"
                      onClick={() =>
                        openFolderViaTauriOrNotify(config.localOutputDir, () =>
                          appendLog('INFO', 'gallery_manager', `本地保存路径：${config.localOutputDir}`)
                        )
                      }
                      className="inline-flex items-center gap-1.5 rounded-full px-5 py-2 text-[14px] font-semibold text-white"
                      style={{ backgroundColor: 'var(--accent)' }}
                    >
                      <FolderOpen className="w-4 h-4" />
                      <span>打开本地成品目录</span>
                    </button>
                  </div>
                </div>
              )}
            </div>
          </div>

          {backendMode === 'live' && <>
            <QueuePanel/>
            <BatchGrid render={i => <StageMediaPreview localPath={i.localPath} outputType={i.outputType} privacyBlur={privacyBlur}/>}/>
          </>}
        </section>
      </div>
    </div>
  );
};
