import { useEffect, useId, useRef, useState } from 'react';
import {
  Check,
  CheckCircle2,
  Copy,
  ExternalLink,
  FolderOpen,
  RefreshCw,
  Settings2,
  UserRound
} from 'lucide-react';
import { useApp } from '../../store/AppContext';
import type { AuthMethod } from '../../types/bettercolab';

const WINGET_INSTALL_CMD = 'winget install -e --id Google.CloudSDK';
const URL_GCLOUD_INSTALLER = 'https://dl.google.com/dl/cloudsdk/channels/rapid/GoogleCloudSDKInstaller.exe';
const URL_GCLOUD_DOCS = 'https://cloud.google.com/sdk/docs/install#windows';
const URL_GCP_CREDENTIALS = 'https://console.cloud.google.com/apis/credentials';
const URL_COLAB_HOME = 'https://colab.research.google.com/';
const URL_DRIVE_HOME = 'https://drive.google.com/drive/my-drive';

async function openOfficialUrl(url: string) {
  const tauriWindow = window as unknown as { __TAURI_INTERNALS__?: unknown };
  if (tauriWindow.__TAURI_INTERNALS__) {
    const { invoke } = await import('@tauri-apps/api/core');
    await invoke('open_external_url', { url });
    return;
  }
  window.open(url, '_blank', 'noopener,noreferrer');
}

async function openOAuthConfigFolder(): Promise<string> {
  const tauriWindow = window as unknown as { __TAURI_INTERNALS__?: unknown };
  if (!tauriWindow.__TAURI_INTERNALS__) {
    return '浏览器预览模式下，请在运行后端的用户主目录下的 .bettercolab 目录中将下载的客户端 JSON 命名为 google-oauth-client.json。';
  }
  const { invoke } = await import('@tauri-apps/api/core');
  const dir = await invoke<string>('get_oauth_config_dir');
  await invoke('open_local_folder', { path: dir });
  return `已打开配置存放目录：${dir}（请把下载的 JSON 重命名为 google-oauth-client.json 放入此文件夹）`;
}

export function GoogleAccountCard() {
  const { auth, backendMode, privacyBlur, setAccountOpen, authBusy } = useApp();
  const statusDotColor = authBusy
    ? 'var(--warn)'
    : auth.authenticated
      ? 'var(--ok)'
      : 'var(--text-muted)';

  return (
    <section
      className="flex flex-col gap-2.5 rounded-2xl border px-3.5 py-3 shadow-[var(--shadow-xs)]"
      style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
    >
      <div className="flex items-center justify-between gap-2 min-w-0">
        <div className="flex items-center gap-1.5 text-[14px] font-semibold min-w-0">
          <UserRound size={16} className="shrink-0" style={{ color: 'var(--accent)' }} />
          <span className="truncate">{backendMode === 'mock' ? 'Google 账号 · 演示' : 'Google 账号'}</span>
        </div>
        <span
          className="inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[12px] font-semibold shrink-0"
          style={{
            backgroundColor: auth.authenticated ? 'var(--ok-soft)' : 'var(--bg-subtle)',
            color: auth.authenticated ? 'var(--ok)' : 'var(--text-secondary)'
          }}
        >
          <span className="w-1.5 h-1.5 rounded-full" style={{ backgroundColor: statusDotColor }} />
          <span>{authBusy ? '授权中' : auth.authenticated ? '已绑定' : '未绑定'}</span>
        </span>
      </div>

      <div
        className={`truncate text-[14px] ${privacyBlur && Boolean(auth.email) ? 'privacy-blur' : ''}`}
        style={{ color: 'var(--text-secondary)' }}
      >
        {authBusy ? '授权处理中…' : auth.authenticated ? auth.email || '已绑定' : auth.email ? '重启后待确认绑定' : '尚未绑定'}
      </div>

      <button
        type="button"
        onClick={() => setAccountOpen(true)}
        className="w-full rounded-full px-3.5 py-2 text-[14px] font-semibold text-center transition-colors"
        style={{
          backgroundColor: auth.authenticated ? 'var(--accent-soft)' : 'var(--accent)',
          color: auth.authenticated ? 'var(--accent-on-soft)' : '#ffffff'
        }}
      >
        {authBusy ? '查看授权' : auth.authenticated ? '登出 / 切换账号' : auth.email ? '确认绑定' : '绑定 Google 邮箱'}
      </button>
    </section>
  );
}

