import React from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  Loader2,
  Lock,
  RefreshCw,
  Rocket,
  ShieldAlert,
  Trash2,
  X,
  Zap
} from 'lucide-react';
import { formatBytes } from '../../data/catalog';
import { useApp } from '../../store/AppContext';
import type { FileVerifyStatus } from '../../types/bettercolab';

function statusBadge(status: FileVerifyStatus | 'pending_verify' | 'checking', hasPartFile: boolean) {
  if (status === 'checking') {
    return { text: '正在校验…', bg: 'var(--accent-soft)', color: 'var(--accent)' };
  }
  if (status === 'pending_verify') {
    return { text: '待连卡核对', bg: 'var(--bg-subtle)', color: 'var(--text-secondary)' };
  }
  if (status === 'verified') {
    return { text: '校验通过', bg: 'var(--ok-soft)', color: 'var(--ok)' };
  }
  if (status === 'partial_residual' || hasPartFile) {
    return { text: '有残留文件', bg: 'var(--danger-soft)', color: 'var(--danger)' };
  }
  if (status === 'size_mismatch') {
    return { text: '字节大小不符', bg: 'var(--danger-soft)', color: 'var(--danger)' };
  }
  if (status === 'hash_mismatch') return { text: '哈希不符', bg: 'var(--danger-soft)', color: 'var(--danger)' };
  return { text: '文件缺失', bg: 'var(--warn-soft)', color: 'var(--warn)' };
}

