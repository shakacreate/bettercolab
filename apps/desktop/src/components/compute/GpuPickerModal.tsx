import React, { useEffect, useState } from 'react';
import { CheckCircle2, Cpu, Gauge, ShieldAlert, Sparkles, X, Zap } from 'lucide-react';
import { GPU_TIER_SPECS, getCompatibility } from '../../data/catalog';
import { useApp } from '../../store/AppContext';
import type { ConcreteGpuTier } from '../../types/bettercolab';
import { buildFallbackGpuQueue } from '../../utils/connectStage';

const GPU_ORDER: ConcreteGpuTier[] = ['T4', 'L4', 'A100_40G', 'A100_80G', 'H100', 'G4'];

export const GpuPickerModal: React.FC = () => {
  const {
    gpuPickerOpen,
    setGpuPickerOpen,
    colab,
    config,
    backendMode,
    selectGpuTier,
    replaceIdleGpu, jobs, queue, switchingModel, preparingEnv, pipeline, downloadProgress, verifyingTarget,
    retryConnectColab,
    autoFallbackGpu,
    setAutoFallbackGpu,
    activeModel,
    activeVariant
  } = useApp();

  const preferred = colab.state === 'connected' ? colab.gpuTier : config.preferredGpuTier;
  const currentGpu = (preferred === 'AUTO' ? 'A100_40G' : preferred) as ConcreteGpuTier;
  const [draftTier, setDraftTier] = useState<ConcreteGpuTier>(currentGpu);
  const [confirmTier, setConfirmTier] = useState<ConcreteGpuTier | null>(null);

  useEffect(() => {
    if (gpuPickerOpen) {
      setDraftTier(currentGpu);
      setConfirmTier(null);
    }
  }, [gpuPickerOpen, currentGpu]);

  if (!gpuPickerOpen) return null;

  const isConnected = colab.state === 'connected';
  const replacing = isConnected && backendMode === 'live' && currentGpu !== draftTier;
  const busy = preparingEnv || switchingModel || pipeline.overallStatus === 'running' ||
    Boolean(downloadProgress || verifyingTarget || queue.releasing || queue.pending.length || queue.recovery) ||
    jobs.some(j => ['queued','running','downloading_result'].includes(j.status));
  const fallbackQueue = buildFallbackGpuQueue(draftTier, activeVariant.minVramGb);

  const handleConfirm = async (alsoConnect: boolean, onlyConnect = false) => {
    selectGpuTier(draftTier);
    setGpuPickerOpen(false);
    if (alsoConnect) {
      await retryConnectColab(draftTier, onlyConnect);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-end md:items-center justify-center bg-slate-900/40 backdrop-blur-[2px] md:p-4"
      onClick={() => setGpuPickerOpen(false)}
    >
      <div
        className="w-full md:max-w-[820px] max-h-[90vh] rounded-t-3xl md:rounded-[28px] border shadow-[var(--shadow-md)] flex flex-col overflow-hidden"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
        onClick={(e) => e.stopPropagation()}
      >
        {/* 手机顶部拖拽指示条 */}
        <div className="flex justify-center pt-2.5 md:hidden">
          <div className="w-12 h-1.5 rounded-full" style={{ backgroundColor: 'var(--border-strong)' }} />
        </div>

        {/* 标题栏 */}
        <div
          className="px-5 md:px-7 py-4 md:py-5 border-b flex items-center justify-between gap-4"
          style={{ borderColor: 'var(--border-default)' }}
        >
          <div className="flex items-center gap-3">
            <div
              className="w-10 h-10 rounded-full flex items-center justify-center shrink-0"
              style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent)' }}
            >
              <Cpu className="w-5 h-5" />
            </div>
            <div>
              <h2 className="text-[19px] md:text-[20px] font-bold" style={{ color: 'var(--text-primary)' }}>
                选择 Colab 云端算力卡
              </h2>
              <p className="text-[13px] md:text-[14px]" style={{ color: 'var(--text-secondary)' }}>
                已按当前模型「{activeModel.name} · {activeVariant.quantization}」（需 {activeVariant.minVramGb}GB 显存）实时评估适配度
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={() => setGpuPickerOpen(false)}
            className="w-9 h-9 rounded-full flex items-center justify-center hover:bg-[var(--bg-subtle)] shrink-0"
            style={{ color: 'var(--text-muted)' }}
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* 显卡卡片网格 */}
        <div className="p-4 md:p-6 overflow-y-auto grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3.5">
          {GPU_ORDER.map((tier) => {
            const spec = GPU_TIER_SPECS[tier];
            const compat = getCompatibility(activeVariant.minVramGb, tier);
            const selected = draftTier === tier;
            const estHours = Math.max(0.1, colab.cuRemaining / spec.cuPerHour).toFixed(1);
            const vramRatio = Math.round((spec.vramGb / 96) * 100);

            return (
              <button
                key={tier}
                type="button"
                onClick={() => {setDraftTier(tier); setConfirmTier(null);}}
                className="text-left rounded-[22px] border-2 p-4 flex flex-col gap-3 transition-all hover:shadow-[var(--shadow-sm)]"
                style={{
                  backgroundColor: selected ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                  borderColor: selected ? 'var(--accent)' : 'var(--border-default)'
                }}
              >
                {/* 头部型号与选中标记 */}
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="text-[17px] font-bold" style={{ color: 'var(--text-primary)' }}>
                      {spec.shortName}
                    </div>
                    <div className="text-[13px] font-medium" style={{ color: 'var(--text-muted)' }}>
                      {spec.badge}
                    </div>
                  </div>
                  {selected ? (
                    <CheckCircle2 className="w-5 h-5 shrink-0" style={{ color: 'var(--accent)' }} />
                  ) : (
                    <span
                      className="rounded-full px-2 py-0.5 text-[12px] font-semibold"
                      style={{ backgroundColor: 'var(--bg-surface)', color: 'var(--text-secondary)' }}
                    >
                      {spec.cuPerHour} CU/h
                    </span>
                  )}
                </div>

                {/* 显存容量条 */}
                <div className="flex flex-col gap-1.5">
                  <div className="flex items-baseline justify-between text-[13px]">
                    <span style={{ color: 'var(--text-secondary)' }}>显存 / 系统内存</span>
                    <span className="font-bold tabular-nums" style={{ color: 'var(--text-primary)' }}>
                      {spec.vramGb}G / {spec.ramGb}G
                    </span>
                  </div>
                  <div className="w-full h-2 rounded-full overflow-hidden bg-white/80">
                    <div
                      className="h-full rounded-full"
                      style={{
                        width: `${vramRatio}%`,
                        backgroundColor:
                          compat.level === 'ok'
                            ? 'var(--ok)'
                            : compat.level === 'warn'
                              ? 'var(--warn)'
                              : 'var(--danger)'
                      }}
                    />
                  </div>
                </div>

                {/* 算力预算 & 适配评估 */}
                <div className="flex items-center justify-between gap-2 pt-1 text-[13px]">
                  <span
                    className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-semibold"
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
                    {compat.level === 'bad' ? (
                      <ShieldAlert className="w-3.5 h-3.5" />
                    ) : (
                      <Sparkles className="w-3.5 h-3.5" />
                    )}
                    <span>
                      {compat.level === 'ok' ? '充裕流畅' : compat.level === 'warn' ? '可跑(需预设)' : '显存不足'}
                    </span>
                  </span>

                  <span className="inline-flex items-center gap-1 tabular-nums" style={{ color: 'var(--text-muted)' }}>
                    <Gauge className="w-3.5 h-3.5" />
                    <span>约跑 {estHours}h</span>
                  </span>
                </div>
              </button>
            );
          })}
        </div>

        {/* 智能备选顺延开关条 */}
        <div
          className="mx-4 md:mx-6 mb-3 rounded-2xl border px-4 py-3 flex items-center justify-between gap-3"
          style={{ backgroundColor: 'var(--bg-subtle)', borderColor: 'var(--border-default)' }}
        >
          <div className="min-w-0">
            <div className="text-[13px] font-semibold" style={{ color: 'var(--text-primary)' }}>
              {draftTier === 'T4' ? 'T4 仅尝试标准实例，实际费率由 Google 决定' : '明确缺卡且尚未分配时自动顺延备选卡'}
            </div>
            <div className="text-[12px] truncate" style={{ color: 'var(--text-muted)' }}>
              {draftTier === 'T4' ? '不自动切换至其他卡。选择 T4 不保证免费。' : autoFallbackGpu
                ? `顺延队列：${fallbackQueue.map((t) => GPU_TIER_SPECS[t].shortName).join(' → ')}（自动跳过显存不足，绝不降级 CPU）`
                : '只申请所选显卡。分配超时后核对实例和费率，确认未分配才重试一次。'}
            </div>
          </div>
          <label className="inline-flex items-center gap-2 shrink-0 cursor-pointer select-none">
            <input
              type="checkbox"
              disabled={draftTier === 'T4'} checked={draftTier !== 'T4' && autoFallbackGpu}
              onChange={(e) => setAutoFallbackGpu(e.target.checked)}
              className="w-4 h-4 accent-[var(--accent)]"
            />
            <span className="text-[13px] font-semibold" style={{ color: 'var(--text-secondary)' }}>
              {draftTier !== 'T4' && autoFallbackGpu ? '已开启' : '已关闭'}
            </span>
          </label>
        </div>

        {/* 底部 Google 风格药丸按钮 */}
        <div
          className="px-5 md:px-7 py-4 border-t flex flex-wrap items-center justify-between gap-3"
          style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
        >
          <div className="text-[13px]" style={{ color: 'var(--text-secondary)' }}>
            已选：<strong>{GPU_TIER_SPECS[draftTier].label}</strong> · 剩余 {colab.cuRemaining.toFixed(1)} CU
          </div>

          <div className="flex items-center gap-2.5 ml-auto">
            <button
              type="button"
              onClick={() => setGpuPickerOpen(false)}
              className="rounded-full px-5 py-2.5 text-[14px] font-semibold hover:bg-[var(--bg-subtle)]"
              style={{ color: 'var(--accent)' }}
            >
              取消
            </button>

            {replacing && <button type="button" disabled={busy} className="text-[13px] rounded-full border px-3 py-2 disabled:opacity-60"
              style={{color:'var(--danger)', borderColor:'var(--danger-border)'}}
              onClick={() => {
                if (confirmTier !== draftTier) {setConfirmTier(draftTier); return;}
                setGpuPickerOpen(false);
                void replaceIdleGpu(draftTier);
              }}>
              {busy ? '任务结束后可换卡' : confirmTier === draftTier
                ? '确认释放旧卡，新卡可能无货' : '释放当前卡并连接 ' + GPU_TIER_SPECS[draftTier].shortName}
            </button>}
            {!isConnected && <button type="button" className="text-xs" disabled={colab.state === 'connecting' || preparingEnv}
              onClick={() => handleConfirm(true, true)}>仅连卡（不加载模型）</button>}
            <button
              type="button"
              disabled={colab.state === 'connecting' || preparingEnv}
              onClick={() => handleConfirm(!isConnected)}
              className="inline-flex items-center gap-2 rounded-full px-6 py-2.5 text-[14px] font-semibold text-white shadow-sm transition-colors"
              style={{ backgroundColor: 'var(--accent)' }}
            >
              <Zap className="w-4 h-4" />
              <span>{colab.state === 'connecting' ? '请先取消正在进行的连接' : isConnected ? (backendMode === 'live' ? '保存下次连接的卡型' : '确认切换此算力卡') : '连接显卡并准备可用引擎'}</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
