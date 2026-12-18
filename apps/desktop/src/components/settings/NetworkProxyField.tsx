import { useEffect, useState } from 'react';
import { useApp } from '../../store/AppContext';

function safeDisplay(url: string) {
  try {
    const p = new URL(url);
    return ['http:','https:'].includes(p.protocol) && !p.username && !p.password && !p.search && !p.hash && p.pathname === '/' ? p.origin : '';
  } catch { return ''; }
}
export function NetworkProxyField() {
  const {config,saveProxy,privacyBlur} = useApp();
  const [draft,setDraft] = useState(safeDisplay(config.networkProxyUrl || ''));
  const [error,setError] = useState('');
  const [busy,setBusy] = useState(false);
  useEffect(()=>{ setDraft(safeDisplay(config.networkProxyUrl || '')); },[config.networkProxyUrl]);
  return <section className="grid gap-2 rounded-2xl border p-4" style={{borderColor:'var(--border-default)',backgroundColor:'var(--bg-canvas)'}}>
    <label className="grid gap-1.5 text-[14px] font-semibold">出站网络代理
      <input type={privacyBlur ? 'password' : 'text'} value={draft} autoComplete="off" autoCapitalize="off" spellCheck={false}
        onChange={e=>{ const v=e.target.value; if(v.includes('@')){setError('请勿输入含用户名或密码的代理地址。');return;} setDraft(v);setError('');}}
        placeholder="留空跟随系统，或 http://127.0.0.1:7890"
        className="rounded-xl border px-3 py-2 font-mono text-[14px]" style={{backgroundColor:'var(--bg-surface)', borderColor:'var(--border-default)'}}/>
    </label>
    <p className="text-[14px]" style={{color:'var(--text-secondary)'}}>仅填写 HTTP(S) 地址和端口，不含用户名或密码。不会代理本应用的回环连接。</p>
    <div><button type="button" disabled={busy} className="rounded-full px-4 py-2 text-[14px] font-semibold" style={{backgroundColor:'var(--accent-soft)',color:'var(--accent-on-soft)'}}
      onClick={async()=>{setBusy(true);setError('');try {await saveProxy(draft);} catch(e){setError(e instanceof Error ? e.message : '保存失败。');} finally {setBusy(false);}}}>
      {busy ? '正在保存…' : '保存网络代理'}
    </button></div>
    {error && <p role="alert" className="text-[14px]" style={{color:'var(--danger)'}}>{error}</p>}
  </section>;
}