export const ManifestVerifyDrawer: React.FC = () => {
  const {
    verifyDrawerTarget,
    verifyingTarget,
    closeVerifyDrawer,
    models,
    verifyMap,
    verifyVariant,
    startDownload,
    startDeploy,
    autoConnectAndPrepare,
    preparingEnv,
    toast, dismissToast, downloadProgress,
    colab,
    config,
    privacyBlur,
    setCleanupTarget
  } = useApp();

  if (!verifyDrawerTarget) return null;

  const model = models.find((m) => m.id === verifyDrawerTarget.modelId);
  const variant = model?.variants.find((v) => v.id === verifyDrawerTarget.variantId);
  if (!model || !variant) return null;

  const report = verifyMap[model.id]?.[variant.id];
  const isVerifyingThis =
    verifyingTarget?.modelId === model.id && verifyingTarget?.variantId === variant.id;
  const isConnected = colab.state === 'connected';
  const totalBytes = variant.files.reduce((sum, f) => sum + f.sizeBytes, 0);

  const isDownloadingThis =
    downloadProgress?.active &&
    downloadProgress.modelId === model.id &&
    downloadProgress.variantId === variant.id;

  const displayFiles = report
    ? report.files.map((item) => ({
        fileId: item.fileId,
        filename: item.filename,
        drivePath: item.drivePath,
        expectedBytes: item.expectedBytes,
        actualBytes: item.actualBytes,
        hasPartFile: item.hasPartFile,
        status: item.status as FileVerifyStatus | 'pending_verify' | 'checking'
      }))
    : variant.files.map((f) => ({
        fileId: f.id,
        filename: f.filename,
        drivePath: `${config.driveModelsRoot.replace(/\/+$/, '')}/${f.driveRelativePath}`,
        expectedBytes: f.sizeBytes,
        actualBytes: null as number | null,
        hasPartFile: false,
        status: (isVerifyingThis ? 'checking' : 'pending_verify') as 'pending_verify' | 'checking'
      }));

  return (
    <div
      className="fixed inset-0 z-50 flex items-end md:items-stretch justify-end bg-slate-900/35 backdrop-blur-[1px]"
      onClick={closeVerifyDrawer}
    >
      <div
        className="w-full md:max-w-[640px] max-h-[88vh] md:max-h-full md:h-full rounded-t-3xl md:rounded-none border-t md:border-t-0 md:border-l shadow-[var(--shadow-md)] flex flex-col"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
        onClick={(e) => e.stopPropagation()}
      >
        {/* 手机端顶部拖拽提示条 */}
        <div className="flex justify-center pt-2.5 md:hidden">
          <div className="w-12 h-1.5 rounded-full" style={{ backgroundColor: 'var(--border-strong)' }} />
        </div>
        {/* 抽屉头 */}
        <div
          className="px-6 py-5 border-b flex items-start justify-between gap-4"
          style={{ borderColor: 'var(--border-default)' }}
        >
          <div>
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-[19px] font-bold" style={{ color: 'var(--text-primary)' }}>
                {model.name} · {variant.quantization}
              </span>
              {isDownloadingThis ? <span className="text-sm text-[var(--accent)]">正在下载</span> : isVerifyingThis ? (
                <span
                  className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[13px] font-semibold"
                  style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent)' }}
                >
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  <span>正在校验 Drive 权重…</span>
                </span>
              ) : report ? (
                <span
                  className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[13px] font-semibold"
                  style={{
                    backgroundColor: report.passed ? 'var(--ok-soft)' : 'var(--danger-soft)',
                    color: report.passed ? 'var(--ok)' : 'var(--danger)'
                  }}
                >
                  {report.passed ? (
                    <>
                      <CheckCircle2 className="w-3.5 h-3.5" />
                      <span>{report.verifiedCount}/{report.totalCount} 全量通过</span>
                    </>
                  ) : (
                    <>
                      <ShieldAlert className="w-3.5 h-3.5" />
                      <span>{report.totalCount - report.verifiedCount}/{report.totalCount} 待补齐</span>
                    </>
                  )}
                </span>
              ) : (
                <span
                  className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[13px] font-semibold"
                  style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-secondary)' }}
                >
                  <span>{isConnected ? '待校验清单' : `所需 ${variant.files.length} 项 · ${formatBytes(totalBytes)}`}</span>
                </span>
              )}
            </div>
            <div className="text-[13px] mt-1" style={{ color: 'var(--text-muted)' }}>
              严格校验闸门（Manifest Gate）：核对 Drive 文件存在性、精确字节数、下载残留与快速凭证
            </div>
          </div>

          <button
            type="button"
            onClick={closeVerifyDrawer}
            className="rounded-xl p-2 hover:bg-[var(--bg-subtle)]"
            style={{ color: 'var(--text-muted)' }}
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* 主体列表 */}
        <div className="flex-1 overflow-y-auto p-6 flex flex-col gap-5">
          {/* 顶部状态横幅：校验中 / 未连卡 / 未校验 / 缺失 / 通过 */}
          {isVerifyingThis ? (
            <div
              className="rounded-2xl border p-4 flex items-start gap-3"
              style={{
                backgroundColor: 'var(--accent-soft)',
                borderColor: 'var(--accent-border)'
              }}
            >
              <Loader2 className="w-5 h-5 shrink-0 mt-0.5 animate-spin" style={{ color: 'var(--accent)' }} />
              <div className="flex-1">
                <div className="text-[15px] font-bold" style={{ color: 'var(--accent)' }}>
                  正在校验 Google Drive 权重清单…
                </div>
                <p className="text-[14px] mt-1" style={{ color: 'var(--text-primary)' }}>
                  首次校验大文件需读盘计算 SHA256，校验通过后会自动写入快速凭证，后续重连仅需数秒。可在「部署与诊断」查看逐项进度。
                </p>
              </div>
            </div>
          ) : isDownloadingThis ? (
            <p role="status" className="text-sm">只补齐未通过的文件，完成后自动复核。已校验文件会跳过。</p>
          ) : !report ? (
            <div
              className="rounded-2xl border p-4 flex items-start gap-3"
              style={{
                backgroundColor: 'var(--accent-soft)',
                borderColor: 'var(--accent-border)'
              }}
            >
              <Zap className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />
              <div className="flex-1">
                <div className="text-[15px] font-bold" style={{ color: 'var(--accent-on-soft)' }}>
                  {isConnected ? '已连接 GPU，尚未执行本次会话权重核对' : '当前尚未连接 Colab GPU，无法读取 Drive 目录'}
                </div>
                <p className="text-[14px] mt-1" style={{ color: 'var(--text-secondary)' }}>
                  {isConnected
                    ? `共需 ${variant.files.length} 个文件（合计 ${formatBytes(totalBytes)}），点击下方「立即核对 Drive 权重」即可检查完整性。`
                    : `下方为 ${model.name}（${variant.quantization}）所需的全部 ${variant.files.length} 个权重文件（合计 ${formatBytes(totalBytes)}）。点击「一键连卡并配齐环境」会自动连卡、核对、补齐缺失文件并部署环境。`}
                </p>
              </div>
            </div>
          ) : !report.passed ? (
            <div
              className="rounded-2xl border p-4 flex items-start gap-3"
              style={{
                backgroundColor: 'var(--danger-soft)',
                borderColor: 'var(--danger-border)'
              }}
            >
              <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
              <div className="flex-1">
                <div className="text-[15px] font-bold" style={{ color: 'var(--danger)' }}>
                  检测到缺失或未完成文件，暂无法启动推理引擎
                </div>
                <p className="text-[14px] mt-1" style={{ color: 'var(--text-primary)' }}>
                  {report.blockReason} 还需补齐约{' '}
                  <strong className="tabular-nums">{formatBytes(report.missingBytes)}</strong>。
                </p>
              </div>
            </div>
          ) : (
            <div
              className="rounded-2xl border p-4 flex items-start gap-3"
              style={{ backgroundColor: 'var(--ok-soft)', borderColor: 'var(--ok-border)' }}
            >
              <CheckCircle2 className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--ok)' }} />
              <div>
                <div className="text-[15px] font-bold" style={{ color: 'var(--ok)' }}>
                  全部权重文件校验通过，允许一键部署
                </div>
                <div className="text-[13px] mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                  上次核验时间：{new Date(report.checkedAt).toLocaleTimeString('zh-CN')}
                </div>
              </div>
            </div>
          )}

          {/* 正在下载进度条 */}
          {isDownloadingThis && downloadProgress && (
            <div
              className="rounded-2xl border p-4 flex flex-col gap-2"
              style={{ backgroundColor: 'var(--accent-soft)', borderColor: 'var(--accent-border)' }}
            >
              <div className="flex flex-wrap gap-2 items-center justify-between text-[14px] font-semibold">
                <span className="min-w-0 break-all" style={{ color: 'var(--accent)' }}>
                  云端直下到 Drive：{downloadProgress.currentFile}
                </span>
                <span className="tabular-nums" style={{ color: 'var(--text-primary)' }}>
                  {downloadProgress.overallPercent}% · {downloadProgress.speedMbps} MB/s
                </span>
              </div>
              <div className="w-full h-2.5 rounded-full overflow-hidden bg-white/80">
                <div
                  className="h-full rounded-full transition-all duration-200"
                  style={{
                    width: `${downloadProgress.overallPercent}%`,
                    backgroundColor: 'var(--accent)'
                  }}
                />
              </div>
            </div>
          )}

          {/* 锁定环境信息 */}
          <div
            className="rounded-2xl border p-4 flex flex-col gap-2"
            style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
          >
            <div className="flex items-center gap-2 text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
              <Lock className="w-4 h-4" style={{ color: 'var(--ok)' }} />
              <span>{model.recipeStatus === 'verified_for_gpu' ? '已验证的锁定配方' : '模型模板 · 尚未经 GPU 实测'}</span>
            </div>
            <div className="grid grid-cols-2 gap-2 text-[13px] font-mono">
              <div className="rounded-lg px-2.5 py-1.5 bg-white border" style={{ borderColor: 'var(--border-default)' }}>
                引擎：{model.pinnedEnv.engine} @ {model.pinnedEnv.engineCommit?.slice(0, 10) || '待核实'}
              </div>
              <div className="rounded-lg px-2.5 py-1.5 bg-white border" style={{ borderColor: 'var(--border-default)' }}>
                配方：{model.recipeVersion}
              </div>
            </div>
            <details className="text-[14px]" style={{ color: 'var(--text-secondary)' }}>
              <summary className="cursor-pointer">查看锁定依赖（<span className="tabular-nums">{model.pinnedEnv.pythonPackages.length}</span> 项）</summary>
              <p className="mt-2 break-words">{model.pinnedEnv.pythonPackages.join(' · ')}</p>
            </details>
          </div>

          {/* 逐文件清单 */}
          <div className="flex flex-col gap-2.5">
            <div className="flex items-center justify-between">
              <h3 className="text-[15px] font-bold" style={{ color: 'var(--text-primary)' }}>
                Drive 权重文件清单（共 {displayFiles.length} 项）
              </h3>
              {isConnected && (
                <button
                  type="button"
                  disabled={isVerifyingThis||!!isDownloadingThis}
                  onClick={() => void verifyVariant(model.id, variant.id)}
                  className="inline-flex items-center gap-1.5 text-[13px] font-semibold hover:underline disabled:opacity-50"
                  style={{ color: 'var(--accent)' }}
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${isVerifyingThis ? 'animate-spin' : ''}`} />
                  <span>{isVerifyingThis ? '正在核对…' : '重新核对 Drive'}</span>
                </button>
              )}
            </div>

            {displayFiles.map((item) => {
              const pending = isDownloadingThis && item.status!=='verified';
              const badge = pending ? {text:downloadProgress?.currentFile===item.filename?'下载中':'待复核',bg:'var(--accent-soft)',color:'var(--accent)'} : statusBadge(item.status, item.hasPartFile);
              const okBorder = pending ||
                item.status === 'verified' || item.status === 'pending_verify' || item.status === 'checking';
              return (
                <div
                  key={item.fileId}
                  className="rounded-2xl border p-3.5 flex flex-col gap-1.5"
                  style={{
                    backgroundColor: 'var(--bg-canvas)',
                    borderColor: okBorder ? 'var(--border-default)' : 'var(--danger-border)'
                  }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-[14px] font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                      {item.filename}
                    </span>
                    <span
                      className="rounded-full px-2.5 py-0.5 text-[12px] font-semibold shrink-0"
                      style={{ backgroundColor: badge.bg, color: badge.color }}
                    >
                      {badge.text}
                    </span>
                  </div>
                  <div className="flex items-center justify-between text-[13px] tabular-nums" style={{ color: 'var(--text-muted)' }}>
                    <span className={`truncate max-w-[340px] ${privacyBlur ? 'privacy-blur' : ''}`}>{item.drivePath}</span>
                    <span>
                      {item.actualBytes === null
                        ? `清单要求 ${formatBytes(item.expectedBytes)}`
                        : `Drive 实际 ${formatBytes(item.actualBytes)} / 清单要求 ${formatBytes(item.expectedBytes)}`}
                    </span>
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {toast && <button role="status" onClick={dismissToast} className="shrink-0 max-h-[15vh] overflow-y-auto text-left break-all text-sm mx-4 my-2 p-3 rounded-xl border"
          style={{background:'var(--bg-subtle)',color:toast.tone==='danger'?'var(--danger)':'var(--text-primary)'}}>{toast.text}</button>}
        {isConnected && !isDownloadingThis && !isVerifyingThis && (
          <div className="px-4 md:px-6 py-2" style={{ backgroundColor: 'var(--bg-canvas)' }}>
            <button
              type="button"
              className="inline-flex items-center gap-2 rounded-full border px-4 py-2 text-[14px] font-semibold"
              style={{ borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
              onClick={() => setCleanupTarget({ modelId: model.id, variantId: variant.id })}
            >
              <Trash2 className="w-4 h-4" />
              卸载 / 清理文件
            </button>
          </div>
        )}

        {/* 抽屉底部操作栏 */}
        <div
          className="shrink-0 px-4 md:px-6 py-3 border-t grid grid-cols-1 sm:grid-cols-[minmax(0,1fr)_auto] items-center gap-2"
          style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
        >
          {isDownloadingThis ? (
            <button type="button" disabled className="col-span-full flex items-center justify-center gap-2 rounded-xl px-4 py-3 bg-[var(--accent-soft)] text-[var(--accent)]">
              <Loader2 className="w-4 h-4 animate-spin"/>下载中 · 完成后自动校验
            </button>
          ) : !isConnected ? (
            <button
              type="button"
              disabled={preparingEnv || colab.state === 'connecting'}
              onClick={() => {
                closeVerifyDrawer();
                void autoConnectAndPrepare(model.id, variant.id);
              }}
              className="flex-1 inline-flex items-center justify-center gap-2 rounded-xl px-4 py-2.5 text-[15px] font-semibold text-white disabled:opacity-60"
              style={{ backgroundColor: 'var(--accent)' }}
            >
              <Zap className="w-4 h-4" />
              <span>一键连卡并配齐环境</span>
            </button>
          ) : !report ? (
            <button
              type="button"
              disabled={isVerifyingThis||!!isDownloadingThis}
              onClick={() => void verifyVariant(model.id, variant.id)}
              className="flex-1 inline-flex items-center justify-center gap-2 rounded-xl px-4 py-2.5 text-[15px] font-semibold text-white disabled:opacity-60"
              style={{ backgroundColor: 'var(--accent)' }}
            >
              {isVerifyingThis ? <Loader2 className="w-4 h-4 animate-spin" /> : <RefreshCw className="w-4 h-4" />}
              <span>{isVerifyingThis ? '正在核对 Drive 权重…' : '立即核对 Drive 权重'}</span>
            </button>
          ) : !report.passed ? (
            <button
              type="button"
              disabled={Boolean(isDownloadingThis) || isVerifyingThis}
              onClick={() => startDownload(model.id, variant.id, true)}
              className="flex-1 inline-flex items-center justify-center gap-2 rounded-xl px-4 py-2.5 text-[15px] font-semibold text-white disabled:opacity-60"
              style={{ backgroundColor: 'var(--accent)' }}
            >
              <Download className="w-4 h-4" />
              <span>
                {report.verifiedCount > 0
                    ? `仅补齐缺失文件（跳过已通过的 ${report.verifiedCount} 项）`
                    : '云端一键直下全量权重到 Drive'}
              </span>
            </button>
          ) : (
            <div className="text-[14px] font-medium" style={{ color: 'var(--ok)' }}>
              已通过 Manifest Gate 校验
            </div>
          )}

          {isConnected && !isDownloadingThis && (
            <button
              type="button"
              disabled={!report?.passed || isVerifyingThis}
              onClick={async () => {
                closeVerifyDrawer();
                await startDeploy(model.id, variant.id, false);
              }}
              className="inline-flex items-center justify-center gap-2 rounded-xl px-5 py-2.5 text-[15px] font-semibold text-white disabled:opacity-40 disabled:cursor-not-allowed"
              style={{ backgroundColor: report?.passed ? 'var(--ok)' : 'var(--text-muted)' }}
              title={report?.passed ? '启动 6 阶段锁版本一键部署' : '必须先核对并补齐全部权重文件才能部署'}
            >
              <Rocket className="w-4 h-4" />
              <span>{report?.passed ? '一键部署并拉起' : '等待校验'}</span>
            </button>
          )}
        </div>
      </div>
    </div>
  );
};
