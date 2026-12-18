import { GPU_TIER_SPECS } from '../data/catalog';
import type { ConcreteGpuTier, GpuTier } from '../types/bettercolab';

export interface ConnectPhaseInfo {
  step: 1 | 2 | 3 | 4;
  cardAcquired: boolean;
  headline: string;
  detail: string;
  percent: number;
  needsDriveBrowserApproval: boolean;
}

const GPU_PRIORITY: ConcreteGpuTier[] = ['T4', 'L4', 'A100_40G', 'A100_80G', 'H100', 'G4'];

export function parseConnectPhase(
  progress: string,
  gpuShortName: string,
  hasDrivePrompt = false
): ConnectPhaseInfo {
  const clean = progress.trim();

  if (/SSH|主机密钥|初始监控|监控响应/i.test(clean)) {
    return {
      step: 4,
      cardAcquired: true,
      headline: `已抢到 ${gpuShortName} · 建立 SSH 隧道`,
      detail: clean || '正在固定主机密钥并验证本地安全隧道…',
      percent: 88,
      needsDriveBrowserApproval: false
    };
  }

  if (hasDrivePrompt || /Google Drive|Drive 授权|Drive 挂载/i.test(clean)) {
    return {
      step: 3,
      cardAcquired: true,
      headline: `已抢到 ${gpuShortName} · 挂载 Drive`,
      detail: clean || '正在挂载 Google Drive 权重目录…',
      percent: 70,
      needsDriveBrowserApproval: hasDrivePrompt || /浏览器|授权页|确认 Drive/i.test(clean)
    };
  }

  if (/已收到实例|等待内核|启动 Python 内核|核实显卡/i.test(clean)) {
    return {
      step: 2,
      cardAcquired: true,
      headline: `已抢到 ${gpuShortName} · 启动内核`,
      detail: clean || '实例已分配，正在等待 Python 内核与显卡核验…',
      percent: 45,
      needsDriveBrowserApproval: false
    };
  }

  return {
    step: 1,
    cardAcquired: false,
    headline: `正在向 Google 申请 ${gpuShortName}`,
    detail: clean || '正在核验 CU 额度并向 Google 排队申请实例…',
    percent: 18,
    needsDriveBrowserApproval: false
  };
}

export function buildFallbackGpuQueue(primaryTier: GpuTier, minVramGb: number): ConcreteGpuTier[] {
  const eligible = GPU_PRIORITY.filter((t) => GPU_TIER_SPECS[t].vramGb >= minVramGb);
  const pool = eligible.length > 0 ? eligible : (['G4'] as ConcreteGpuTier[]);
  const sortedByCost = [...pool].sort(
    (a, b) => GPU_TIER_SPECS[a].cuPerHour - GPU_TIER_SPECS[b].cuPerHour
  );

  if (primaryTier === 'AUTO') {
    return sortedByCost.slice(0, 3);
  }

  const rest = sortedByCost.filter((t) => t !== primaryTier);
  return [primaryTier, ...rest].slice(0, 3);
}
