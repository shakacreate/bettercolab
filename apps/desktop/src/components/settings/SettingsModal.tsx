import React, { useState } from 'react';
import { CheckCircle2, Palette, Power, Server, Shield, X } from 'lucide-react';
import { GoogleAccountCard } from '../auth/GoogleAccount';
import { NetworkProxyField } from './NetworkProxyField';
import type { MaintenanceAction } from '../../types/bettercolab';
import { ConfirmActionDialog } from '../common/ConfirmActionDialog';
import { BetterColabApiClient, effectiveBackend } from '../../services/apiClient';
import { useApp } from '../../store/AppContext';

export const SettingsModal: React.FC = () => {
  const {
    settingsOpen, extraDrive, setExtraDrive, cloudBusy,
    setSettingsOpen,
    backendMode,
    setBackendMode,
    backendUrl,
    setBackendUrl,
    config,
    updateConfig,
    maintainConfig,
    privacyBlur,
    setPrivacyBlur,
    autoFillExamplePrompt,
    setAutoFillExamplePrompt
  } = useApp();

  const [probeMsg, setProbeMsg] = useState<string | null>(null);
  const [exitMsg, setExitMsg] = useState<string | null>(null);

  const [maintenance, setMaintenance] = useState<MaintenanceAction | null>(null);

  const exitDesktopApp = async () => {
    const tauriWindow = window as unknown as { __TAURI_INTERNALS__?: unknown };
    if (!tauriWindow.__TAURI_INTERNALS__) {
      setExitMsg('当前在浏览器预览模式中运行；若为桌面版，点击此按钮或右键系统托盘图标可彻底关闭后台进程。');
      return;
    }
    const { invoke } = await import('@tauri-apps/api/core');
    try { await invoke('exit_application'); } catch (err) { setExitMsg(String(err)); }
  };

  if (!settingsOpen) return null;

  const testBackendHealth = async () => {
    setProbeMsg('正在探测本地控制端...');
    try {
      const u = new URL(backendUrl);
      if (!['http:','https:'].includes(u.protocol) || !['localhost','127.0.0.1','[::1]'].includes(u.hostname) ||
          u.pathname !== '/' || u.username || u.password || u.search || u.hash) throw new Error('请输入本机回环地址。');
      const res = await new BetterColabApiClient(u.origin).health();
      setProbeMsg(`连接成功：BetterColab Backend v${res.version} (CLI就绪: ${res.cliReady ? '是' : '否'})`);
    } catch (err) {
      setProbeMsg(`未检测到运行中的后端 (${(err as Error).message})，可继续使用内置演示模式。`);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 backdrop-blur-[2px] p-4">
      <div
        className="w-full max-w-[660px] rounded-3xl border shadow-[var(--shadow-md)] overflow-hidden flex flex-col"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
      >
        <div
          className="px-6 py-4 border-b flex items-center justify-between"
          style={{ borderColor: 'var(--border-default)' }}
        >
          <h2 className="text-[19px] font-bold" style={{ color: 'var(--text-primary)' }}>
            BetterColab 全局设置
          </h2>
          <button
            type="button"
            onClick={() => setSettingsOpen(false)}
            className="rounded-xl p-2 hover:bg-[var(--bg-subtle)]"
            style={{ color: 'var(--text-muted)' }}
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="p-6 flex flex-col gap-5 max-h-[75vh] overflow-y-auto">
          <GoogleAccountCard />
          {/* 运行模式与后端联调 */}
          <div
            className="rounded-2xl border p-4 flex flex-col gap-3"
            style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
          >
            <div className="flex items-center gap-2 text-[15px] font-bold" style={{ color: 'var(--text-primary)' }}>
              <Server className="w-4 h-4" style={{ color: 'var(--accent)' }} />
              <span>运行模式</span>
            </div>

            <div className="grid grid-cols-2 gap-2.5">
              <button
                type="button"
                onClick={() => setBackendMode('mock')}
                className="rounded-xl border p-3 text-left"
                style={{
                  backgroundColor: backendMode === 'mock' ? 'var(--accent-soft)' : 'var(--bg-surface)',
                  borderColor: backendMode === 'mock' ? 'var(--accent)' : 'var(--border-default)'
                }}
              >
                <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
                  内置演示模式 (Mock)
                </div>
                <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                  无需启动后端，完整体验 UI 与校验流
                </div>
              </button>

              <button
                type="button"
                onClick={() => setBackendMode('live')}
                className="rounded-xl border p-3 text-left"
                style={{
                  backgroundColor: backendMode === 'live' ? 'var(--accent-soft)' : 'var(--bg-surface)',
                  borderColor: backendMode === 'live' ? 'var(--accent)' : 'var(--border-default)'
                }}
              >
                <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
                  连接本地控制端 (Live)
                </div>
                <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                  对接真实 google-colab-cli 与 Drive 校验
                </div>
              </button>
            </div>

            <div className="flex items-center gap-2">
              <input
                type="text"
                value={backendUrl}
                onChange={(e) => setBackendUrl(e.target.value)}
                className="flex-1 rounded-xl border px-3 py-2 text-[14px] font-mono outline-none"
                style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
              />
              <button
                type="button"
                onClick={testBackendHealth}
                className="rounded-xl border px-3.5 py-2 text-[14px] font-semibold"
                style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-strong)' }}
              >
                探测健康检查
              </button>
            </div>

            {effectiveBackend(backendUrl) !== backendUrl.replace(/\/+$/, '') && (
              <p className="text-[13px] text-[var(--text-muted)]">
                本次使用 {effectiveBackend(backendUrl)}，下次启动时会重新检测默认端口。
              </p>
            )}
            {probeMsg && (
              <div className="text-[13px]" style={{ color: 'var(--text-secondary)' }}>
                {probeMsg}
              </div>
            )}
          </div>

          <details className="rounded-xl border p-4 bg-[var(--bg-surface)]">
            <summary className="font-semibold cursor-pointer">高级 · 其他云盘</summary>
            <fieldset disabled={cloudBusy} className="mt-3 space-y-3 text-sm">
              <p className="text-[var(--text-muted)]">仅供语言模型读取远端 GGUF 权重。先在云机配置 rclone，再在对话页选择已配置的云盘。成品仍按原设置保存。</p>
              <label className="grid gap-1">其他云盘
                <select aria-label="其他云盘" className="border p-2" value={extraDrive.kind}
                  onChange={e=>setExtraDrive({kind:e.target.value,alias:''})}>
                  <option value="">关闭（默认）</option>
                  <option value="onedrive">OneDrive</option>
                  <option value="s3">S3 / R2</option>
                  <option value="drive">Google Drive · rclone</option>
                </select>
              </label>
              {extraDrive.kind && <label className="grid gap-1">{extraDrive.kind==='s3'?'别名和桶名':'远端别名'}
                <input aria-label="远端别名" className={'border p-2 '+(privacyBlur?'privacy-blur':'')} autoComplete="off" value={extraDrive.alias} maxLength={100}
                  placeholder={extraDrive.kind==='s3'?'s3prod:my-bucket':'mydrive'}
                  onChange={e=>setExtraDrive({...extraDrive,alias:e.target.value})}/>
                <span className="text-xs text-[var(--text-muted)]">别名仅本次运行有效。请勿输入密钥。</span>
              </label>}
            </fieldset>
          </details>
          <NetworkProxyField />
          {/* 路径与备份 */}
          <div className="flex flex-col gap-3">
            <label className="flex flex-col gap-1.5">
              <span className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                本地成品自动保存目录
              </span>
              <input
                type="text"
                value={config.localOutputDir}
                onChange={(e) => updateConfig({ localOutputDir: e.target.value })}
                className={`rounded-xl border px-3.5 py-2.5 text-[14px] font-mono outline-none ${privacyBlur ? 'privacy-blur' : ''}`}
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              />
            </label>

            <label className="flex flex-col gap-1.5">
              <span className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                Google Drive 模型权重目录
              </span>
              <input
                type="text"
                value={config.driveModelsRoot}
                onChange={(e) => updateConfig({ driveModelsRoot: e.target.value })}
                className={`rounded-xl border px-3.5 py-2.5 text-[14px] font-mono outline-none ${privacyBlur ? 'privacy-blur' : ''}`}
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              />
            </label>
            <label className="flex gap-3 items-start rounded-xl border p-3 text-sm">
              <input type="checkbox" checked={!!config.cacheWeightsOnSsd}
                onChange={e=>updateConfig({cacheWeightsOnSsd:e.target.checked})} />
              <span>将 ComfyUI 权重缓存到实例 SSD
                <span className="block text-xs mt-1 text-[var(--text-muted)]">
                  下次部署生效。首次复制需额外时间，缓存随实例释放。预留 18 GiB，空间不足时直接读取 Drive。
                </span>
              </span>
            </label>

            <label
              className="rounded-2xl border p-3.5 flex items-center justify-between cursor-pointer"
              style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
            >
              <div>
                <div className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                  生成成品同时在 Google Drive 留一份备份
                </div>
                <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                  先备份到「我的云端硬盘 / BetterColab / outputs」，再回传到本机
                </div>
              </div>
              <input
                type="checkbox"
                checked={config.backupToDrive}
                onChange={(e) => updateConfig({ backupToDrive: e.target.checked })}
                className="w-5 h-5 accent-[var(--accent)]"
              />
            </label>

            <label
              className="rounded-2xl border p-3.5 flex items-center justify-between cursor-pointer"
              style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
            >
              <div>
                <div className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                  录屏 / 截图隐私打码（马赛克）
                </div>
                <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                  开启后模糊账号邮箱、本地路径、代理地址等敏感信息，顶部栏也可一键切换
                </div>
              </div>
              <input
                type="checkbox"
                checked={privacyBlur}
                onChange={(e) => setPrivacyBlur(e.target.checked)}
                className="w-5 h-5 accent-[var(--accent)]"
              />
            </label>

            <label
              className="rounded-2xl border p-3.5 flex items-center justify-between cursor-pointer"
              style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
            >
              <div>
                <div className="text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                  切换模型或任务时自动填入示例提示词
                </div>
                <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                  默认关闭，留空输入框方便直接粘贴；需要时也可在提示词右上角点击「填入示例」
                </div>
              </div>
              <input
                type="checkbox"
                checked={autoFillExamplePrompt}
                onChange={(e) => setAutoFillExamplePrompt(e.target.checked)}
                className="w-5 h-5 accent-[var(--accent)]"
              />
            </label>
          </div>

          <section className="rounded-2xl border p-4 grid gap-2.5" style={{backgroundColor:'var(--bg-canvas)',borderColor:'var(--border-default)'}}>
            <h3 className="text-[15px] font-bold">应用维护与后台退出</h3>
            <p className="text-[14px]" style={{color:'var(--text-secondary)'}}>
              清理缓存与重置配置均不会删除成品目录中的作品或模型权重；Windows 桌面版也可右键右下角系统托盘图标隐藏或彻底退出后台。
            </p>
            <div className="flex flex-wrap gap-2">
              {([['clear_cache','清理应用运行缓存'],['reset_config','重置本地配置']] as const).map(([id,label]) =>
                <button key={id} type="button" onClick={() => setMaintenance(id)} className="rounded-full border px-4 py-2 text-[14px] font-semibold" style={{borderColor:'var(--border-default)',backgroundColor:'var(--bg-surface)'}}>{label}</button>)}
              <button
                type="button"
                onClick={() => void exitDesktopApp()}
                className="inline-flex items-center gap-1.5 rounded-full border px-4 py-2 text-[14px] font-semibold"
                style={{ borderColor: 'var(--danger-border)', backgroundColor: 'var(--danger-soft)', color: 'var(--danger)' }}
              >
                <Power className="w-4 h-4" />
                <span>彻底退出 BetterColab（关闭后台服务）</span>
              </button>
            </div>
            {exitMsg && (
              <div className="text-[13px]" style={{ color: 'var(--text-secondary)' }}>
                {exitMsg}
              </div>
            )}
          </section>
          {/* 闲置看门狗与主题预留 */}
          <div className="grid grid-cols-2 gap-3">
            <div
              className="rounded-2xl border p-3.5 flex flex-col gap-2"
              style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
            >
              <div className="flex items-center gap-1.5 text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                <Shield className="w-4 h-4" style={{ color: 'var(--ok)' }} />
                <span>闲置自动释放时长</span>
              </div>
              <select
                value={config.idleTimeoutMinutes}
                onChange={(e) => updateConfig({ idleTimeoutMinutes: Number(e.target.value) })}
                className="rounded-xl border px-3 py-2 text-[14px]"
                style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
              >
                {![5, 10, 20, 30].includes(config.idleTimeoutMinutes) &&
                  <option value={config.idleTimeoutMinutes} disabled>{config.idleTimeoutMinutes} 分钟（原设置）</option>}
                {[5, 10, 20, 30].map(n => <option key={n} value={n}>{n} 分钟</option>)}
              </select>
            </div>

            <div
              className="rounded-2xl border p-3.5 flex flex-col gap-1.5"
              style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
            >
              <div className="flex items-center gap-1.5 text-[14px] font-semibold" style={{ color: 'var(--text-primary)' }}>
                <Palette className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                <span>界面主题 (V1)</span>
              </div>
              <div className="text-[14px] font-medium" style={{ color: 'var(--text-primary)' }}>
                清爽浅色工具风
              </div>
              <div className="text-[13px]" style={{ color: 'var(--text-muted)' }}>
                Token 已就绪，V2 开源解锁深色与跟随系统
              </div>
            </div>
          </div>
        </div>

        <div
          className="px-6 py-4 border-t flex justify-end"
          style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
        >
          <button
            type="button"
            onClick={() => setSettingsOpen(false)}
            className="inline-flex items-center gap-1.5 rounded-xl px-5 py-2 text-[14px] font-semibold text-white"
            style={{ backgroundColor: 'var(--accent)' }}
          >
            <CheckCircle2 className="w-4 h-4" />
            <span>保存并关闭</span>
          </button>
        </div>
      </div>
      {maintenance && <ConfirmActionDialog
        title={maintenance === 'clear_cache' ? '清理应用运行缓存？' : '重置本地配置？'}
        confirmLabel={maintenance === 'clear_cache' ? '确认清理' : '确认重置'}
        onClose={() => setMaintenance(null)} onConfirm={() => maintainConfig(maintenance)}>
        <p>{maintenance === 'clear_cache' ? '只清理 BetterColab 管理的运行缓存。' : '将模型、存储等偏好恢复默认；保留当前成品目录、隐私开关与连接设置。'}</p>
        <p>不会删除本地成品（localOutputDir）、模型权重或 Google 登录凭据。</p>
        {backendMode === 'mock' && <p style={{color:'var(--accent)'}}>演示模式不会访问磁盘或 Drive。</p>}
      </ConfirmActionDialog>}
    </div>
  );
};
