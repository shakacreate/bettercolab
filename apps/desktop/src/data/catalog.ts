import bundledCatalog from '../../../../shared/recipes/catalog.v1.json';
import type {
  ConcreteGpuTier,
  GalleryItem,
  ModelManifest,
  ModelVariant,
  VerifyReport
} from '../types/bettercolab';

export const GPU_TIER_SPECS: Record<
  ConcreteGpuTier,
  {
    label: string;
    shortName: string;
    vramGb: number;
    ramGb: number;
    cuPerHour: number;
    badge: string;
  }
> = {
  T4: {
    label: 'NVIDIA T4 · 16 GB 显存',
    shortName: 'T4 16G',
    vramGb: 16,
    ramGb: 51,
    cuPerHour: 1.9,
    badge: '入门轻量'
  },
  L4: {
    label: 'NVIDIA L4 · 24 GB 显存',
    shortName: 'L4 24G',
    vramGb: 24,
    ramGb: 53,
    cuPerHour: 4.8,
    badge: '高性价比'
  },
  A100_40G: {
    label: 'NVIDIA A100 · 40 GB 显存',
    shortName: 'A100 40G',
    vramGb: 40,
    ramGb: 83.5,
    cuPerHour: 11.7,
    badge: '视频主力'
  },
  A100_80G: {
    label: 'NVIDIA A100 · 80 GB 显存',
    shortName: 'A100 80G',
    vramGb: 80,
    ramGb: 167,
    cuPerHour: 15.2,
    badge: '超大显存'
  },
  H100: {
    label: 'NVIDIA H100 · 80 GB 显存',
    shortName: 'H100 80G',
    vramGb: 80,
    ramGb: 176,
    cuPerHour: 19.6,
    badge: '极速旗舰'
  },
  G4: {
    label: 'NVIDIA RTX PRO 6000 G4 · 96 GB',
    shortName: 'G4 96G',
    vramGb: 96,
    ramGb: 176,
    cuPerHour: 22.0,
    badge: '多模型共驻'
  }
};

// One recipe source for both the offline preview and the bundled controllers.
export const CATALOG_MODELS = bundledCatalog.models as ModelManifest[];

// 仅以下模型已内置可信 ComfyUI API 推理图，支持首版单场景端到端部署出片。
export const BUILTIN_WORKFLOW_MODEL_IDS = new Set(['minimax-h3', 'wan-2.1', 'qwen-image-2.1', 'flux-1-dev', 'wan-2.2', 'wan-2.2-14b', 'flux-2-klein', 'flux-kontext', 'ace-step-1.5', 'cosyvoice-2']);

export function hasBuiltinWorkflow(modelId: string): boolean {
  return BUILTIN_WORKFLOW_MODEL_IDS.has(modelId);
}

export function buildVerifyReport(
  modelId: string,
  variant: ModelVariant,
  mode: 'all_verified' | 'partial_broken' | 'all_missing'
): VerifyReport {
  const files = variant.files.map((file, idx) => {
    if (mode === 'all_verified') {
      return {
        fileId: file.id,
        filename: file.filename,
        drivePath: `MyDrive/BetterColab/models/${file.driveRelativePath}`,
        expectedBytes: file.sizeBytes,
        actualBytes: file.sizeBytes,
        hasPartFile: false,
        status: 'verified' as const
      };
    }

    if (mode === 'partial_broken') {
      if (idx === 0) {
        // 模拟大文件下了 71% 就中断且残留 .part
        return {
          fileId: file.id,
          filename: file.filename,
          drivePath: `MyDrive/BetterColab/models/${file.driveRelativePath}`,
          expectedBytes: file.sizeBytes,
          actualBytes: Math.floor(file.sizeBytes * 0.71),
          hasPartFile: true,
          status: 'partial_residual' as const
        };
      }
      if (idx === 3) {
        // 模拟缺少音频编解码权重文件
        return {
          fileId: file.id,
          filename: file.filename,
          drivePath: `MyDrive/BetterColab/models/${file.driveRelativePath}`,
          expectedBytes: file.sizeBytes,
          actualBytes: 0,
          hasPartFile: false,
          status: 'missing' as const
        };
      }
      return {
        fileId: file.id,
        filename: file.filename,
        drivePath: `MyDrive/BetterColab/models/${file.driveRelativePath}`,
        expectedBytes: file.sizeBytes,
        actualBytes: file.sizeBytes,
        hasPartFile: false,
        status: 'verified' as const
      };
    }

    return {
      fileId: file.id,
      filename: file.filename,
      drivePath: `MyDrive/BetterColab/models/${file.driveRelativePath}`,
      expectedBytes: file.sizeBytes,
      actualBytes: 0,
      hasPartFile: false,
      status: 'missing' as const
    };
  });

  const verifiedCount = files.filter((f) => f.status === 'verified').length;
  const missingBytes = files.reduce(
    (sum, f) => sum + (f.status === 'verified' ? 0 : Math.max(0, f.expectedBytes - f.actualBytes)),
    0
  );
  const passed = files.length > 0 && verifiedCount === files.length;

  return {
    modelId,
    variantId: variant.id,
    passed,
    verifiedCount,
    totalCount: files.length,
    missingBytes,
    checkedAt: new Date().toISOString(),
    blockReason: passed
      ? undefined
      : `检测到 ${files.length - verifiedCount}/${files.length} 个文件未通过字节级完整性校验，Manifest Gate 已强行阻断进入部署阶段。`,
    files
  };
}

