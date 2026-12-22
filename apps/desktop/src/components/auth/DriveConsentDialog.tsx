import { useEffect, useRef, useState } from 'react';
import { apiClient, ApiError } from '../../services/apiClient';
import { useApp } from '../../store/AppContext';

// A fresh status read also restores the prompt after WS reconnection.
// Never derive authorization state from log text or expose a Google URL.
const nativeWindows='__TAURI_INTERNALS__' in window && /Windows/i.test(navigator.userAgent);
async function launchEntry(url:string) {
  const {invoke}=await import('@tauri-apps/api/core');
  await invoke('open_external_url',{url});
}

export function DriveConsentDialog() {
  const { disconnectColab } = useApp();
  const [prompt, setPrompt] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [entry, setEntry] = useState<{ prompt: string; url: string; until: number }>();
  const [notice, setNotice] = useState('');
  const [opening, setOpening] = useState(false);
  const [now, setNow] = useState(Date.now);
  const link = useRef<HTMLInputElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const consumed = useRef<string>();

  useEffect(() => {
    const controller = new AbortController();
    let timer = 0;
    async function poll() {
      try {
        const status = await apiClient.getColabStatus(controller.signal);
        if (controller.signal.aborted) return;
        const id = status.state === 'connecting' ? status.drivePromptId : undefined;
        setPrompt(id && id !== consumed.current ? id : undefined);
      } catch {
        // A transient loopback error must not dismiss a pending confirmation.
      }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 1200);
    }
    void poll();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, []);

  useEffect(() => {
    setError('');
    setEntry(undefined);
    setNotice('');
    setOpening(false);
    if (!prompt) return;
    dialog.current?.showModal();
    const controller = new AbortController();
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    void apiClient.driveBrowser(prompt, false, controller.signal).then(result => {
      if (!controller.signal.aborted) {
        const t = Date.now();
        setNow(t);
        setEntry({ prompt, url: result.url, until: t + result.remaining * 1000 });
        if(nativeWindows && !result.requested) void launchEntry(result.url).catch(()=>{
          if(!controller.signal.aborted)setNotice('系统未能启动默认浏览器，请复制入口。');
        });
      }
    }).catch(() => {
      if (!controller.signal.aborted) setNotice('未取得本机入口，请尝试重新打开。');
    });
    return () => { controller.abort(); window.clearInterval(tick); };
  }, [prompt]);

  const active = entry?.prompt === prompt ? entry : undefined;
  const seconds = active ? Math.max(0, Math.ceil((active.until - now) / 1000)) : undefined;
  async function reopen() {
    if (!prompt || opening || busy || seconds === 0) return;
    const current = dialog.current;
    setOpening(true);
    setNotice('');
    try {
      const result = await apiClient.driveBrowser(prompt, !nativeWindows);
      if (dialog.current !== current) return;
      const t = Date.now();
      setNow(t);
      setEntry({ prompt, url: result.url, until: t + result.remaining * 1000 });
      if(nativeWindows)await launchEntry(result.url);
      setNotice(nativeWindows || result.requested ? '已请求打开。如果没弹出，请用下方入口。' : '请直接复制入口到浏览器地址栏。');
    } catch {
      if (dialog.current === current) setNotice('未能重开，请先检查本次授权是否还有效。');
    } finally {
      if (dialog.current === current) setOpening(false);
    }
  }
  async function copyEntry() {
    if (!active || seconds === 0) return;
    try {
      await navigator.clipboard.writeText(active.url);
      setNotice('已复制。请打开 Edge 或 Chrome，按 Ctrl+L、Ctrl+V，再按回车。');
    } catch {
      link.current?.select();
      setNotice('已选中本机入口，按 Ctrl+C 复制后粘贴到浏览器地址栏。');
    }
  }

  async function confirm() {
    if (!prompt || busy) return;
    setBusy(true);
    try {
      await apiClient.confirmDrive(prompt);
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 409)) {
        setError('未能通知本地服务，请再试一次。');
        return;
      }
    } finally {
      setBusy(false);
    }
    consumed.current = prompt;
    setPrompt(current => current === prompt ? undefined : current);
  }

  if (!prompt) return null;
  return (
    <dialog key={prompt} ref={dialog} aria-labelledby="drive-consent-title"
      onCancel={event => { event.preventDefault(); void disconnectColab(); }}
      className="m-auto w-[min(500px,90vw)] rounded-3xl p-6 shadow-xl backdrop:bg-black/35"
      style={{ background: 'var(--bg-surface)', color: 'var(--text-primary)' }}>
      <h2 id="drive-consent-title" className="text-lg font-semibold">完成 Google Drive 授权</h2>
      <p className="mt-3 text-sm leading-6" style={{ color: 'var(--text-secondary)' }}>
        在浏览器中选择已绑定的 Google 账号，勾选 Drive 权限并继续。看到授权成功后，再回到这里确认。
      </p>
      <section className="mt-4 rounded-2xl border p-4 text-sm" style={{ borderColor: 'var(--border)' }}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <strong>没有弹出浏览器？</strong>
          <button type="button" className="font-semibold disabled:opacity-60" style={{ color: 'var(--accent)' }}
            disabled={opening || busy || seconds === 0} onClick={reopen}>
            {opening ? '正在请求…' : '重新打开授权页'}
          </button>
        </div>
        {active && seconds !== 0 && <>
          <p className="mt-2 leading-6">也可以复制下方入口，粘贴到本机 Edge 或 Chrome 地址栏。仅本次有效，请勿分享。</p>
          <div className="mt-2 flex items-center gap-2">
            <input ref={link} readOnly type="text" value={active.url} aria-label="本机临时授权入口"
              className="min-w-0 flex-1 rounded-lg border bg-transparent px-2 py-2 font-mono text-xs"
              onFocus={event => event.currentTarget.select()} />
            <button type="button" onClick={copyEntry} className="shrink-0 rounded-full px-3 py-2 font-semibold text-white"
              style={{ background: 'var(--accent)' }}>复制本机入口</button>
          </div>
        </>}
        {notice && <p role="status" className="mt-2 text-sm">{notice}</p>}
      </section>
      <p className="mt-3 text-sm leading-6" style={{ color: 'var(--warn)' }}>
        {seconds === 0 ? '授权等待已结束，请查看实例释放结果。' :
          <>实例可能正在计费。{seconds !== undefined && <b>还剩约 {seconds} 秒。</b>}重开不会重新申请显卡或延长等待。</>}
      </p>
      {error && <p role="alert" className="mt-2 text-sm" style={{ color: 'var(--danger)' }}>{error}</p>}
      <div className="mt-6 flex flex-wrap justify-end gap-2 text-sm font-semibold">
        <button type="button" className="rounded-full px-4 py-2.5" onClick={() => void disconnectColab()}>
          取消连接
        </button>
        <button type="button" className="rounded-full px-5 py-2.5 text-white disabled:opacity-60"
          style={{ background: 'var(--accent)' }} disabled={busy || seconds === 0} onClick={confirm}>
          {busy ? '正在确认…' : '我已授权，继续'}
        </button>
      </div>
    </dialog>
  );
}
