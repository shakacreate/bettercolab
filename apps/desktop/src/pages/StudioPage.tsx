import { Director, Storyboard } from '../components/Director';
import type { Shot } from '../types/bettercolab';
import { LocalWriter } from '../components/LocalWriter';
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

export const StudioPage: React.FC = () => {
  const {
    activeModel,
    activeVariant,
    activeTaskId,
    setActiveTaskId,
    draftParams,
    setDraftParams,
    mediaPreviews, effectiveOutput,
    setMediaPreview,
    clearMediaPreview,
    fillExamplePrompt,
    applyGpuPreset,
    submitJob,
    cancelJob,
    jobs, models, gallery, queue, easySource, setEasySource,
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
    switchModel, switchingModel,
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
  const trial = !!config.experimentalT4H3 && activeModel.id==='minimax-h3' && activeVariant.id==='int8' && currentGpu==='T4';
  const compat = trial ? {level:'warn',label:'T4 低显存实验 · 3 秒'} : getCompatibility(activeVariant.minVramGb, currentGpu);
  const [folderNotice,notifyFolder]=useState('');
  const [shownFolder,showFolder]=useState('');
  const normalizeDir = (dir:string) => dir.replace(/\\/g,'/').replace(/\/+$/,'').toLowerCase();
  const inFolder = gallery.filter(item => normalizeDir(item.localPath.replace(/[\\/][^\\/]+$/, '')) === normalizeDir(shownFolder));
  const folderDetails = shownFolder && <details open className="text-sm rounded-xl border p-3 space-y-2">
    <summary className="cursor-pointer">此目录内的画廊作品 · {inFolder.length}</summary>
    <div className={'select-text break-all ' + (privacyBlur?'privacy-blur':'')}>{shownFolder}</div>
    <ul className="max-h-36 overflow-y-auto">
      {inFolder.map(item=><li key={item.id} className={'py-1 select-text break-all ' + (privacyBlur?'privacy-blur':'')}>
        {item.localPath.split(/[\\/]/).pop()}</li>)}
    </ul>
    <button type="button" className="underline" onClick={()=>setNavPage('gallery')}>前往作品画廊</button>
    <button type="button" className="ml-4 underline" onClick={()=>showFolder('')}>收起</button>
  </details>;
  async function folder(action:'choose'|'open'|'copy', path:string) {
    try {
      if(action==='copy'){await navigator.clipboard.writeText(path);notifyFolder('已复制实际目录');return}
      const {invoke}=await import('@tauri-apps/api/core');
      if(action==='choose'){
        const value=await invoke<string|null>('choose_output_folder');
        if(value) {updateConfig({localOutputDir:value});notifyFolder('已请求更改，请核对上方实际保存位置。')}
      } else {
        showFolder(path);
        await invoke('open_local_folder',{path});
        notifyFolder('已请求打开文件夹。若没有弹出窗口，可复制路径或查看下方列表。');
      }
    }catch(e){
      const message = typeof e==='string'?e:'操作失败，请复制路径或在设置中手动填写。';
      notifyFolder(message);appendLog('WARN','gallery_manager',message);
    }
  }
  useEffect(()=>{
    if(trial && ['t2v','i2v'].includes(activeTaskId)){
      setDraftParams(prev=>({...prev,resolution:prev.resolution==='288x512'?'288x512':'512x288',durationSec:3,steps:16}));
      setCount(1);
    }
  },[trial, activeTaskId]);
  const visual = currentTask.outputType === 'image' || currentTask.outputType === 'video';
  const direct = visual && easySource === 'hf';
  const currentVerify = direct ? undefined : verifyMap[activeModel.id]?.[activeVariant.id];
  const workflowSupported = hasBuiltinWorkflow(activeModel.id) || currentTask.id.startsWith("import-");
  const isModelLoaded =
    backendMode === 'mock' ||
    (colab.state === 'connected' &&
      colab.activeModelId === activeModel.id &&
      colab.activeVariantId === activeVariant.id &&
      (colab.activeSource ?? 'drive') === (direct ? 'hf' : 'drive') &&
      pipeline.overallStatus !== 'running');
  const deployRunning = switchingModel || preparingEnv || pipeline.overallStatus === 'running';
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
      switchingModel || preparingEnv ||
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
        `正在校验 ${activeModel.name}（${activeVariant.quantization}）${direct ? '实例 SSD' : 'Google Drive'} 权重…`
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
  const sourceItem = stageJob && gallery.find(item => item.modelId === stageJob.modelId &&
    item.variantId === stageJob.variantId && (item.id === stageJob.id || item.localPath === stageJob.localOutputPath));
  const sourceName = sourceItem?.modelName || models.find(m => m.id === stageJob?.modelId)?.name || stageJob?.modelId;
  const previous = stageJob && (stageJob.modelId !== activeModel.id || stageJob.variantId !== activeVariant.id);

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
    (f) => f.key !== 'editMode' && f.type !== 'textarea' && f.type !== 'image' && f.type !== 'audio' && f.type !== 'video'
  );

  const handleParamChange = (key: string, val: string | number | boolean) => {
    setDraftParams((prev) => ({ ...prev, [key]: val }));
  };

  const native = Boolean((window as unknown as {__TAURI_INTERNALS__?:unknown}).__TAURI_INTERNALS__);
  const [stagingError,setStagingError] = useState('');
  const [staging,setStaging] = useState(false);
  const [dragOverKey, setDragOverKey] = useState<string | null>(null);
  const stageKey = React.useRef(0);
  const [selecting,markSelecting]=useState('');
  const [ratios, setRatios] = useState<Record<string, number>>({});
  const ratio = ['refVideo','firstFrame','lastFrame','refImage'].map(k => ratios[k]).find(Boolean);
  const closestSize = ratio && (Math.abs(Math.log(ratio)) < 0.29 ? '768x768' : ratio > 1 ? '1280x720' : '720x1280');
  const readRatio = (key: string, kind: string, file: File, seq: number) => {
    if (activeModel.id !== 'minimax-h3' || !['image','video'].includes(kind)) return;
    const url = URL.createObjectURL(file);
    const save = (w:number,h:number) => {
      if (seq === stageKey.current && w && h) setRatios(prev => ({...prev,[key]:w/h}));
      URL.revokeObjectURL(url);
    };
    if (kind === 'video') {
      const video = document.createElement('video');
      video.preload = 'metadata';
      video.onloadedmetadata = () => save(video.videoWidth, video.videoHeight);
      video.onerror = () => save(0,0);
      video.src = url;
    } else {
      const image = new Image();
      image.onload = () => save(image.naturalWidth, image.naturalHeight);
      image.onerror = () => save(0,0);
      image.src = url;
    }
  };

  React.useEffect(() => {
    stageKey.current++;
    setRatios({});
    setStaging(false);
    setStagingError('');
    setDragOverKey(null);
  }, [activeModel.id, activeVariant.id, activeTaskId, backendMode]);

  const matchesMediaKind = (file: File, kind: string): boolean => {
    if (kind === 'image') {
      return /^image\/(png|jpeg|webp)$/i.test(file.type) || /\.(png|jpe?g|webp)$/i.test(file.name);
    }
    if (kind === 'video') return /\.mp4$/i.test(file.name);
    if (kind === 'audio') {
      return file.type.startsWith('audio/') || /\.(wav|flac|ogg|opus|mp3|m4a|aac)$/i.test(file.name);
    }
    return true;
  };

  const clearMediaSlot = (key: string) => {
    ++stageKey.current;
    setRatios(prev => ({...prev,[key]:0}));
    setStaging(false);
    setStagingError('');
    clearMediaPreview(key);
    handleParamChange(key, '');
  };

  const handleFileSelect = async (key: string, kind:string, list: FileList | null) => {
    const file=list?.[0];
    if (!file) return;
    markSelecting(key);
    setStagingError('');
    if (!matchesMediaKind(file, kind)) {
      setStagingError(kind === 'video' ? '请选择 MP4 视频。' : kind === 'image' ? '请拖入或选择 PNG / JPG / WebP 图片文件。' : '请拖入或选择 WAV / MP3 / FLAC 等音频文件。');
      return;
    }
    if (backendMode === 'mock') {
      handleParamChange(key, file.name);
      readRatio(key, kind, file, stageKey.current);
      if (kind === 'image') {
        setMediaPreview(key, URL.createObjectURL(file));
      }
      return;
    }
    const seq=++stageKey.current;
    setRatios(prev => ({...prev,[key]:0}));
    // Never accidentally submit an earlier selection after staging the replacement fails.
    handleParamChange(key,'');
    clearMediaPreview(key);
    setStagingError(''); setStaging(true);
    try {
      if (!native) throw new Error('浏览器预览请填写运行本地后端的设备上的绝对路径。');
      if (!file.size || file.size > 16 * 1024 * 1024) throw new Error('请选择非空且不超过 16 MiB 的素材。');
      const {invoke}=await import('@tauri-apps/api/core');
      const path=await invoke<string>('stage_input',new Uint8Array(await file.arrayBuffer()),{headers:{'x-bc-media-kind':kind}});
      if (seq === stageKey.current) {
        handleParamChange(key, path);
        readRatio(key, kind, file, seq);
        if (kind === 'image') {
          setMediaPreview(key, URL.createObjectURL(file));
        }
      }
    } catch(e) {if(seq===stageKey.current) setStagingError(typeof e==='string' ? e : e instanceof Error ? e.message : '素材暂存失败。');}
    finally {if(seq===stageKey.current) setStaging(false);}
  };

  const prompt = [draftParams.prompt, ...parts].filter(Boolean).join('，').trim();
  const swap = currentTask.id === 'ref2v' && ['face', 'person'].includes(String(draftParams.editMode));
  const missingRequired = (currentTask.id === 'ref2v' && !!draftParams.keepSourceAudio && !draftParams.refVideo) || (swap && (!draftParams.refImage || !draftParams.refVideo)) || shots.some(v => !v.prompt.trim()) ||
    (currentTask.id === 'flf2v' && !draftParams.firstFrame && !draftParams.lastFrame) ||
    (currentTask.id === 'ref2v' && !draftParams.refImage && !draftParams.refAudio && !draftParams.refVideo) ||
    primaryInputs.some(
    (f) => f.required && !(f.key === 'prompt' && (prompt || shots.length)) && !String(draftParams[f.key] ?? '').trim()
  );

  const generateBlockReason = trial && (!['t2v','i2v'].includes(currentTask.id) || shots.length)
    ? 'T4 实验仅支持单条文生或图生视频'
    : !workflowSupported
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
      {!selecting && stagingError && <p role="alert" className="rounded-2xl px-4 py-2 text-[14px]" style={{backgroundColor:'var(--danger-soft)',color:'var(--danger)'}}>{stagingError}</p>}
      <div className="bc-intro flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex items-center flex-wrap gap-2.5">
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

        </div>

        <div className="bc-tools flex flex-wrap items-center gap-2 w-full lg:w-auto">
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
            <span>查看 Drive 权重清单</span>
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
            环境安装在当前实例的 SSD。下载、权重校验和引擎启动耗时会随文件大小与网络变化。重试会优先复用已核验环境。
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
            {pipeline.overallStatus === 'error' &&
              <button type="button" className="block text-left font-semibold mb-1 underline" onClick={() => setNavPage('deploy')}>
                {pipeline.stages.find(s => s.status === 'error')?.label}失败 · 查看上次诊断
              </button>}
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

      {visual && backendMode === 'live' && <fieldset className="flex flex-wrap gap-2 items-center text-sm rounded-2xl border px-4 py-3"
        style={{background:'var(--bg-surface)',borderColor:'var(--border-default)'}}
        disabled={deployRunning || isPreparingCurrent || !!runningJob || !!queue.pending.length}>
        <strong className="mr-2">权重来源</strong>
        {(['drive','hf'] as const).map(s=><button type="button" key={s} aria-pressed={s===easySource}
          className="border rounded-full px-3 py-1.5 disabled:opacity-60"
          style={s===easySource?{background:'var(--accent)',color:'white'}:{}}
          onClick={()=>setEasySource(s)}>{s==='drive'?'Google Drive 加载':'Hugging Face 直拉'}</button>)}
        <span style={{color:'var(--text-secondary)'}}>{direct?'权重仅保留在实例 SSD，释放后需重新下载。':'使用已挂载的云端硬盘。'}成品备份单独设置。</span>
      </fieldset>}

      {/* 舒展双栏主体：取消任何内部小框滚动条，随页面自然流畅展开 */}
      <div className="bc-studio grid grid-cols-1 gap-4 items-start">
        {/* 左栏（占 6 列，宽敞舒展）：Manifest 驱动的参数创作面板 */}
        <section
          className="bc-edit rounded-[24px] border p-5 md:p-6 flex flex-col gap-5 shadow-[var(--shadow-xs)]"
          style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
        >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2.5 text-[17px] font-bold" style={{ color: 'var(--text-primary)' }}>
              <SlidersHorizontal className="w-5 h-5" style={{ color: 'var(--accent)' }} />
              <span>创作参数</span>
            </div>
            <span
              className="rounded-full px-2.5 py-0.5 text-[13px] font-semibold"
              style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-secondary)' }}
            >
              {activeVariant.quantization}
            </span>
          </div>

          {activeModel.id === 'wan-2.1' && colab.gpuTier === 'T4' && (
            <div className="rounded-xl p-3 text-sm bg-[var(--bg-subtle)]">
              T4 建议 1.3B · 480p · 3 秒 · 18 步。720p 耗时可能达到数小时。
              <button className="ml-2 underline" onClick={applyGpuPreset}>应用预设</button>
            </div>
          )}
          {currentTask.id === 'ref2v' && (
            <div className="space-y-2 rounded-xl p-3 text-sm bg-[var(--bg-subtle)]">
              <label>参考工作流 <select className="rounded-xl p-2 bg-[var(--bg-surface)]" value={String(draftParams.editMode || 'reference')}
                onChange={e => handleParamChange('editMode', e.target.value)}>
                {currentTask.inputs.find(i => i.key === 'editMode')?.options?.map(o =>
                  <option key={String(o.value)} value={String(o.value)}>{o.label}</option>)}
              </select></label>
              {swap && <><p>上传已获授权的源视频和目标人物照片，在提示词中描述要替换的人。结果为重新生成，动作和背景可能变化。</p>
                <p className="break-all text-xs select-text">BetterColab 改编 · MiniMax H3 Ref2VA · LoRA 来源<br/>
                  {draftParams.editMode === 'face' ? 'https://huggingface.co/UntMods/FaceSwap_MiniMaxH3_REF2VA · Apache 2.0' :
                    'https://huggingface.co/akatz-ai/MiniMax-H3-Character-Swap-LoRA · v1.5 · MiniMax H3 社区许可'}</p></>}
            </div>
          )}
          {backendMode === 'live' && currentTask.inputs.some(f => f.key === 'prompt') &&
            <LocalWriter key={activeModel.id + ':' + activeTaskId} prompt={String(draftParams.prompt ?? '')}
              apply={text => handleParamChange('prompt', text)} />}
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
                    htmlFor={'media-'+field.key}
                    tabIndex={0}
                    onKeyDown={e=>{if((e.key==='Enter'||e.key===' ')&&e.target===e.currentTarget){e.preventDefault();document.getElementById('media-'+field.key)?.click()}}}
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
                      id={'media-'+field.key} disabled={staging} type="file"
                      accept={field.type === 'image' ? 'image/png,image/jpeg,image/webp' : field.type === 'video' ? 'video/mp4' : 'audio/*'}
                      className="sr-only"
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
                  {selecting===field.key && staging && <p role="status" className="text-sm">正在读取素材…</p>}
                  {selecting===field.key && stagingError && <p role="alert" className="text-sm text-[var(--danger)]">{stagingError}</p>}
                </div>
              );
            })}
          </div>

          {activeModel.id === 'minimax-h3' && !!closestSize &&
            <button className="text-sm self-start underline" onClick={() => handleParamChange('resolution',closestSize)}>
              匹配素材最近比例 · {closestSize === '768x768' ? '方形' : closestSize === '720x1280' ? '竖屏' : '横屏'}
            </button>}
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
                          {field.options?.filter(opt=>!trial || field.key!=='resolution'||['512x288','288x512'].includes(String(opt.value))).map((opt) => (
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
                          max={trial && field.key==='durationSec'?3:trial && field.key==='steps'?18:field.max ?? 100}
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
                <div className="font-semibold break-all select-text" style={{ color: 'var(--text-primary)' }}>
                  本地保存位置 · <span className={privacyBlur ? 'privacy-blur' : ''}>{effectiveOutput || config.localOutputDir}</span>
                </div>
                <div style={{ color: 'var(--text-muted)' }}>
                  {native && <div className="flex flex-wrap gap-4 my-2 text-[var(--accent)]">
                    <button onClick={()=>void folder('choose','')}>更改目录</button>
                    <button onClick={()=>void folder('open',effectiveOutput||config.localOutputDir)}>打开目录</button>
                    <button onClick={()=>void folder('copy',effectiveOutput||config.localOutputDir)}>复制路径</button>
                  </div>}
                  {folderNotice && <p role="status" className="break-all">{folderNotice}</p>}
                  {folderDetails}
                  {config.backupToDrive ? 'Drive · 我的云端硬盘 / BetterColab / outputs / '+activeModel.id : '仅回传本地，下载完成前请保留实例'}
                </div>
              </div>
              <label className="inline-flex items-center gap-2 shrink-0 cursor-pointer font-semibold">
                <input
                  type="checkbox"
                  checked={config.backupToDrive}
                  onChange={(e) => updateConfig({ backupToDrive: e.target.checked })}
                  className="w-4 h-4 accent-[var(--accent)]"
                />
                <span>优先保存至 Drive</span>
              </label>
            </div>

            {backendMode === 'live' && activeModel.id === 'minimax-h3' && ['t2v','i2v'].includes(currentTask.id) &&
              <Storyboard shots={shots} change={setShots}/>}
            {backendMode === 'live' && !trial && <BatchSettings count={shots.length ? 1 : count} setCount={setCount} duration={shots.reduce((n,s)=>n+s.durationSec,0)}/>}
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
        <section className="bc-preview flex flex-col gap-4">
          <div
            className="rounded-[24px] border p-5 flex flex-col gap-3.5 min-h-[460px] shadow-[var(--shadow-xs)]"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
          >
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 text-[17px] font-bold" style={{ color: 'var(--text-primary)' }}>
                <Sparkles className="w-5 h-5" style={{ color: 'var(--accent)' }} />
                <span>生成预览</span>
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
                <span>{darkStage ? '浅色背景' : '深色背景'}</span>
              </button>
            </div>

            {/* 舞台画布 */}
            <div
              className={(!stageJob?"bc-empty ":"")+"flex-1 min-h-[360px] rounded-2xl border flex flex-col items-center justify-center p-6 relative overflow-hidden transition-colors"}
              style={{
                backgroundColor: darkStage ? 'var(--stage-dark)' : 'var(--stage-light)',
                borderColor: darkStage ? 'var(--stage-dark-border)' : 'var(--border-default)'
              }}
            >
              {!stageJob ? (
                <div className="text-center max-w-[440px] flex flex-col items-center gap-3">
                  <svg className="bc-art" aria-hidden="true" viewBox="0 0 220 135" width="192" height="118">
                    <defs>
                      <linearGradient id="front" x1="0" y1="0" x2="1" y2="1">
                        <stop stopColor="#72edff"/><stop offset=".43" stopColor="#6678fd"/><stop offset="1" stopColor="#be87fc"/>
                      </linearGradient>
                      <linearGradient id="back" x2=".3" y2="1"><stop stopColor="#99bdff" stopOpacity=".36"/><stop offset="1" stopColor="#6354dd" stopOpacity=".06"/></linearGradient>
                    </defs>
                    <g fill="url(#back)" stroke="#97aaff" strokeOpacity=".48">
                      <rect x="47" y="28" width="121" height="79" rx="12" transform="rotate(-17 107 67)"/>
                      <rect x="52" y="28" width="121" height="79" rx="12" transform="rotate(12 112 68)"/>
                    </g>
                    <rect x="54" y="38" width="117" height="78" rx="11" fill="#161a2e" stroke="url(#front)" strokeWidth="1.5"/>
                    <path d="M55 94Q83 56 108 84T170 72V105Q170 115 159 115H66Q55 115 55 105Z" fill="url(#front)" opacity=".54"/>
                    <path d="M55 102C92 117 120 54 170 90V105Q170 115 159 115H66Q55 115 55 105Z" fill="url(#front)"/>
                    <circle cx="84" cy="60" r="7" fill="#a4d6ff"/>
                    <path d="M169 10Q170 28 187 29Q170 30 169 48Q168 30 151 29Q168 28 169 10" fill="#bce6ff"/>
                    <path d="M36 73Q37 83 47 84Q37 85 36 95Q35 85 25 84Q35 83 36 73" fill="#958bff"/>
                  </svg>
                  <div
                    className="text-[18px] font-bold"
                    style={{ color: darkStage ? '#F8FAFC' : 'var(--text-primary)' }}
                  >
                    {backendMode === 'mock' || isModelLoaded
                      ? '创作台已就绪'
                      : isPreparingCurrent
                        ? '正在准备云端环境…'
                        : '等待连接云端'}
                  </div>
                  <p
                    className="text-[14px] leading-relaxed"
                    style={{ color: darkStage ? '#9AA0A6' : 'var(--text-secondary)' }}
                  >
                    {backendMode === 'mock' || isModelLoaded ? '填写提示词后开始生成，成品将在这里显示。' :
                      isPreparingCurrent ? '部署完成后即可生成。' : '可先填写提示词，再点击「一键连卡并配齐环境」。'}
                  </p>
                </div>
              ) : stageJob.status === 'running' || stageJob.status === 'downloading_result' ? (
                <div className="w-full max-w-[480px] flex flex-col gap-4 text-center">
                  <div
                    className="text-[18px] font-bold"
                    style={{ color: darkStage ? '#F8FAFC' : 'var(--text-primary)' }}
                  >
                    {sourceName} · {stageJob.status==='downloading_result'?'已生成 · 回传中':'正在云端生成'} · {Math.round(stageJob.progress)}%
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
                    {stageJob.stepLabel} · 已耗时 {formatElapsedSeconds(stageJob.startedAt ?? stageJob.createdAt, nowMs)}
                    {stageJob.etaSeconds ? ` · 采样约剩 ${Math.ceil(stageJob.etaSeconds / 60)} 分钟` : ''}
                  </div>
                  {stageJob.progress < 18 && (
                    <div
                      className="rounded-xl px-3.5 py-2 text-[13px] leading-relaxed"
                      style={{
                        backgroundColor: darkStage ? 'rgba(255,255,255,0.08)' : 'var(--accent-soft)',
                        color: darkStage ? '#CBD5E1' : 'var(--accent-on-soft)'
                      }}
                    >
                      首次出片需从{direct?'实例 SSD':' Drive '}加载大模型进内存（约 2～4 分钟），期间显存会逐步爬升，属正常预热过程，同会话后续生成将大幅提速。
                    </div>
                  )}
                  <button
                    type="button"
                    disabled={stageJob.status!=='running' || !!queue.recovery}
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
                        {previous && '上一作品 · '}{sourceName} · {stageJob.variantId} · {stageJob.outputType.toUpperCase()} 成品预览
                      </span>
                      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/25 px-3 py-1 text-[13px] font-semibold text-emerald-200">
                        <CheckCircle2 className="w-4 h-4" />
                        <span>已回传本地</span>
                      </span>
                    </div>

                    <StageMediaPreview
                      key={stageJob.id} localPath={stageJob.localOutputPath}
                      outputType={stageJob.outputType}
                      privacyBlur={privacyBlur}
                    />

                    <div className="py-1">
                      <div className="text-[17px] font-bold mb-1">
                        任务 {stageJob.id} 渲染完成
                      </div>
                      <div className="text-xs text-slate-300 mb-1">
                        {stageJob.taskId} · 种子 {stageJob.params.seed ?? '未记录'}
                        {stageJob.elapsedSeconds ? ' · 实耗 ' + Math.ceil(stageJob.elapsedSeconds / 60) + ' 分钟' : ''}
                      </div>
                      <div className="text-[13px] text-slate-200 line-clamp-2 max-w-[560px]">
                        提示词：{String(stageJob.params.prompt ?? stageJob.params.text ?? '')}
                      </div>
                    </div>

                    <div className="text-[13px] font-mono text-slate-200/90 flex flex-wrap items-center justify-between gap-2 bg-black/25 rounded-xl px-3.5 py-2.5">
                      <span className="truncate">{stageJob.localOutputPath}</span>
                      {stageJob.driveBackupPath && (
                        <span className="text-emerald-300 shrink-0" title={stageJob.driveBackupPath}>Drive 已校验</span>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-end gap-2">
                    <button
                      type="button"
                      onClick={()=>void folder('open',stageJob?.localOutputPath?.replace(/[\\/][^\\/]+$/, '') || effectiveOutput || config.localOutputDir)}
                      className="inline-flex items-center gap-1.5 rounded-full px-5 py-2 text-[14px] font-semibold text-white"
                      style={{ backgroundColor: 'var(--accent)' }}
                    >
                      <FolderOpen className="w-4 h-4" />
                      <span>打开本地成品目录</span>
                    </button>
                    <button className="text-sm underline" onClick={()=>void folder('copy',stageJob?.localOutputPath?.replace(/[\\/][^\\/]+$/, '') || effectiveOutput || config.localOutputDir)}>复制目录</button>
                    {folderNotice && <p role="status" className="text-sm break-all">{folderNotice}</p>}
                    {folderDetails}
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
