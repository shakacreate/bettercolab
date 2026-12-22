import { MessageSquare as LanguageIcon } from 'lucide-react';
import { LanguageChoices } from '../CloudWriter';
import React, { useEffect, useRef, useState } from 'react';
import {
  CheckCircle2,
  ChevronDown,
  Cpu,
  Eye,
  EyeOff,
  Film,
  HelpCircle,
  Image as ImageIcon,
  Moon, Sun,
  Settings,
  ShieldAlert,
  Volume2
} from 'lucide-react';
import { GPU_TIER_SPECS, getCompatibility, hasBuiltinWorkflow } from '../../data/catalog';
import { useApp } from '../../store/AppContext';
import type { ConcreteGpuTier, Modality } from '../../types/bettercolab';

function ModalityIcon({ modality }: { modality: Modality }) {
  if (modality === 'video') return <Film className="w-4 h-4" />;
  if (modality === 'image') return <ImageIcon className="w-4 h-4" />;
  return <Volume2 className="w-4 h-4" />;
}

export const TopHeader: React.FC = () => {
  const {
    models,
    verifyMap,
    activeModel,
    activeVariant,
    activeTaskId,
    setActiveTaskId,
    switchModel,
    switchingModel,
    colab,
    backendMode,
    privacyBlur,
    setPrivacyBlur,
    setGpuPickerOpen,
    setOnboardingOpen,
    setSettingsOpen,
    navPage
  } = useApp();
  const {language,professional,cloudBusy} = useApp();

  const [dark, setDark] = useState(()=>localStorage.getItem('bc.appearance')!=='light');
  useEffect(()=>{
    document.documentElement.dataset.theme=dark?'dark':'light';
    localStorage.setItem('bc.appearance',dark?'dark':'light');
  },[dark]);
  useEffect(()=>{
    const flip=()=>setDark(value=>!value);
    window.addEventListener('bc-theme',flip);
    return ()=>window.removeEventListener('bc-theme',flip);
  },[]);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', onDocClick);
    return () => document.removeEventListener('mousedown', onDocClick);
  }, []);

  const currentGpu = (colab.gpuTier === 'AUTO' ? 'A100_40G' : colab.gpuTier) as ConcreteGpuTier;

  return (
    <header
      className="bc-top hidden md:flex h-[60px] shrink-0 border-b px-6 items-center justify-between gap-4"
      style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
    >
      {/* 左侧：一键模型切换器 + 动态任务分段 Tab */}
      <div className="flex items-center gap-3 min-w-0 flex-1">
        <div className="relative" ref={menuRef}>
          <button
            type="button"
            disabled={switchingModel || cloudBusy}
            onClick={() => setMenuOpen((o) => !o)}
            className="inline-flex items-center gap-2.5 rounded-full border px-4 py-2 text-[14px] font-semibold transition-colors shadow-[var(--shadow-xs)] whitespace-nowrap shrink-0"
            style={{
              backgroundColor: 'var(--bg-canvas)',
              borderColor: 'var(--border-strong)',
              color: 'var(--text-primary)'
            }}
          >
            <span style={{ color: 'var(--accent)' }}>
              {language ? <LanguageIcon className="w-4 h-4"/> : <ModalityIcon modality={activeModel.modality} />}
            </span>
            <span className="whitespace-nowrap">{switchingModel ? '正在卸载显存并切换...' : language || activeModel.name}</span>
            <span
              className="rounded-md px-2 py-0.5 text-[13px] font-semibold"
              style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent)' }}
            >
              {language ? 'GGUF' : activeVariant.quantization}
            </span>
            <ChevronDown className="w-4 h-4 ml-0.5" style={{ color: 'var(--text-muted)' }} />
          </button>

          {menuOpen && (
            <div
              className="bc-chooser absolute left-0 mt-2 w-[430px] rounded-2xl border p-2 z-40 shadow-[var(--shadow-md)]"
              style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
            >
              <div className="px-3 py-2 flex items-center justify-between">
                <span className="text-[13px] font-semibold" style={{ color: 'var(--text-secondary)' }}>
                  切换模型
                </span>
                <span className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                  语言模型按需加载
                </span>
              </div>

              <div className="flex flex-col gap-1 max-h-[380px] overflow-y-auto">
                <LanguageChoices close={()=>setMenuOpen(false)} />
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
                          setMenuOpen(false);
                          await switchModel(m.id, v.id);
                        }}
                        className="w-full text-left rounded-xl px-3 py-2.5 flex items-center justify-between gap-2 transition-colors border"
                        style={{
                          backgroundColor: isCurrent ? 'var(--accent-soft)' : 'transparent',
                          borderColor: isCurrent ? 'var(--accent-border)' : 'transparent'
                        }}
                      >
                        <div className="flex items-center gap-2.5 min-w-0">
                          <span style={{ color: 'var(--accent)' }}>
                            <ModalityIcon modality={m.modality} />
                          </span>
                          <div className="min-w-0">
                            <div className="flex items-center gap-2">
                              <span className="text-[14px] font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                                {m.name}
                              </span>
                              <span
                                className="rounded px-1.5 py-0.5 text-[12px] font-semibold"
                                style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-secondary)' }}
                              >
                                {v.quantization}
                              </span>
                              {backendMode === 'live' && !hasBuiltinWorkflow(m.id) && (
                                <span
                                  className="rounded px-1.5 py-0.5 text-[11px] font-semibold shrink-0"
                                  style={{ backgroundColor: 'var(--warn-soft)', color: 'var(--warn)' }}
                                >
                                  待补工作流
                                </span>
                              )}
                            </div>
                            <div className="text-[13px] truncate" style={{ color: 'var(--text-muted)' }}>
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
                            className="inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[13px] font-semibold shrink-0"
                            style={{ backgroundColor: 'var(--ok-soft)', color: 'var(--ok)' }}
                          >
                            <CheckCircle2 className="w-3.5 h-3.5" />
                            <span>已就绪</span>
                          </span>
                        ) : (
                          <span
                            className="inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[13px] font-semibold shrink-0"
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
          )}
        </div>

        {/* 在工作台页面展示当前模型的动态任务切换 Tab */}
        {navPage === 'studio' && !professional && !language && (
          <div
            className="hidden lg:flex items-center gap-1 rounded-xl p-1 border overflow-x-auto max-w-full"
            style={{ backgroundColor: 'var(--bg-subtle)', borderColor: 'var(--border-default)' }}
          >
            {activeModel.tasks.map((task) => {
              const selected = task.id === activeTaskId;
              return (
                <button
                  key={task.id}
                  type="button"
                  onClick={() => setActiveTaskId(task.id)}
                  className="rounded-lg px-3 py-1.5 text-[14px] font-medium transition-all whitespace-nowrap shrink-0"
                  style={{
                    backgroundColor: selected ? 'var(--bg-surface)' : 'transparent',
                    color: selected ? 'var(--text-primary)' : 'var(--text-secondary)',
                    boxShadow: selected ? 'var(--shadow-xs)' : 'none'
                  }}
                >
                  {task.label}
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* 右侧：一键换算力卡胶囊 + 锁版本配方徽章 + 录屏打码 + 新手引导 + 设置 */}
      <div className="flex items-center gap-2 shrink-0">
        <button
          type="button"
          onClick={() => setGpuPickerOpen(true)}
          className="inline-flex items-center gap-1.5 rounded-full border px-3.5 py-1.5 text-[13px] font-semibold transition-colors hover:bg-[var(--bg-subtle)] whitespace-nowrap shrink-0"
          style={{
            backgroundColor: 'var(--bg-canvas)',
            borderColor: 'var(--border-default)',
            color: 'var(--text-primary)'
          }}
        >
          <Cpu className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
          <span>{GPU_TIER_SPECS[currentGpu].shortName} · 换卡</span>
        </button>

        <button type="button" className="bc-icon" aria-label="切换主题" title={dark?'浅色界面':'深色界面'} onClick={()=>setDark(!dark)}>
          {dark?<Sun size={17}/>:<Moon size={17}/>}
        </button>

        <button
          type="button"
          onClick={() => setPrivacyBlur(!privacyBlur)} aria-label="录屏打码"
          title={privacyBlur ? '关闭录屏/截图马赛克保护' : '开启录屏/截图马赛克保护'}
          className="inline-flex items-center gap-1.5 rounded-full border px-3 py-2 text-[13px] font-semibold transition-colors whitespace-nowrap shrink-0"
          style={{
            backgroundColor: privacyBlur ? 'var(--accent-soft)' : 'var(--bg-surface)',
            borderColor: privacyBlur ? 'var(--accent-border)' : 'var(--border-default)',
            color: privacyBlur ? 'var(--accent-on-soft)' : 'var(--text-secondary)'
          }}
        >
          {privacyBlur ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
          <span>{privacyBlur ? '已打码' : '录屏打码'}</span>
        </button>

        <button
          type="button"
          onClick={() => setOnboardingOpen(true)} aria-label="新手引导" title="新手引导"
          className="inline-flex items-center gap-1.5 rounded-full border px-3 py-2 text-[14px] font-medium transition-colors hover:bg-[var(--bg-subtle)] whitespace-nowrap shrink-0"
          style={{ borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
        >
          <HelpCircle className="w-4 h-4" />
          <span>新手引导</span>
        </button>

        <button
          type="button"
          onClick={() => setSettingsOpen(true)} aria-label="设置" title="设置"
          className="inline-flex items-center gap-1.5 rounded-full border px-3 py-2 text-[14px] font-medium transition-colors hover:bg-[var(--bg-subtle)] whitespace-nowrap shrink-0"
          style={{ borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
        >
          <Settings className="w-4 h-4" />
          <span>设置</span>
        </button>
      </div>
    </header>
  );
};