export function GoogleAccountDialog() {
  const {
    auth,
    authBusy,
    authNotice,
    backendMode,
    config,
    privacyBlur,
    loginGoogle,
    logoutGoogle,
    cancelLogin,
    refreshAuthStatus,
    setAccountOpen,
    setSettingsOpen, setProfessional, language, setLanguage, setNavPage, cloudBusy
  } = useApp();
  const ref = useRef<HTMLDialogElement>(null);
  const [method, setMethod] = useState<AuthMethod>('auto');
  const [copiedCmd, setCopiedCmd] = useState(false);
  const [checkingCli, setCheckingCli] = useState(false);
  const [localHint, setLocalHint] = useState('');
  const titleId = useId();
  const android = /Android/i.test(navigator.userAgent);
  const restore = !android && backendMode === 'live' && !auth.authenticated && Boolean(auth.email);

  useEffect(() => {
    const dialog = ref.current;
    const previous = document.activeElement;
    dialog?.showModal();
    return () => {
      dialog?.close();
      if (previous instanceof HTMLElement) previous.focus();
    };
  }, []);

  const pill = 'rounded-full px-4 py-2 text-[14px] font-semibold disabled:opacity-50';
  const linkPill =
    'inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-[13px] font-semibold transition-colors hover:bg-[var(--bg-subtle)]';

  const handleOpenLink = async (url: string) => {
    setLocalHint('');
    try {
      await openOfficialUrl(url);
    } catch (e) {
      setLocalHint(e instanceof Error ? e.message : '打开浏览器失败，请手动复制链接。');
    }
  };

  const handleCopyWinget = async () => {
    try {
      await navigator.clipboard.writeText(WINGET_INSTALL_CMD);
      setCopiedCmd(true);
      window.setTimeout(() => setCopiedCmd(false), 2000);
    } catch {
      setLocalHint(`请手动复制命令：${WINGET_INSTALL_CMD}`);
    }
  };

  const handleRefreshCli = async () => {
    setCheckingCli(true);
    setLocalHint('');
    try {
      await refreshAuthStatus();
    } finally {
      setCheckingCli(false);
    }
  };

  const handleOpenConfigDir = async () => {
    setLocalHint('');
    try {
      const msg = await openOAuthConfigFolder();
      setLocalHint(msg);
    } catch (e) {
      setLocalHint(e instanceof Error ? e.message : '无法打开配置目录。');
    }
  };

  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId}
      onCancel={(e) => {
        e.preventDefault();
        setAccountOpen(false);
      }}
      className="m-auto w-[calc(100%-2rem)] max-w-[540px] max-h-[88vh] overflow-y-auto rounded-[24px] border p-5 md:p-6 text-[14px] shadow-[var(--shadow-md)] backdrop:bg-slate-900/35"
      style={{ backgroundColor: 'var(--bg-surface)', color: 'var(--text-primary)', borderColor: 'var(--border-default)' }}
    >
      <h2 id={titleId} className="text-[19px] font-bold">
        绑定与管理 Google 邮箱
      </h2>

      <div className="my-4 grid gap-3">
        <p className={Boolean(auth.email) && privacyBlur ? 'privacy-blur font-semibold' : 'font-semibold'}>
          {auth.authenticated ? `已绑定：${auth.email || 'Google 账号'}` : restore ? '检测到已保存的账号。重启后请点一次「确认绑定」以恢复当前会话。' : '当前没有绑定 Google 账号。'}
        </p>

        {backendMode === 'live' && !android && <button type="button"
          className="rounded-xl border py-2 px-3 font-medium text-[var(--accent)]"
          disabled={!!authBusy || cloudBusy}
          onClick={()=>{setAccountOpen(false);setProfessional(false);setNavPage('studio');setLanguage(language || 'qwen3.5-9b');}}>
          多账号管理 · Google / RunPod / Vast.ai
        </button>}
        {backendMode === 'mock' ? (
          <p style={{ color: 'var(--warn)' }}>演示模式不会连接 Google。真实绑定请在设置中连接本地后端。</p>
        ) : android ? (
          <p style={{ color: 'var(--text-secondary)' }}>
            使用系统账号选择器授权，需要 Google Play 服务和已获 Google 授权的应用签名。
          </p>
        ) : (
          <>
            <label className="grid gap-1.5 font-semibold">
              登录方式
              <select
                value={method}
                disabled={Boolean(authBusy)}
                onChange={(e) => setMethod(e.target.value as AuthMethod)}
                className="rounded-xl border px-3 py-2 font-normal"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              >
                <option value="auto">自动选择（推荐 · 官方 Google CLI）</option>
                <option value="adc">Google Cloud CLI（ADC 快捷授权）</option>
                <option value="custom">高级：自备桌面 OAuth 客户端</option>
              </select>
            </label>

            {method !== 'custom' && auth.adcAvailable && !auth.authenticated && !restore && (
              <div
                className="rounded-2xl border p-3.5 flex items-start gap-2.5"
                style={{ backgroundColor: 'var(--ok-soft)', borderColor: 'var(--ok-border)' }}
              >
                <CheckCircle2 className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--ok)' }} />
                <div className="text-[13px] leading-relaxed" style={{ color: 'var(--text-primary)' }}>
                  <strong>本机已就绪：</strong>点击下方「开始绑定」会自动打开系统浏览器，选择你的 Google 账号并点击「允许」即可直接连接 Colab，无需自建任何项目或填密钥。
                </div>
              </div>
            )}

            {method !== 'custom' && auth.adcAvailable === false && !restore && (
              <div
                className="rounded-2xl border p-4 grid gap-3"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              >
                <div className="text-[14px] font-bold" style={{ color: 'var(--text-primary)' }}>
                  首次使用 3 步快速准备（装一次永久可用，无需自建 OAuth）
                </div>
                <p className="text-[13px] leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  由于 Google 限制了 Colab 权限范围，桌面端通过官方 <strong>Google Cloud CLI</strong> 发起授权即可直接过审弹窗登录：
                </p>

                <div className="grid gap-2">
                  <div className="text-[13px] font-semibold">1. 安装官方 Google Cloud CLI（任选一种）</div>
                  <div className="flex flex-wrap gap-2">
                    <button
                      type="button"
                      onClick={() => void handleOpenLink(URL_GCLOUD_INSTALLER)}
                      className="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-[13px] font-semibold text-white"
                      style={{ backgroundColor: 'var(--accent)' }}
                    >
                      <ExternalLink className="w-3.5 h-3.5" />
                      <span>直链下载 Windows 安装包 (.exe)</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleOpenLink(URL_GCLOUD_DOCS)}
                      className={linkPill}
                      style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
                    >
                      <ExternalLink className="w-3.5 h-3.5" />
                      <span>官方安装说明</span>
                    </button>
                  </div>

                  <div
                    className="rounded-xl border px-3 py-2 flex items-center justify-between gap-2"
                    style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
                  >
                    <code className="text-[12px] font-mono truncate" style={{ color: 'var(--text-primary)' }}>
                      {WINGET_INSTALL_CMD}
                    </code>
                    <button
                      type="button"
                      onClick={() => void handleCopyWinget()}
                      className="inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[12px] font-semibold shrink-0"
                      style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent-on-soft)' }}
                    >
                      {copiedCmd ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                      <span>{copiedCmd ? '已复制' : '复制 winget 命令'}</span>
                    </button>
                  </div>

                  <div
                    className="rounded-xl border px-3 py-2.5 grid gap-1 text-[13px] leading-relaxed"
                    style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
                  >
                    <div className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                      安装末尾若弹出黑色命令行窗口（gcloud init）怎么选？
                    </div>
                    <div>
                      ① 看到 <code className="font-mono font-semibold">(Y/n)?</code> 提示登录：输入 <code className="font-mono font-semibold">y</code> 回车在浏览器完成登录（或直接关掉黑窗也可）。
                    </div>
                    <div>
                      ② 随后若出现 <code className="font-mono font-semibold">Pick cloud project to use:</code> 列表：输入 <code className="font-mono font-semibold">1</code> 回车（或直接关闭黑窗，BetterColab 用独立授权，不产生 GCP 费用）。
                    </div>
                    <div>
                      ③ 完成后回到本窗口点下方「我装好了 · 重新检测」→「开始绑定」。
                    </div>
                  </div>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                  <div className="text-[13px]" style={{ color: 'var(--text-secondary)' }}>
                    2. 当前出站代理：<strong className={privacyBlur ? 'privacy-blur' : ''}>{config.networkProxyUrl || '跟随系统代理'}</strong>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      setAccountOpen(false);
                      setSettingsOpen(true);
                    }}
                    className={linkPill}
                    style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
                  >
                    <Settings2 className="w-3.5 h-3.5" />
                    <span>去配置代理</span>
                  </button>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                  <span className="text-[13px]" style={{ color: 'var(--text-secondary)' }}>
                    3. 安装完成后无需重启软件，直接点右侧检测：
                  </span>
                  <button
                    type="button"
                    disabled={checkingCli}
                    onClick={() => void handleRefreshCli()}
                    className="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-[13px] font-semibold"
                    style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent-on-soft)' }}
                  >
                    <RefreshCw className={`w-3.5 h-3.5 ${checkingCli ? 'animate-spin' : ''}`} />
                    <span>{checkingCli ? '检测中…' : '我装好了 · 重新检测'}</span>
                  </button>
                </div>
              </div>
            )}

            {method === 'custom' && (
              <div
                className="rounded-2xl border p-4 grid gap-2.5"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              >
                <p className="text-[13px] leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  高级模式供已拥有 Google Colab scope 权限的自备桌面应用使用：在 Google Cloud 控制台下载「桌面应用」OAuth JSON，重命名为{' '}
                  <code className="font-mono font-semibold">google-oauth-client.json</code> 后放入配置目录。已设置 BETTERCOLAB_GOOGLE_OAUTH_CONFIG 时按指定文件名保存。授权 Drive 时请选择同一账号。请勿将配置文件放入源码或聊天框。
                </p>
                {auth.customClientConfigured === false && (
                  <p className="text-[13px] font-semibold" style={{ color: 'var(--warn)' }}>
                    后端暂未检测到 google-oauth-client.json。
                  </p>
                )}
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() => void handleOpenLink(URL_GCP_CREDENTIALS)}
                    className={linkPill}
                    style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
                  >
                    <ExternalLink className="w-3.5 h-3.5" />
                    <span>打开 Google Cloud 凭据页</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleOpenConfigDir()}
                    className={linkPill}
                    style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
                  >
                    <FolderOpen className="w-3.5 h-3.5" />
                    <span>打开配置存放目录</span>
                  </button>
                </div>
              </div>
            )}
          </>
        )}

        {auth.authenticated && (
          <p className="text-[13px]" style={{ color: 'var(--text-secondary)' }}>
            登出会结束当前连接。已保存的登录可在断开实例后从多账号管理中切换。
          </p>
        )}

        <div className="flex flex-wrap items-center gap-2 pt-1">
          <span className="text-[12px]" style={{ color: 'var(--text-muted)' }}>
            快捷检查账号与额度：
          </span>
          <button
            type="button"
            onClick={() => void handleOpenLink(URL_COLAB_HOME)}
            className="inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[12px] font-medium hover:bg-[var(--bg-subtle)]"
            style={{ borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
          >
            <ExternalLink className="w-3 h-3" />
            <span>Google Colab</span>
          </button>
          <button
            type="button"
            onClick={() => void handleOpenLink(URL_DRIVE_HOME)}
            className="inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[12px] font-medium hover:bg-[var(--bg-subtle)]"
            style={{ borderColor: 'var(--border-default)', color: 'var(--text-secondary)' }}
          >
            <ExternalLink className="w-3 h-3" />
            <span>Google Drive</span>
          </button>
        </div>

        {(localHint || authNotice) && (
          <div
            role="status"
            aria-live="polite"
            className="rounded-2xl px-3.5 py-3 text-[13px]"
            style={{ backgroundColor: 'var(--bg-canvas)' }}
          >
            {localHint || authNotice}
          </div>
        )}
      </div>

      <div className="flex flex-wrap justify-end gap-2">
        <button
          type="button"
          autoFocus
          className={pill + ' border'}
          style={{ borderColor: 'var(--border-default)' }}
          onClick={() => setAccountOpen(false)}
        >
          关闭
        </button>
        {authBusy === 'login' || authBusy === 'cancel' ? (
          <button
            type="button"
            disabled={authBusy === 'cancel'}
            className={pill}
            style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent-on-soft)' }}
            onClick={cancelLogin}
          >
            {authBusy === 'cancel' ? '正在取消…' : '取消本次绑定'}
          </button>
        ) : (
          <>
            {auth.authenticated && (
              <button
                type="button"
                disabled={Boolean(authBusy)}
                className={pill + ' border'}
                style={{ color: 'var(--danger)', borderColor: 'var(--danger-border)' }}
                onClick={logoutGoogle}
              >
                确认登出
              </button>
            )}
            <button
              type="button"
              disabled={Boolean(authBusy)}
              className={pill + ' text-white'}
              style={{ backgroundColor: 'var(--accent)' }}
              onClick={() => loginGoogle(android ? 'auto' : method, auth.authenticated)}
            >
              {authBusy ? '处理中…' : auth.authenticated ? '切换 Google 账号' : restore && method === 'auto' ? '确认绑定' : '开始绑定'}
            </button>
          </>
        )}
      </div>
    </dialog>
  );
}
