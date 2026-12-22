import { MessageSquare as LanguageIcon } from 'lucide-react';
import { LanguageChoices } from '../CloudWriter';
import React, { useState } from 'react';
import {
  CheckCircle2,
  ChevronDown,
  Film,
  HelpCircle, Sun,
  Image as ImageIcon,
  Settings,
  ShieldAlert,
  Volume2,
  X
} from 'lucide-react';
import { GPU_TIER_SPECS, getCompatibility } from '../../data/catalog';
import { useApp } from '../../store/AppContext';
import type { ConcreteGpuTier, Modality } from '../../types/bettercolab';

interface MobileHeaderProps {
  onOpenCompute: () => void;
}

function ModalityIcon({ modality }: { modality: Modality }) {
  if (modality === 'video') return <Film className="w-4 h-4" />;
  if (modality === 'image') return <ImageIcon className="w-4 h-4" />;
  return <Volume2 className="w-4 h-4" />;
}

export const MobileHeader: React.FC<MobileHeaderProps> = ({ onOpenCompute }) => {
  const {
    colab,
    models,
    verifyMap,
    activeModel,
    activeVariant,
    switchModel,
    switchingModel,
    setOnboardingOpen,
    setSettingsOpen
  } = useApp();
  const {language,cloudBusy} = useApp();

  const [modelSheetOpen, setModelSheetOpen] = useState(false);

  const isConnected = colab.state === 'connected';
  const currentGpu = (colab.gpuTier === 'AUTO' ? 'A100_40G' : colab.gpuTier) as ConcreteGpuTier;
  const gpuShort = GPU_TIER_SPECS[currentGpu].shortName.split(' ')[0];

  return (
    <>
      <header
        className="flex md:hidden h-[60px] shrink-0 border-b px-3.5 items-center justify-between gap-2"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
      >
        {/* 左侧：算力守护胶囊（1秒看显存 & 断开释放） */}
        <button
          type="button"
          onClick={onOpenCompute}
          className="inline-flex items-center gap-2 rounded-full border px-3 py-1.5 text-[13px] font-semibold min-h-[40px] active:scale-[0.98] transition-transform"
          style={{
            backgroundColor: isConnected ? 'var(--ok-soft)' : 'var(--bg-subtle)',
            borderColor: isConnected ? 'var(--ok-border)' : 'var(--border-default)',
            color: 'var(--text-primary)'
          }}
        >
          <span
            className="w-2.5 h-2.5 rounded-full shrink-0"
            style={{ backgroundColor: isConnected ? 'var(--ok)' : 'var(--text-muted)' }}
          />
          <span className="tabular-nums truncate max-w-[132px]">
            {isConnected ? `${gpuShort} ${colab.vramUsedGb.toFixed(0)}/${colab.vramTotalGb}G` : '未连显卡'}
          </span>
        </button>

        {/* 右侧：一键切模型胶囊 + 引导 + 设置 */}
        <div className="flex items-center gap-1.5 min-w-0">
          <button
            type="button"
            disabled={switchingModel || cloudBusy}
            onClick={() => setModelSheetOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-[13px] font-semibold min-h-[40px] min-w-0"
            style={{
              backgroundColor: 'var(--accent-soft)',
              borderColor: 'var(--accent-border)',
              color: 'var(--accent)'
            }}
          >
            {language ? <LanguageIcon className="w-4 h-4"/> : <ModalityIcon modality={activeModel.modality} />}
            <span className="truncate max-w-[96px]">
              {switchingModel ? '切换中...' : language || activeModel.name}
            </span>
            <ChevronDown className="w-3.5 h-3.5 shrink-0" />
          </button>

          <button type="button" className="rounded-lg w-8 h-9 grid place-items-center shrink-0" aria-label="切换主题"
            onClick={()=>window.dispatchEvent(new Event('bc-theme'))}><Sun size={17}/></button>
          <button
            type="button"
            aria-label="新手引导" 
            onClick={() => setOnboardingOpen(true)}
            className="w-8 h-9 rounded-full flex items-center justify-center shrink-0"
            style={{ borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
          >
            <HelpCircle className="w-4 h-4" />
          </button>

          <button
            type="button"
            aria-label="全局设置"
            onClick={() => setSettingsOpen(true)}
            className="w-8 h-9 rounded-full flex items-center justify-center shrink-0"
            style={{ borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
          >
            <Settings className="w-4 h-4" />
          </button>
        </div>
      </header>

      {/* 手机端底部模型切换列表抽屉 */}
      {modelSheetOpen && (
        <div
          className="fixed inset-0 z-50 flex items-end justify-center bg-slate-900/40 backdrop-blur-[1px] md:hidden"
          onClick={() => setModelSheetOpen(false)}
        >
          <div
            className="w-full max-h-[80vh] rounded-t-3xl border-t p-4 pb-6 flex flex-col gap-3 overflow-y-auto shadow-[var(--shadow-md)]"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between px-1">
              <div>
                <div className="text-[16px] font-bold" style={{ color: 'var(--text-primary)' }}>
                  一键切换创作模型
                </div>
                <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                  目标权重通过核验后才卸载旧模型
                </div>
              </div>
              <button
                type="button"
                onClick={() => setModelSheetOpen(false)}
                className="w-9 h-9 rounded-full flex items-center justify-center"
                style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-secondary)' }}
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="flex flex-col gap-2">
              <LanguageChoices close={()=>setModelSheetOpen(false)} />
              {models.map((m) =>
                m.variants.map((v) => {
                  const report = verifyMap[m.id]?.[v.id];
                  const compat = getCompatibility(v.minVramGb, currentGpu);
                  const isCurrent = !language && m.id === activeModel.id && v.id === activeVariant.id;
                  return (
                    <button
                      key={`${m.id}-${v.id}`}
                      type="button"
                      onClick={async () => {
                        setModelSheetOpen(false);
                        await switchModel(m.id, v.id);
                      }}
                      className="w-full text-left rounded-2xl border p-3.5 flex items-center justify-between gap-2 min-h-[56px]"
                      style={{
                        backgroundColor: isCurrent ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                        borderColor: isCurrent ? 'var(--accent)' : 'var(--border-default)'
                      }}
                    >
                      <div className="flex items-center gap-3 min-w-0">
                        <span style={{ color: 'var(--accent)' }}>
                          <ModalityIcon modality={m.modality} />
                        </span>
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span className="text-[15px] font-bold truncate" style={{ color: 'var(--text-primary)' }}>
                              {m.name}
                            </span>
                            <span
                              className="rounded px-1.5 py-0.5 text-[12px] font-semibold"
                              style={{ backgroundColor: 'var(--bg-surface)', color: 'var(--text-secondary)' }}
                            >
                              {v.quantization}
                            </span>
                          </div>
                          <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                            {compat.label}
                          </div>
                        </div>
                      </div>

                      {!report ? (
                          <span className="shrink-0 text-[13px] text-slate-500" title="仅在 Drive 挂载后核验权重，未检查不代表文件丢失">
                            {colab.state === 'connected' ? '待校验' : '待挂载核验'}
                          </span>
                        ) : report.passed ? (
                        <span
                          className="inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[12px] font-semibold shrink-0"
                          style={{ backgroundColor: 'var(--ok-soft)', color: 'var(--ok)' }}
                        >
                          <CheckCircle2 className="w-3.5 h-3.5" />
                          <span>就绪</span>
                        </span>
                      ) : (
                        <span
                          className="inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[12px] font-semibold shrink-0"
                          style={{ backgroundColor: 'var(--warn-soft)', color: 'var(--warn)' }}
                        >
                          <ShieldAlert className="w-3.5 h-3.5" />
                          <span>
                            {report.totalCount - report.verifiedCount}/{report.totalCount} 未通过
                          </span>
                        </span>
                      )}
                    </button>
                  );
                })
              )}
            </div>
          </div>
        </div>
      )}
    </>
  );
};
