import { useEffect, useId, useRef, useState, type ReactNode } from 'react';

type Props = {
  title: string;
  confirmLabel: string;
  onConfirm: () => Promise<void>;
  onClose: () => void;
  children: ReactNode;
};

// Mounted only while open. Native modal focus trapping and return-focus also work
// when launched from the settings sheet / manifest drawer on a narrow screen.
export function ConfirmActionDialog({title, confirmLabel, onConfirm, onClose, children}: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const pending = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const titleId = useId();
  useEffect(() => {
    const dialog = ref.current;
    const previous = document.activeElement;
    dialog?.showModal();
    return () => { dialog?.close(); if (previous instanceof HTMLElement) previous.focus(); };
  }, []);
  async function confirm() {
    if (pending.current) return;
    pending.current = true;
    setBusy(true); setError('');
    try { await onConfirm(); onClose(); }
    catch (e) { setError(e instanceof Error ? e.message : '操作失败，请重新核对存储状态。'); }
    finally { pending.current = false; setBusy(false); }
  }
  return <dialog ref={ref} aria-labelledby={titleId}
    onCancel={e => { e.preventDefault(); if (!pending.current) onClose(); }}
    className="m-auto w-[calc(100%-2rem)] max-w-[480px] max-h-[85vh] overflow-y-auto rounded-[24px] border p-5 md:p-6 text-[14px] shadow-[var(--shadow-md)] backdrop:bg-slate-900/35"
    style={{backgroundColor:'var(--bg-surface)', color:'var(--text-primary)', borderColor:'var(--border-default)'}}>
    <h2 id={titleId} className="text-[19px] font-bold">{title}</h2>
    <fieldset disabled={busy} className="my-4 grid gap-3 text-[14px]">{children}</fieldset>
    {error && <p role="alert" className="mb-3 rounded-2xl px-3 py-2" style={{backgroundColor:'var(--danger-soft)',color:'var(--danger)'}}>{error}</p>}
    <div className="flex flex-wrap justify-end gap-2">
      <button autoFocus type="button" disabled={busy} onClick={onClose} className="rounded-full border px-4 py-2 font-semibold" style={{borderColor:'var(--border-default)'}}>取消</button>
      <button type="button" disabled={busy} onClick={confirm} className="rounded-full px-4 py-2 font-semibold text-white disabled:opacity-60" style={{backgroundColor:'var(--danger)'}}>{busy ? '处理中…' : confirmLabel}</button>
    </div>
  </dialog>;
}
