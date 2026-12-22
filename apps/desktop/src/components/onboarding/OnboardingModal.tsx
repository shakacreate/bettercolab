import React, { useState } from 'react';
import {
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  Film,
  FolderOutput,
  Image as ImageIcon,
  ShieldCheck,
  Sparkles,
  Volume2,
  X
} from 'lucide-react';
import { GPU_TIER_SPECS } from '../../data/catalog';
import { useApp } from '../../store/AppContext';
import type { ConcreteGpuTier } from '../../types/bettercolab';

const TASK_RECOMMENDATIONS = [
  {
    id: 'rec-video-hq',
    title: '我想做音画同步、首尾帧可控的高质量视频',
    badge: '视频主力 · 推荐 24GB+ 显存',
    modelId: 'minimax-h3',
    variantId: 'int8',
    modelName: 'MiniMax H3 (INT8)',
    reason: '优先设置视频工作台，用于音画同步与首尾帧创作。',
    icon: Film
  },
  {
    id: 'rec-video-lite',
    title: '我常抢到 T4 / L4 小卡，想快速轻量生成视频',
    badge: '低显存友好 · 12GB+ 可跑',
    modelId: 'wan-2.1',
    variantId: '1.3b-bf16',
    modelName: 'Wan 2.1 (1.3B)',
    reason: '较小的视频模型，适合从简短的构图试验开始。',
    icon: Sparkles
  },
  {
    id: 'rec-image',
    title: '我想用中文精确出图、做人物三视图或首帧底图',
    badge: '图像主力 · 16GB+ 流畅',
    modelId: 'qwen-image-2.1',
    variantId: 'int8',
    modelName: 'Qwen-Image 2.1 (INT8)',
    reason: '优先设置中文图像工作台，用于制作人物图或视频底图。',
    icon: ImageIcon
  },
  {
    id: 'rec-audio',
    title: '我想合成中英文旁白配音或克隆人声',
    badge: '音频合成 · 全显卡秒跑',
    modelId: 'cosyvoice-2',
    variantId: 'fp16',
    modelName: 'CosyVoice 2 (FP16)',
    reason: '优先设置语音工作台，用于旁白和配音任务。',
    icon: Volume2
  }
];