export function createInitialVerifyMap(): Record<string, Record<string, VerifyReport>> {
  const map: Record<string, Record<string, VerifyReport>> = {};
  for (const model of CATALOG_MODELS) {
    map[model.id] = {};
    for (const variant of model.variants) {
      if (model.id === 'minimax-h3' && variant.id === 'int8') {
        map[model.id][variant.id] = buildVerifyReport(model.id, variant, 'all_verified');
      } else if (model.id === 'minimax-h3' && variant.id === 'fp8') {
        // 故意预置为缺 2 个文件 + .part 残留，让用户能直接体验强校验阻断和仅断点续传
        map[model.id][variant.id] = buildVerifyReport(model.id, variant, 'partial_broken');
      } else if (model.id === 'qwen-image-2.1' && variant.id === model.variants[0].id) {
        map[model.id][variant.id] = buildVerifyReport(model.id, variant, 'all_verified');
      } else if (model.id === 'cosyvoice-2' && variant.id === 'fp16') {
        map[model.id][variant.id] = buildVerifyReport(model.id, variant, 'all_verified');
      } else {
        map[model.id][variant.id] = buildVerifyReport(model.id, variant, 'all_missing');
      }
    }
  }
  return map;
}

export const INITIAL_GALLERY_ITEMS: GalleryItem[] = [
  {
    id: 'gal-001',
    modelId: 'minimax-h3',
    modelName: 'MiniMax H3',
    variantId: 'int8',
    taskId: 't2v',
    recipeVersion: '2026.12.1-pinned',
    outputType: 'video',
    localPath: 'D:\\BetterColab\\Outputs\\20261217_minimax-h3_seed88421.mp4',
    driveBackedUp: true,
    driveBackupPath: 'MyDrive/BetterColab/outputs/minimax-h3/20261217_minimax-h3_seed88421.mp4',
    accentGradient: 'linear-gradient(135deg, #1E3A8A 0%, #0F172A 55%, #7C2D12 100%)',
    params: {
      prompt: '黄昏海边悬崖灯塔，海浪拍打礁石，摄影机缓慢环绕航拍，伴随着海风声与深沉大提琴配乐',
      resolution: '1280x720',
      durationSec: 6,
      steps: 28,
      withAudio: true,
      seed: 88421
    },
    createdAt: '2026-12-17T16:12:00+08:00'
  },
  {
    id: 'gal-002',
    modelId: 'qwen-image-2.1',
    modelName: 'Qwen-Image 2.1',
    variantId: 'fp8',
    taskId: 't2i',
    recipeVersion: '2026.12.0-pinned',
    outputType: 'image',
    localPath: 'D:\\BetterColab\\Outputs\\20261217_qwen-image-2.1_seed31902.png',
    driveBackedUp: false,
    accentGradient: 'linear-gradient(135deg, #065F46 0%, #115E59 50%, #1D4ED8 100%)',
    params: {
      prompt: '赛博江南古镇水乡海报，灯笼倒映在青石板水面，上方手写毛笔大字「烟雨入画」，电影级体积光',
      aspect: '1344x768',
      steps: 25,
      cfg: 4.0
    },
    createdAt: '2026-12-17T15:35:00+08:00'
  },
  {
    id: 'gal-003',
    modelId: 'cosyvoice-2',
    modelName: 'CosyVoice 2',
    variantId: 'fp16',
    taskId: 'tts',
    recipeVersion: '2026.11.1-pinned',
    outputType: 'audio',
    localPath: 'D:\\BetterColab\\Outputs\\20261217_cosyvoice-2_zh-warm.wav',
    driveBackedUp: true,
    driveBackupPath: 'MyDrive/BetterColab/outputs/cosyvoice-2/20261217_cosyvoice-2_zh-warm.wav',
    accentGradient: 'linear-gradient(135deg, #4338CA 0%, #6D28D9 60%, #0EA5E9 100%)',
    params: {
      text: '欢迎使用 BetterColab，本地一键掌控云端算力，权重校验全部通过后再出发。',
      voiceStyle: 'zh-female-warm',
      speed: 1.0
    },
    createdAt: '2026-12-17T14:20:00+08:00'
  }
];

export function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B';
  const gb = bytes / (1024 * 1024 * 1024);
  if (gb >= 1) return `${gb.toFixed(2)} GB`;
  const mb = bytes / (1024 * 1024);
  if (mb >= 1) return `${mb.toFixed(1)} MB`;
  const kb = bytes / 1024;
  return bytes < 1024 ? `${bytes} B` : `${kb.toFixed(0)} KB`;
}

export function getCompatibility(
  minVramGb: number,
  gpuTier: ConcreteGpuTier
): { level: 'ok' | 'warn' | 'bad'; label: string } {
  const cardVram = GPU_TIER_SPECS[gpuTier].vramGb;
  if (cardVram >= minVramGb + 4) {
    return { level: 'ok', label: `${GPU_TIER_SPECS[gpuTier].shortName} 充裕流畅` };
  }
  if (cardVram >= minVramGb) {
    return { level: 'warn', label: `${GPU_TIER_SPECS[gpuTier].shortName} 可跑(建议预设)` };
  }
  return { level: 'bad', label: `显存不足(需 ${minVramGb}GB)` };
}
