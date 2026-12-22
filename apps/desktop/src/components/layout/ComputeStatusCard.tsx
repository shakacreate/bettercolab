import React from 'react';
import { ArrowLeftRight, Cpu, Power, ShieldCheck, Zap } from 'lucide-react';
import { GPU_TIER_SPECS, hasBuiltinWorkflow } from '../../data/catalog';
import { useApp } from '../../store/AppContext';
import type { ConcreteGpuTier } from '../../types/bettercolab';
import { parseConnectPhase } from '../../utils/connectStage';

function Sparkline({ values, max }: { values: number[]; max: number }) {
  if (values.length < 2 || max <= 0) return null;
  const width = 220;
  const height = 42;
  const pts = values.map((v, idx) => {
    const x = (idx / (values.length - 1)) * width;
    const clamped = Math.max(0, Math.min(max, v));
    const y = height - (clamped / max) * (height - 6) - 3;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const linePath = `M ${pts.join(' L ')}`;
  const areaPath = `${linePath} L ${width},${height} L 0,${height} Z`;

  return (
    <svg viewBox={`0 0 ${width} ${height}`} className="w-full h-[42px] overflow-visible">
      <defs>
        <linearGradient id="vram-area" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="var(--accent)" stopOpacity="0.22" />
          <stop offset="100%" stopColor="var(--accent)" stopOpacity="0.01" />
        </linearGradient>
      </defs>
      <path d={areaPath} fill="url(#vram-area)" />
      <path
        d={linePath}
        fill="none"
        stroke="var(--accent)"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export const ComputeStatusCard: React.FC = () => {
  const {
    colab, jobs, pipeline,
    connectionProgress,
    vramHistory,
    privacyBlur,
    setGpuPickerOpen,
    connectColab,
    disconnectColab,
    retryConnectColab,
    connectionFailure,
    cancellingConnection,
    activeModel,
    activeVariant,
    preparingEnv,
    autoConnectAndPrepare
  } = useApp();
  const {language,professional,cloudBusy} = useApp();

  const isConnected = colab.state === 'connected';
  const isConnecting = colab.state === 'connecting';
  const isError = colab.state === 'error';
  const currentGpu = (colab.gpuTier === 'AUTO' ? 'A100_40G' : colab.gpuTier) as ConcreteGpuTier;
  const spec = GPU_TIER_SPECS[currentGpu];
  const connectPhase = parseConnectPhase(connectionProgress, spec.shortName, Boolean(colab.drivePromptId));
  const stepLabels = ['申请卡', '启内核', '挂Drive', '建隧道'] as const;

  const vramPct = colab.vramTotalGb > 0 ? Math.min(100, (colab.vramUsedGb / colab.vramTotalGb) * 100) : 0;
  const drivePct = colab.driveTotalGb > 0 ? Math.min(100, (colab.driveUsedGb / colab.driveTotalGb) * 100) : 0;

  const idleMin = Math.floor(colab.idleRemainingSeconds / 60);
  const idleSec = colab.idleRemainingSeconds % 60;
  const activeWork = preparingEnv || pipeline.overallStatus === 'running' ||
    jobs.some(j => j.status === 'running' || j.status === 'downloading_result');
  const idleLabel = activeWork ? '任务中暂停' : `${String(idleMin).padStart(2, '0')}:${String(idleSec).padStart(2, '0')}`;

  return (
    <div
      className="rounded-3xl border p-4 flex flex-col gap-3.5 shadow-[var(--shadow-xs)]"
      style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
    >
      {/* 状态标题（录屏打码开关统一收口至顶栏右上角） */}
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <span
            className="inline-block w-2.5 h-2.5 rounded-full shrink-0"
            style={{
              backgroundColor: isConnected
                ? 'var(--ok)'
                : isConnecting
                  ? connectPhase.cardAcquired
                    ? 'var(--ok)'
                    : 'var(--warn)'
                  : isError
                    ? 'var(--danger)'
                    : 'var(--text-muted)'
            }}
          />
          <span
            className="text-[14px] font-semibold truncate"
            style={{ color: isError ? 'var(--danger)' : 'var(--text-primary)' }}
          >
            {isConnected
              ? '云端算力在线'
              : isConnecting
                ? connectPhase.cardAcquired
                  ? `已抢到 ${spec.shortName}（${connectPhase.step}/4）`
                  : '申请显卡中（1/4）'
                : isError
                  ? '连接未完成'
                  : '云端实例未连接'}
          </span>
        </div>
      </div>

      {!isConnecting && !isConnected && connectionFailure && (
        <div role="alert" className="rounded-xl border px-3 py-2 text-[13px] leading-5 break-words"
          style={{ color: 'var(--danger)', borderColor: 'var(--danger-border)', backgroundColor: 'var(--danger-soft)' }}>
          {connectionFailure}
        </div>
      )}
      {isConnecting && !cancellingConnection && (
        <div
          role="status"
          className="rounded-2xl border px-3 py-2.5 flex flex-col gap-2"
          style={{
            backgroundColor: connectPhase.cardAcquired ? 'var(--ok-soft)' : 'var(--bg-subtle)',
            borderColor: connectPhase.cardAcquired ? 'var(--ok-border, var(--border-default))' : 'var(--border-default)'
          }}
        >
          <div className="flex items-center justify-between gap-2">
            <span
              className="text-[12px] font-bold truncate"
              style={{ color: connectPhase.cardAcquired ? 'var(--ok)' : 'var(--text-primary)' }}
            >
              {connectPhase.headline}
            </span>
            <span className="text-[11px] font-semibold tabular-nums shrink-0" style={{ color: 'var(--text-muted)' }}>
              {connectPhase.step}/4
            </span>
          </div>

          <div className="grid grid-cols-4 gap-1">
            {stepLabels.map((lbl, idx) => {
              const stepNum = idx + 1;
              const done = stepNum < connectPhase.step;
              const active = stepNum === connectPhase.step;
              return (
                <div key={lbl} className="flex flex-col gap-1">
                  <div
                    className="h-1.5 rounded-full transition-all"
                    style={{
                      backgroundColor: done
                        ? 'var(--ok)'
                        : active
                          ? connectPhase.cardAcquired
                            ? 'var(--ok)'
                            : 'var(--accent)'
                          : 'var(--border-default)'
                    }}
                  />
                  <span
                    className="text-[10px] text-center truncate"
                    style={{
                      color: active || done ? 'var(--text-primary)' : 'var(--text-muted)',
                      fontWeight: active ? 700 : 500
                    }}
                  >
                    {lbl}
                  </span>
                </div>
              );
            })}
          </div>

          <p
            className={`text-[12px] leading-4 ${privacyBlur ? 'privacy-blur' : ''}`}
            style={{ color: 'var(--text-secondary)' }}
          >
            {connectPhase.detail}
          </p>

          {connectPhase.step === 3 && (
            <p
              className="text-[11px] leading-4 font-medium"
              style={{ color: connectPhase.needsDriveBrowserApproval ? 'var(--warn)' : 'var(--text-muted)' }}
            >
              {connectPhase.needsDriveBrowserApproval
                ? '请在弹出的浏览器页完成 Google Drive 授权，同意后会自动继续。'
                : '挂载 Drive 通常需 15~60 秒，显卡已锁稳，请勿提前取消。'}
            </p>
          )}
        </div>
      )}

      {/* 可视化算力卡切换卡片入口 */}
      <button
        type="button"
        onClick={() => setGpuPickerOpen(true)}
        className="w-full rounded-2xl border px-3.5 py-2.5 flex items-center justify-between gap-2 text-left transition-all hover:shadow-[var(--shadow-xs)]"
        style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
      >
        <div className="flex items-center gap-2.5 min-w-0">
          <div
            className="w-8 h-8 rounded-full flex items-center justify-center shrink-0"
            style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent)' }}
          >
            <Cpu className="w-4 h-4" />
          </div>
          <div className="min-w-0">
            <div className="text-[14px] font-bold truncate" style={{ color: 'var(--text-primary)' }}>
              {colab.gpuTier === 'AUTO' ? '自动选择 GPU' : spec.shortName}
            </div>
            <div className="text-[12px] truncate" style={{ color: 'var(--text-muted)' }}>
              {colab.gpuTier === 'AUTO' ? '由 Colab 分配可用显卡' : `${spec.badge} · ${spec.cuPerHour} CU/h`}
            </div>
          </div>
        </div>
        <span
          className="inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[12px] font-semibold shrink-0"
          style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent-on-soft)' }}
        >
          <ArrowLeftRight className="w-3 h-3" />
          <span>换卡</span>
        </span>
      </button>

      {/* 显存走势图与占比 */}
      <div className="rounded-2xl p-3 flex flex-col gap-2" style={{ backgroundColor: 'var(--bg-subtle)' }}>
        <div className="flex items-baseline justify-between">
          <span className="text-[13px] font-medium" style={{ color: 'var(--text-secondary)' }}>
            显存占用 (VRAM)
          </span>
          <span className="text-[14px] font-semibold tabular-nums" style={{ color: 'var(--text-primary)' }}>
            {isConnected
              ? `${colab.vramUsedGb.toFixed(1)} / ${colab.vramTotalGb} GB`
              : isConnecting && connectPhase.cardAcquired
                ? `已分配 · ${colab.vramTotalGb > 0 ? colab.vramTotalGb : spec.vramGb} GB`
                : `0 / ${colab.vramTotalGb} GB`}
          </span>
        </div>
        <div className="w-full h-2 rounded-full overflow-hidden" style={{ backgroundColor: 'var(--border-default)' }}>
          <div
            className="h-full rounded-full transition-all duration-500"
            style={{
              width: `${isConnected ? vramPct : 0}%`,
              backgroundColor: vramPct > 88 ? 'var(--warn)' : 'var(--accent)'
            }}
          />
        </div>
         {isConnected && <div className="flex justify-between text-xs" title="显存表示存储占用，GPU 利用率为最近一次采样">
          <span>GPU 利用率 {colab.gpuUtilization == null ? '待采样' : colab.gpuUtilization + '%'}</span>
          <span>内存 {colab.ramUsedGb.toFixed(1)} / {colab.ramTotalGb.toFixed(1)} GB</span>
        </div>}
        {isConnected && <Sparkline values={vramHistory} max={colab.vramTotalGb} />}
      </div>

      {/* Drive 空间 & CU 消耗 */}
      <div className="flex flex-col gap-2 text-[13px]">
        <div className="flex items-center justify-between">
          <span style={{ color: 'var(--text-secondary)' }}>Drive 权重空间</span>
          <span
            className={`font-semibold tabular-nums ${privacyBlur && colab.driveTotalGb > 0 ? 'privacy-blur' : ''}`}
            style={{ color: colab.driveTotalGb > 0 ? 'var(--text-primary)' : 'var(--text-muted)' }}
          >
            {colab.driveTotalGb > 0
              ? `${colab.driveUsedGb.toFixed(1)} / ${colab.driveTotalGb} GB (${drivePct.toFixed(0)}%)`
              : '待挂载后读取'}
          </span>
        </div>

        <div className="flex items-center justify-between">
          <span style={{ color: 'var(--text-secondary)' }}>剩余 CU 额度</span>
          <span
            className={`font-semibold tabular-nums ${privacyBlur ? 'privacy-blur' : ''}`}
            style={{ color: 'var(--text-primary)' }}
          >
            {colab.cuRemaining.toFixed(1)}
            <span className="ml-1 font-normal" style={{ color: 'var(--text-muted)' }}>
              ({isConnected ? `${colab.cuBurnRatePerHour}/h` : '待机 0/h'})
            </span>
          </span>
        </div>

        <div className="flex items-center justify-between">
          <span className="inline-flex items-center gap-1" style={{ color: 'var(--text-secondary)' }}>
            <ShieldCheck className="w-3.5 h-3.5" style={{ color: 'var(--ok)' }} />
            <span>闲置自动释放</span>
          </span>
          <span
            className={`font-semibold tabular-nums ${privacyBlur ? 'privacy-blur' : ''}`}
            style={{ color: isConnected ? 'var(--text-primary)' : 'var(--text-muted)' }}
          >
            {isConnected ? idleLabel : '--:--'}
          </span>
        </div>
      </div>

      {/* Google 药丸风主控制按钮：连接 / 重置异常 / 断开并释放 */}
      {isConnected || isConnecting || cancellingConnection ? (
        <button
          type="button"
          disabled={cancellingConnection}
          onClick={() => void disconnectColab()}
          className="w-full inline-flex items-center justify-center gap-2 rounded-full border px-3 py-2.5 text-[14px] font-semibold transition-colors"
          style={{
            backgroundColor: 'var(--danger-soft)',
            borderColor: 'var(--danger-border)',
            color: 'var(--danger)'
          }}
        >
          <Power className="w-4 h-4" />
          <span>{cancellingConnection ? '正在取消连接…' : isConnecting ? '取消连接' : '断开并释放实例'}</span>
        </button>
      ) : isError ? (
        <div className="flex flex-col gap-2">
          <button
            type="button"
            disabled={preparingEnv || cloudBusy}
            onClick={() =>
              !professional && !language && hasBuiltinWorkflow(activeModel.id)
                ? void autoConnectAndPrepare(activeModel.id, activeVariant.id)
                : void retryConnectColab(undefined,professional || !!language)
            }
            className="w-full inline-flex items-center justify-center gap-2 rounded-full px-3 py-2.5 text-[14px] font-semibold text-white transition-colors disabled:opacity-60"
            style={{ backgroundColor: 'var(--accent)' }}
          >
            <Zap className="w-4 h-4" />
            <span>{preparingEnv ? '正在核对上次连接…' : '清理本次连接并重试'}</span>
          </button>
          <button
            type="button"
            disabled={preparingEnv || cloudBusy}
            onClick={() => void disconnectColab()}
            className="w-full inline-flex items-center justify-center gap-1.5 rounded-full border px-3 py-1.5 text-[12px] font-semibold transition-colors disabled:opacity-50 hover:bg-[var(--danger-soft)]"
            style={{
              backgroundColor: 'transparent',
              borderColor: 'var(--danger-border)',
              color: 'var(--danger)'
            }}
          >
            <Power className="w-3.5 h-3.5" />
            <span>仅清理本次连接</span>
          </button>
        </div>
      ) : (
        <button
          type="button"
          disabled={preparingEnv || cloudBusy}
          onClick={() =>
            !professional && !language && hasBuiltinWorkflow(activeModel.id)
              ? void autoConnectAndPrepare(activeModel.id, activeVariant.id)
              : void connectColab()
          }
          className="w-full inline-flex items-center justify-center gap-2 rounded-full px-3 py-2.5 text-[14px] font-semibold text-white transition-colors disabled:opacity-60"
          style={{ backgroundColor: 'var(--accent)' }}
        >
          <Zap className="w-4 h-4" />
          <span>{preparingEnv ? '正在连卡配环境…' : (language || professional) ? '仅连接 Colab' : '一键连卡并配齐环境'}</span>
        </button>
      )}
    </div>
  );
};