export const OnboardingModal: React.FC = () => {
  const {
    onboardingOpen,
    setOnboardingOpen,
    auth,
    setAccountOpen,
    privacyBlur,
    config,
    updateConfig,
    selectGpuTier,
    switchModel,
    setNavPage,
    verifyMap
  } = useApp();

  const [step, setStep] = useState(1);
  const [selectedRecId, setSelectedRecId] = useState(TASK_RECOMMENDATIONS[0].id);

  if (!onboardingOpen) return null;

  const selectedRec =
    TASK_RECOMMENDATIONS.find((r) => r.id === selectedRecId) ?? TASK_RECOMMENDATIONS[0];

  const handleFinish = async () => {
    updateConfig({
      defaultModelId: selectedRec.modelId,
      defaultVariantId: selectedRec.variantId,
      onboardingCompleted: true
    });
    setOnboardingOpen(false);
    const report = verifyMap[selectedRec.modelId]?.[selectedRec.variantId];
    if (report?.passed) {
      await switchModel(selectedRec.modelId, selectedRec.variantId);
    } else {
      setNavPage('warehouse');
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 backdrop-blur-[2px] p-4">
      <div
        className="w-full max-w-[780px] rounded-3xl border shadow-[var(--shadow-md)] overflow-hidden flex flex-col"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
      >
        {/* 页头 */}
        <div
          className="px-7 py-5 border-b flex items-center justify-between"
          style={{ borderColor: 'var(--border-default)' }}
        >
          <div>
            <div className="text-[13px] font-semibold" style={{ color: 'var(--accent)' }}>
              新手 4 步上手向导 · 第 {step} / 4 步
            </div>
            <h2 className="text-[20px] font-bold mt-0.5" style={{ color: 'var(--text-primary)' }}>
              {step === 1 && '连接你的 Google 账号（纯本地 OAuth2）'}
              {step === 2 && '设置云端权重缓存与本地成品回传目录'}
              {step === 3 && '配置选卡偏好与防烧额度看门狗'}
              {step === 4 && '按你的创作任务，挑一个默认打开的模型'}
            </h2>
          </div>

          <button
            type="button"
            onClick={() => setOnboardingOpen(false)}
            className="rounded-xl p-2 hover:bg-[var(--bg-subtle)]"
            style={{ color: 'var(--text-muted)' }}
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* 进度条 */}
        <div className="grid grid-cols-4 gap-1 px-7 pt-4">
          {[1, 2, 3, 4].map((idx) => (
            <div
              key={idx}
              className="h-1.5 rounded-full transition-all"
              style={{
                backgroundColor: idx <= step ? 'var(--accent)' : 'var(--bg-subtle)'
              }}
            />
          ))}
        </div>

        {/* 主内容区 */}
        <div className="p-7 min-h-[340px] flex flex-col justify-between gap-5">
          {step === 1 && (
            <div className="flex flex-col gap-4">
              <p className="text-[15px]" style={{ color: 'var(--text-secondary)' }}>
                BetterColab 通过本地授权直连你的 Google Colab 与 Google Drive，
                <strong>无需打开浏览器网页点 Colab 单元格</strong>，也绝不暴露任何公网临时链接。
              </p>
              <div
                className="rounded-2xl border p-5 flex items-center justify-between gap-4"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              >
                <div className="flex items-center gap-3.5">
                  <div
                    className="w-11 h-11 rounded-2xl flex items-center justify-center"
                    style={{
                      backgroundColor: auth.authenticated ? 'var(--ok-soft)' : 'var(--accent-soft)',
                      color: auth.authenticated ? 'var(--ok)' : 'var(--accent)'
                    }}
                  >
                    <CheckCircle2 className="w-6 h-6" />
                  </div>
                  <div>
                    <div className="text-[16px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                      {auth.authenticated && privacyBlur ? '已绑定 Google 账号（已打码）' : auth.authenticated ? `已授权账号：${auth.email || 'Google 账号'}` : '尚未完成 Google OAuth2 授权'}
                    </div>
                    <div className="text-[14px]" style={{ color: 'var(--text-muted)' }}>
                      凭据加密缓存在本机系统密钥库，不上传任何第三方服务器
                    </div>
                  </div>
                </div>
                <button
                  type="button"
                  onClick={()=>setAccountOpen(true)}
                  className="rounded-xl px-4 py-2.5 text-[14px] font-semibold text-white shrink-0"
                  style={{ backgroundColor: auth.authenticated ? 'var(--ok)' : 'var(--accent)' }}
                >
                  {auth.authenticated ? '管理绑定账号' : '立即登录授权'}
                </button>
              </div>

              <div
                className="rounded-2xl border px-4 py-3 text-[13px] leading-relaxed grid gap-1"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
              >
                <div className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                  新手安装 Google Cloud CLI 小贴士（黑窗别慌）
                </div>
                <div>
                  1. 安装结束若弹出黑色命令行窗口询问 <code className="font-mono font-semibold">(Y/n)?</code>：输入 <code className="font-mono font-semibold">y</code> 回车并完成浏览器登录；
                </div>
                <div>
                  2. 随后出现 <code className="font-mono font-semibold">Pick cloud project to use:</code> 项目列表时：输入 <code className="font-mono font-semibold">1</code> 回车（或直接关掉黑窗，不会产生额外云费用）；
                </div>
                <div>
                  3. 最后点上方「立即登录授权」→「我装好了 · 重新检测」→「开始绑定」即可。
                </div>
              </div>
            </div>
          )}

          {step === 2 && (
            <div className="flex flex-col gap-4">
              <div className="flex flex-col gap-2">
                <label className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                  Google Drive 权重存放根目录（云端高速直下，不走本地带宽）
                </label>
                <input
                  type="text"
                  value={config.driveModelsRoot}
                  onChange={(e) => updateConfig({ driveModelsRoot: e.target.value })}
                  className="rounded-xl border px-3.5 py-2.5 text-[15px] outline-none"
                  style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
                />
              </div>

              <div className="flex flex-col gap-2">
                <label className="text-[14px] font-semibold flex items-center gap-1.5" style={{ color: 'var(--text-primary)' }}>
                  <FolderOutput className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                  <span>本地成品自动回传目录（实例断开作品绝不丢）</span>
                </label>
                <input
                  type="text"
                  value={config.localOutputDir}
                  onChange={(e) => updateConfig({ localOutputDir: e.target.value })}
                  className="rounded-xl border px-3.5 py-2.5 text-[15px] outline-none"
                  style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
                />
              </div>

              <label
                className="rounded-2xl border p-4 flex items-center justify-between cursor-pointer"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              >
                <div>
                  <div className="text-[15px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                    回传本地的同时，在 Google Drive 留一份备份
                  </div>
                  <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                    关闭后仅保存在你的本地硬盘，节省云盘空间
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={config.backupToDrive}
                  onChange={(e) => updateConfig({ backupToDrive: e.target.checked })}
                  className="w-5 h-5 accent-[var(--accent)]"
                />
              </label>
            </div>
          )}

          {step === 3 && (
            <div className="flex flex-col gap-4">
              <div className="flex flex-col gap-2">
                <label className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                  平时优先抢哪张 Colab 显卡？（随时可在左侧栏切换）
                </label>
                <div className="grid grid-cols-3 gap-2.5">
                  {(Object.keys(GPU_TIER_SPECS) as ConcreteGpuTier[]).map((tier) => {
                    const spec = GPU_TIER_SPECS[tier];
                    const selected = config.preferredGpuTier === tier;
                    return (
                      <button
                        key={tier}
                        type="button"
                        onClick={() => selectGpuTier(tier)}
                        className="rounded-xl border p-3 text-left transition-all"
                        style={{
                          backgroundColor: selected ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                          borderColor: selected ? 'var(--accent)' : 'var(--border-default)'
                        }}
                      >
                        <div className="text-[15px] font-bold" style={{ color: 'var(--text-primary)' }}>
                          {spec.shortName}
                        </div>
                        <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                          {spec.badge} · {spec.cuPerHour} CU/h
                        </div>
                      </button>
                    );
                  })}
                </div>
              </div>

              <div
                className="rounded-2xl border p-4 flex items-center justify-between gap-4"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              >
                <div className="flex items-center gap-3">
                  <ShieldCheck className="w-6 h-6 shrink-0" style={{ color: 'var(--ok)' }} />
                  <div>
                    <div className="text-[15px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                      闲置自动释放看门狗（防忘记关机空烧 CU）
                    </div>
                    <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                      无任务且无操作超过设定时间，自动安全释放云端实例
                    </div>
                  </div>
                </div>
                <select
                  value={config.idleTimeoutMinutes}
                  onChange={(e) => updateConfig({ idleTimeoutMinutes: Number(e.target.value) })}
                  className="rounded-xl border px-3 py-2 text-[14px] font-semibold"
                  style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
                >
                  {![5, 10, 20, 30].includes(config.idleTimeoutMinutes) &&
                  <option value={config.idleTimeoutMinutes} disabled>{config.idleTimeoutMinutes} 分钟（原设置）</option>}
                {[5, 10, 20, 30].map(n => <option key={n} value={n}>{n} 分钟</option>)}
              </select>
              </div>
            </div>
          )}

          {step === 4 && (
            <div className="flex flex-col gap-3">
              <p className="text-[14px]" style={{ color: 'var(--text-secondary)' }}>
                选择你想默认打开的工作台。推荐按创作任务分类，不代表对应模型已经通过 GPU 实测。
              </p>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                {TASK_RECOMMENDATIONS.map((rec) => {
                  const Icon = rec.icon;
                  const active = rec.id === selectedRecId;
                  const report = verifyMap[rec.modelId]?.[rec.variantId];
                  return (
                    <button
                      key={rec.id}
                      type="button"
                      onClick={() => setSelectedRecId(rec.id)}
                      className="rounded-2xl border p-4 text-left flex flex-col gap-2 transition-all"
                      style={{
                        backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                        borderColor: active ? 'var(--accent)' : 'var(--border-default)'
                      }}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span
                          className="inline-flex items-center gap-1.5 text-[13px] font-semibold"
                          style={{ color: 'var(--accent)' }}
                        >
                          <Icon className="w-4 h-4" />
                          <span>{rec.modelName}</span>
                        </span>
                        <span
                          className="rounded-full px-2 py-0.5 text-[12px] font-semibold"
                          style={{
                            backgroundColor: report?.passed ? 'var(--ok-soft)' : 'var(--bg-surface)',
                            color: report?.passed ? 'var(--ok)' : 'var(--text-muted)'
                          }}
                        >
                          {!report ? '待校验' : report.passed ? '权重已就绪' : '需补齐权重'}
                        </span>
                      </div>
                      <div className="text-[15px] font-semibold leading-snug" style={{ color: 'var(--text-primary)' }}>
                        {rec.title}
                      </div>
                      <div className="text-[13px] leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        {rec.reason}
                      </div>
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>

        {/* 底部翻页 */}
        <div
          className="px-7 py-4 border-t flex items-center justify-between"
          style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
        >
          <button
            type="button"
            disabled={step === 1}
            onClick={() => setStep((s) => Math.max(1, s - 1))}
            className="inline-flex items-center gap-1.5 rounded-xl border px-4 py-2 text-[14px] font-semibold disabled:opacity-40"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
          >
            <ArrowLeft className="w-4 h-4" />
            <span>上一步</span>
          </button>

          {step < 4 ? (
            <button
              type="button"
              onClick={() => setStep((s) => Math.min(4, s + 1))}
              className="inline-flex items-center gap-1.5 rounded-xl px-5 py-2 text-[14px] font-semibold text-white"
              style={{ backgroundColor: 'var(--accent)' }}
            >
              <span>下一步</span>
              <ArrowRight className="w-4 h-4" />
            </button>
          ) : (
            <button
              type="button"
              onClick={handleFinish}
              className="inline-flex items-center gap-1.5 rounded-xl px-5 py-2 text-[14px] font-semibold text-white"
              style={{ backgroundColor: 'var(--ok)' }}
            >
              <CheckCircle2 className="w-4 h-4" />
              <span>设「{selectedRec.modelName}」为默认并进入</span>
            </button>
          )}
        </div>
      </div>
    </div>
  );
};
