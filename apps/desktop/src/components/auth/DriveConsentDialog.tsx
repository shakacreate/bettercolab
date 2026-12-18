import { useEffect, useRef, useState } from 'react';
import { apiClient, ApiError } from '../../services/apiClient';
import { useApp } from '../../store/AppContext';

// A fresh status read also restores the prompt after WS reconnection.
// Never derive authorization state from log text or expose a Google URL.
export function DriveConsentDialog() {
  const { disconnectColab } = useApp();
  const [prompt, setPrompt] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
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
    if (prompt) dialog.current?.showModal();
  }, [prompt]);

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
    <dialog ref={dialog} aria-labelledby="drive-consent-title"
      onCancel={event => { event.preventDefault(); void disconnectColab(); }}
      className="m-auto w-[min(420px,90vw)] rounded-3xl p-6 shadow-xl backdrop:bg-black/35"
      style={{ background: 'var(--bg-surface)', color: 'var(--text-primary)' }}>
      <h2 id="drive-consent-title" className="text-lg font-semibold">完成 Google Drive 授权</h2>
      <p className="mt-3 text-sm leading-6" style={{ color: 'var(--text-secondary)' }}>
        在浏览器中选择与 BetterColab 绑定的同一账号。如有 Google Drive 权限复选框，请勾选后点「继续」。完成后回到这里确认。
      </p>
      {error && <p role="alert" className="mt-2 text-sm" style={{ color: 'var(--danger)' }}>{error}</p>}
      <div className="mt-6 flex flex-wrap justify-end gap-2 text-sm font-semibold">
        <button type="button" className="rounded-full px-4 py-2.5" onClick={() => void disconnectColab()}>
          取消连接
        </button>
        <button type="button" className="rounded-full px-5 py-2.5 text-white disabled:opacity-60"
          style={{ background: 'var(--accent)' }} disabled={busy} onClick={confirm}>
          {busy ? '正在确认…' : '我已授权，继续'}
        </button>
      </div>
    </dialog>
  );
}
