import { useEffect, useState } from 'react';
import { apiClient, type LocalModel } from '../services/apiClient';

const button = 'rounded-xl border px-3 py-1.5 disabled:opacity-50';
const field = 'w-full rounded-xl border p-2 bg-[var(--bg-surface)]';

export function LocalWriter({ prompt, apply }: { prompt:string; apply:(value:string)=>void }) {
  const [models, setModels] = useState<LocalModel[]>([]);
  const [id, select] = useState('qwen3-0.6b');
  const [query, edit] = useState('');
  const [answer, setAnswer] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const model = models.find(m => m.id === id);
  async function refresh() {
    try { setModels((await apiClient.localModels()).models); }
    catch { setError('本地语言模型服务不可用，请核对后台版本。'); }
  }
  useEffect(() => {
    if (busy !== '下载中') return;
    const timer = window.setInterval(() => void refresh(), 1500);
    return () => window.clearInterval(timer);
  }, [busy]);

  async function run(download:boolean) {
    if (busy) return;
    setError('');
    setBusy(download ? '下载中' : '本机推理中');
    try {
      if (download) setModels((await apiClient.installLocalModel(id)).models);
      else setAnswer((await apiClient.writeLocally(id, query.trim())).text);
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  }
  return <details className="rounded-xl p-3 text-sm bg-[var(--bg-subtle)]"
    onToggle={e => { if (e.currentTarget.open) void refresh(); }}>
    <summary className="cursor-pointer font-semibold">本地 AI 写作 · CPU 离线推理</summary>
    <div className="mt-3 grid gap-2">
      <p>首次下载从 Hugging Face 获取权重。文本留在本机，不申请显卡。已连接的 Colab 仍按原费率运行。</p>
      <select aria-label="本地语言模型" className={field} value={id} disabled={!!busy}
        onChange={e => { select(e.target.value); setAnswer(''); setError(''); }}>
        {models.map(m => <option key={m.id} value={m.id}>
          {m.filename.replace('.gguf','')} · {(m.sizeBytes/1e9).toFixed(2)} GB {m.installed && '· 已下载'}
        </option>)}
      </select>
      {model && <p className="text-xs break-all">来源 · {model.source}</p>}
      <textarea className={field} placeholder="输入问题，或描述希望生成的提示词" rows={3} value={query}
        maxLength={1200} disabled={!!busy} onChange={e => edit(e.target.value)} />
      <div className="flex flex-wrap gap-2">
        <button className={button} disabled={!!busy || !prompt} onClick={() => edit(('请润色以下创作提示词，直接给出成稿。'+prompt).slice(0,1200))}>引用当前提示词</button>
        {model && <button className={button} disabled={!!busy} onClick={() => void run(true)}>
          {model.installed ? '校验并修复' : '下载到本机'}
        </button>}
        <button className={button} disabled={!!busy || !model?.installed || !query.trim()} onClick={() => void run(false)}>本地生成</button>
      </div>
      {busy && <p role="status">{busy} {model && busy === '下载中' && Math.floor(100 * model.downloadedBytes/model.sizeBytes) + '%'}</p>}
      {error && <p role="alert" className="text-[var(--danger)]">{error}</p>}
      {answer && <><textarea className={field} rows={5} value={answer} onChange={e => setAnswer(e.target.value)}/>
        <button className={button} disabled={!!busy} onClick={() => apply(answer)}>用结果替换当前提示词</button></>}
    </div>
  </details>;
}
