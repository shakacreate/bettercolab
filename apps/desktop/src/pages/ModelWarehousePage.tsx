import React, { useMemo, useState } from 'react';
import {
  CheckCircle2,
  Cloud,
  Download,
  FileCheck2,
  Trash2,
  Film,
  HardDrive,
  Image as ImageIcon,
  Lock,
  Rocket,
  Search,
  ShieldAlert,
  Volume2
} from 'lucide-react';
import { formatBytes, getCompatibility } from '../data/catalog';
import { useApp } from '../store/AppContext';
import type { ConcreteGpuTier, Modality } from '../types/bettercolab';

export const ModelWarehousePage: React.FC = () => {
  const {
    models,
    verifyMap,
    setCleanupTarget,
    privacyBlur,
    colab,
    config,
    updateConfig,
    weightStorageTarget,
    setWeightStorageTarget,
    openVerifyDrawer,
    startDownload,
    switchModel,
    downloadProgress,
    activeModel,
    activeVariant
  } = useApp();

  const [modalityFilter, setModalityFilter] = useState<'all' | Modality>('all');
  const [query, setQuery] = useState('');
  const [selectedVariantByModel, setSelectedVariantByModel] = useState<Record<string, string>>({});

  const currentGpu = (colab.gpuTier === 'AUTO' ? 'A100_40G' : colab.gpuTier) as ConcreteGpuTier;

  const filteredModels = useMemo(() => {
    return models.filter((m) => {
      if (modalityFilter !== 'all' && m.modality !== modalityFilter) return false;
      if (query.trim()) {
        const q = query.trim().toLowerCase();
        return (
          m.name.toLowerCase().includes(q) ||
          m.summary.toLowerCase().includes(q) ||
          m.recommendedFor.some((r) => r.toLowerCase().includes(q))
        );
      }
      return true;
    });
  }, [models, modalityFilter, query]);

  return (
    <div className="flex flex-col gap-5 pb-6">
      {/* 顶栏标题与 Drive 空间概览 */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-[22px] font-bold tracking-tight" style={{ color: 'var(--text-primary)' }}>
            模型仓库（本地 / 云端存储 + 强校验闸门）
          </h1>
          <p className="text-[14px] mt-0.5" style={{ color: 'var(--text-secondary)' }}>
            所有权重由云端 Colab 高速直下，逐文件核对字节无误后才解锁部署，并支持同步保存本地设备
          </p>
        </div>

        <div
          className="rounded-full border px-4 py-2 flex items-center gap-3 shadow-[var(--shadow-xs)]"
          style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
        >
          <span className="text-[14px] font-semibold" style={{ color: 'var(--text-secondary)' }}>
            Drive 空间
          </span>
          <span
            className="text-[15px] font-bold tabular-nums"
            style={{ color: colab.driveTotalGb > 0 ? 'var(--text-primary)' : 'var(--text-muted)' }}
          >
            {colab.driveTotalGb > 0
              ? `${colab.driveUsedGb.toFixed(1)} / ${colab.driveTotalGb} GB`
              : '连接后读取'}
          </span>
        </div>
      </div>

      {/* 桌面与手机统一一致的「本地 / 云端存储选择卡片」 */}
      <div
        className="rounded-[24px] border p-4 md:p-5 grid grid-cols-1 lg:grid-cols-2 gap-4 shadow-[var(--shadow-xs)]"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
      >
        <div className="flex flex-col gap-2.5">
          <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
            模型权重存放位置（手机与电脑通用）
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <button
              type="button"
              onClick={() => setWeightStorageTarget('cloud_drive')}
              className="rounded-2xl border p-3 text-left flex items-start gap-2.5 transition-all"
              style={{
                backgroundColor: weightStorageTarget === 'cloud_drive' ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                borderColor: weightStorageTarget === 'cloud_drive' ? 'var(--accent)' : 'var(--border-default)'
              }}
            >
              <Cloud
                className="w-5 h-5 mt-0.5 shrink-0"
                style={{ color: weightStorageTarget === 'cloud_drive' ? 'var(--accent)' : 'var(--text-secondary)' }}
              />
              <div>
                <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
                  仅存 Google Drive 云端
                </div>
                <div className="text-[12px]" style={{ color: 'var(--text-muted)' }}>
                  0 手机/本地流量，Colab 算力直接秒加载
                </div>
              </div>
            </button>

            <button
              type="button"
              onClick={() => setWeightStorageTarget('local_and_drive')}
              className="rounded-2xl border p-3 text-left flex items-start gap-2.5 transition-all"
              style={{
                backgroundColor: weightStorageTarget === 'local_and_drive' ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                borderColor: weightStorageTarget === 'local_and_drive' ? 'var(--accent)' : 'var(--border-default)'
              }}
            >
              <HardDrive
                className="w-5 h-5 mt-0.5 shrink-0"
                style={{ color: weightStorageTarget === 'local_and_drive' ? 'var(--accent)' : 'var(--text-secondary)' }}
              />
              <div>
                <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
                  存本地设备 + Drive 双存
                </div>
                <div className="text-[12px]" style={{ color: 'var(--text-muted)' }}>
                  同步下载权重备份到本机硬盘/手机存储
                </div>
              </div>
            </button>
          </div>
        </div>

        <div className="flex flex-col gap-2.5">
          <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
            生成成品保存位置
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <button
              type="button"
              onClick={() => updateConfig({ backupToDrive: false })}
              className="rounded-2xl border p-3 text-left flex items-start gap-2.5 transition-all"
              style={{
                backgroundColor: !config.backupToDrive ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                borderColor: !config.backupToDrive ? 'var(--accent)' : 'var(--border-default)'
              }}
            >
              <HardDrive
                className="w-5 h-5 mt-0.5 shrink-0"
                style={{ color: !config.backupToDrive ? 'var(--accent)' : 'var(--text-secondary)' }}
              />
              <div>
                <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
                  仅回传保存到本地
                </div>
                <div className="text-[12px] truncate max-w-[200px]" style={{ color: 'var(--text-muted)' }}>
                  保存至 <span className={privacyBlur ? 'privacy-blur' : ''}>{config.localOutputDir}</span>
                </div>
              </div>
            </button>

            <button
              type="button"
              onClick={() => updateConfig({ backupToDrive: true })}
              className="rounded-2xl border p-3 text-left flex items-start gap-2.5 transition-all"
              style={{
                backgroundColor: config.backupToDrive ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                borderColor: config.backupToDrive ? 'var(--accent)' : 'var(--border-default)'
              }}
            >
              <Cloud
                className="w-5 h-5 mt-0.5 shrink-0"
                style={{ color: config.backupToDrive ? 'var(--accent)' : 'var(--text-secondary)' }}
              />
              <div>
                <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
                  本地 + 云端 Drive 双备份
                </div>
                <div className="text-[12px]" style={{ color: 'var(--text-muted)' }}>
                  电脑/手机存一份，Drive 同步留档
                </div>
              </div>
            </button>
          </div>
        </div>
      </div>

      {/* 筛选与搜索条 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div
          className="inline-flex items-center gap-1 rounded-full p-1 border overflow-x-auto max-w-full"
          style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
        >
          {[
            { id: 'all', label: '全部模态' },
            { id: 'video', label: '视频生成' },
            { id: 'image', label: '图像生成' },
            { id: 'audio', label: '语音配音' }
          ].map((tab) => {
            const active = modalityFilter === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => setModalityFilter(tab.id as 'all' | Modality)}
                className="rounded-full px-4 py-1.5 text-[14px] font-semibold transition-colors whitespace-nowrap"
                style={{
                  backgroundColor: active ? 'var(--accent-soft)' : 'transparent',
                  color: active ? 'var(--accent-on-soft)' : 'var(--text-secondary)'
                }}
              >
                {tab.label}
              </button>
            );
          })}
        </div>

        <div className="relative w-full sm:w-[300px]">
          <Search
            className="w-4 h-4 absolute left-3.5 top-1/2 -translate-y-1/2"
            style={{ color: 'var(--text-muted)' }}
          />
          <input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索模型名、用途或量化..."
            className="w-full rounded-full border pl-10 pr-4 py-2 text-[14px] outline-none"
            style={{
              backgroundColor: 'var(--bg-surface)',
              borderColor: 'var(--border-default)',
              color: 'var(--text-primary)'
            }}
          />
        </div>
      </div>

      {/* 当前下载进度浮条 */}
      {downloadProgress?.active && (
        <div
          className="rounded-3xl border p-4 flex flex-col gap-2"
          style={{ backgroundColor: 'var(--accent-soft)', borderColor: 'var(--accent-border)' }}
        >
          <div className="flex items-center justify-between text-[14px] font-semibold">
            <span style={{ color: 'var(--accent-on-soft)' }}>
              {weightStorageTarget === 'local_and_drive' ? '下载到 Drive 并同步本地' : '云端直下到 Drive'}：
              {downloadProgress.currentFile}
            </span>
            <span className="tabular-nums" style={{ color: 'var(--text-primary)' }}>
              总进度 {downloadProgress.overallPercent}% · {downloadProgress.speedMbps} MB/s
            </span>
          </div>
          <div className="w-full h-2.5 rounded-full overflow-hidden bg-white">
            <div
              className="h-full rounded-full transition-all duration-200"
              style={{ width: `${downloadProgress.overallPercent}%`, backgroundColor: 'var(--accent)' }}
            />
          </div>
        </div>
      )}

      {/* 模型卡片网格 */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {filteredModels.map((model) => {
          const selectedVid = selectedVariantByModel[model.id] ?? model.variants[0].id;
          const variant = model.variants.find((v) => v.id === selectedVid) ?? model.variants[0];
          const report = verifyMap[model.id]?.[variant.id];
          const compat = getCompatibility(variant.minVramGb, currentGpu);
          const isUsing = activeModel.id === model.id && activeVariant.id === variant.id;
          const hasPartial = report && !report.passed && (report.verifiedCount > 0 ||
            report.files.some(f => f.actualBytes > 0 || f.hasPartFile || f.status !== 'missing'));

          return (
            <div
              key={model.id}
              className="rounded-[24px] border p-5 flex flex-col gap-4 shadow-[var(--shadow-xs)]"
              style={{
                backgroundColor: 'var(--bg-surface)',
                borderColor: isUsing ? 'var(--accent)' : 'var(--border-default)'
              }}
            >
              {/* 卡片头 */}
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-center gap-3">
                  <div
                    className="w-11 h-11 rounded-2xl flex items-center justify-center shrink-0"
                    style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent)' }}
                  >
                    {model.modality === 'video' ? (
                      <Film className="w-5 h-5" />
                    ) : model.modality === 'image' ? (
                      <ImageIcon className="w-5 h-5" />
                    ) : (
                      <Volume2 className="w-5 h-5" />
                    )}
                  </div>
                  <div>
                    <div className="flex items-center gap-2 flex-wrap">
                      <h3 className="text-[18px] font-bold" style={{ color: 'var(--text-primary)' }}>
                        {model.name}
                      </h3>
                      <span
                        className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[12px] font-semibold"
                        style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-secondary)' }}
                      >
                        <Lock className="w-3 h-3" />
                        <span>{model.recipeStatus === 'verified_for_gpu' ? model.recipeVersion : '模板 · GPU 未验证'}</span>
                      </span>
                    </div>
                    <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                      {model.vendor} · {model.license}
                    </div>
                  </div>
                </div>

                {/* 校验状态徽章 */}
                {report?.passed ? (
                  <span
                    className="inline-flex items-center gap-1 rounded-full px-3 py-1 text-[13px] font-semibold shrink-0"
                    style={{ backgroundColor: 'var(--ok-soft)', color: 'var(--ok)' }}
                  >
                    <CheckCircle2 className="w-4 h-4" />
                    <span>{report.verifiedCount}/{report.totalCount} 已就绪</span>
                  </span>
                ) : hasPartial ? (
                  <span
                    className="inline-flex items-center gap-1 rounded-full px-3 py-1 text-[13px] font-semibold shrink-0"
                    style={{ backgroundColor: 'var(--danger-soft)', color: 'var(--danger)' }}
                  >
                    <ShieldAlert className="w-4 h-4" />
                    <span>未通过 ({report.totalCount - report.verifiedCount}/{report.totalCount})</span>
                  </span>
                ) : (
                  <span
                    className="rounded-full px-3 py-1 text-[13px] font-semibold shrink-0"
                    style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-secondary)' }}
                  >
                    {report ? '未通过校验' : colab.state === 'connected' ? '待校验' : '待挂载核验'}
                  </span>
                )}
              </div>

              <p className="text-[14px] leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                {model.summary}
              </p>

              {/* 量化版本切换 */}
              <div className="flex flex-wrap items-center gap-2">
                {model.variants.map((v) => {
                  const active = v.id === variant.id;
                  return (
                    <button
                      key={v.id}
                      type="button"
                      onClick={() =>
                        setSelectedVariantByModel((prev) => ({ ...prev, [model.id]: v.id }))
                      }
                      className="rounded-full border px-3.5 py-1.5 text-[13px] font-semibold transition-all"
                      style={{
                        backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                        borderColor: active ? 'var(--accent)' : 'var(--border-default)',
                        color: active ? 'var(--accent-on-soft)' : 'var(--text-secondary)'
                      }}
                    >
                      {v.label}
                    </button>
                  );
                })}
              </div>

              {/* 指标条 */}
              <div
                className="rounded-2xl px-4 py-3 grid grid-cols-3 gap-2 text-[13px]"
                style={{ backgroundColor: 'var(--bg-canvas)' }}
              >
                <div>
                  <div style={{ color: 'var(--text-muted)' }}>总权重体积</div>
                  <div className="font-bold tabular-nums" style={{ color: 'var(--text-primary)' }}>
                    {formatBytes(variant.totalSizeBytes)}
                  </div>
                </div>
                <div>
                  <div style={{ color: 'var(--text-muted)' }}>最低显存</div>
                  <div className="font-bold tabular-nums" style={{ color: 'var(--text-primary)' }}>
                    {variant.minVramGb} GB
                  </div>
                </div>
                <div>
                  <div style={{ color: 'var(--text-muted)' }}>当前卡评估</div>
                  <div
                    className="font-bold"
                    style={{
                      color:
                        compat.level === 'ok'
                          ? 'var(--ok)'
                          : compat.level === 'warn'
                            ? 'var(--warn)'
                            : 'var(--danger)'
                    }}
                  >
                    {compat.label}
                  </div>
                </div>
              </div>

              {/* Google 药丸风操作按钮区 */}
              <div className="flex flex-wrap items-center gap-2.5 mt-auto pt-1">
                <button
                  type="button"
                  onClick={() => openVerifyDrawer(model.id, variant.id)}
                  className="inline-flex items-center gap-1.5 rounded-full border px-4 py-2 text-[14px] font-semibold hover:bg-[var(--bg-subtle)]"
                  style={{ borderColor: 'var(--border-default)', color: 'var(--text-primary)' }}
                >
                  <FileCheck2 className="w-4 h-4" />
                  <span>文件清单校验</span>
                </button>

                <button type="button"
                  onClick={() => setCleanupTarget({modelId: model.id, variantId: variant.id})}
                  className="inline-flex items-center gap-1.5 rounded-full border px-4 py-2 text-[14px] font-semibold hover:bg-[var(--bg-subtle)]"
                  style={{borderColor:'var(--border-default)',color:'var(--text-secondary)'}}>
                  <Trash2 className="w-4 h-4" /><span>{report?.passed || hasPartial ? '卸载 / 清理文件' : '管理备份与残留'}</span>
                </button>
                {!report?.passed ? (
                  <button
                    type="button"
                    disabled={Boolean(downloadProgress?.active)}
                    onClick={() => startDownload(model.id, variant.id, Boolean(hasPartial))}
                    className="flex-1 inline-flex items-center justify-center gap-1.5 rounded-full px-4 py-2 text-[14px] font-semibold text-white disabled:opacity-50"
                    style={{ backgroundColor: hasPartial ? 'var(--warn)' : 'var(--accent)' }}
                  >
                    <Download className="w-4 h-4" />
                    <span>
                      {!report ? '先核验，再补齐' : hasPartial
                        ? '仅补齐缺失文件（断点续传）'
                        : weightStorageTarget === 'local_and_drive'
                          ? '下载并双存本地+云端'
                          : '云端直下到 Drive'}
                    </span>
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={() => switchModel(model.id, variant.id)}
                    className="flex-1 inline-flex items-center justify-center gap-1.5 rounded-full px-4 py-2 text-[14px] font-semibold text-white"
                    style={{ backgroundColor: isUsing ? 'var(--ok)' : 'var(--accent)' }}
                  >
                    <Rocket className="w-4 h-4" />
                    <span>{isUsing ? '当前正在使用 · 去创作台' : '一键切换并去创作台'}</span>
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
};
