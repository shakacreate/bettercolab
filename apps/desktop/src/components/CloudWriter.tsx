import { useRef, useState, useEffect } from 'react';
import { Cloud, Send, MessageCircle, SlidersHorizontal, RotateCcw } from 'lucide-react';
import { apiClient, type CloudMachine, type CloudModel, type Profile } from '../services/apiClient';
import { useApp } from '../store/AppContext';

const field = 'min-w-0 w-full rounded-xl p-2 border bg-[var(--bg-surface)]';
const button = 'rounded-full px-4 py-2 border font-medium disabled:opacity-50';

export function LanguageChoices({close}:{close:()=>void}) {
  const {language,setLanguage,setNavPage,backendMode,preparingEnv,cloudBusy} = useApp();
  const [models,setModels] = useState<CloudModel[]>([]);
  const [expanded,expand] = useState(!!language);
  const [failed,fail] = useState(false);
  useEffect(()=>{
    if(backendMode==='live') void apiClient.cloudModels().then(r=>setModels(r.models)).catch(()=>fail(true));
  },[backendMode]);
  if(backendMode!=='live') return null;
  return <>
    <button className="flex justify-between items-center rounded-xl px-3 py-3 font-semibold bg-[var(--bg-subtle)]"
      aria-expanded={expanded} onClick={()=>expand(!expanded)}>
      <span><Cloud className="inline w-4 h-4 mr-2"/>语言模型 · {models.length || '云端'}</span>
      <span className="text-xs text-[var(--accent)]">{expanded?'收起':'展开'}</span>
    </button>
    {expanded && failed && <p role="alert">无法读取语言模型，请检查本机后端版本。</p>}
    {expanded && models.map(m=><button key={m.id} type="button" disabled={cloudBusy || preparingEnv}
      className="flex items-center justify-between p-3 rounded-xl text-sm hover:bg-[var(--bg-subtle)]"
      style={{color:language===m.id?'var(--accent)':'var(--text-primary)'}}
      onClick={()=>{setLanguage(m.id);setNavPage('studio');close();}}>
      <b>{m.id}</b><span className="text-xs">GGUF · {(m.sizeBytes/1e9).toFixed(1)} GB</span>
    </button>)}
    <span className="text-xs font-medium px-3 pt-2 text-[var(--text-muted)]">图像、视频与音频</span>
  </>;
}

export function CloudWriter({onBusy}:{onBusy:(active:boolean)=>void}) {
  const {colab, config, draftParams, setDraftParams, activeModel, activeTaskId, privacyBlur} = useApp();
  const [provider, setProvider] = useState('colab');
  const [machines, setMachines] = useState<CloudMachine[]>([]);
  const [target, select] = useState('');
  const [models, setModels] = useState<CloudModel[]>([]);
  const {language:modelId,auth,refreshAuthStatus,refreshRuntime,setLanguage} = useApp();
  const [profiles,setProfiles] = useState<Profile[]>([]);
  const [label,setLabel] = useState('');
  const [selected,setSelected] = useState('');
  const [confirm,setConfirm] = useState('');
  const [sourceName,setSourceName] = useState('');
  const [storage, setStorage] = useState('');
  const {extraDrive}=useApp();
  const alias=extraDrive.alias.trim();
  const extraName=extraDrive.kind==='s3'?'S3 / R2':extraDrive.kind==='onedrive'?'OneDrive':'Google Drive · rclone';
  useEffect(()=>{setStorage('');},[extraDrive.kind,alias,auth.email,target]);
  const [query, edit] = useState('');
  const [text, setText] = useState('');
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const [turns,setTurns]=useState<{q:string;a:string}[]>([]);
  const [fast,useFast]=useState(false);
  const [sending,setSending]=useState('');
  const last=useRef<HTMLDivElement>(null);
  useEffect(()=>{setTurns([]);edit('');setText('');},[modelId,provider,target,auth.email]);
  useEffect(()=>{if(turns.length||sending) last.current?.scrollIntoView({block:'nearest'});},[turns,sending]);
  const password = useRef<HTMLInputElement>(null);
  const local = provider === 'colab';
  const model = models.find(m => m.id === modelId);
  const ready = local ? colab.state === 'connected' && !colab.activeModelId : Boolean(target);
  const disabled = !model || !ready || Boolean(storage && !alias.trim());
  const canApply = activeModel.tasks.find(t => t.id === activeTaskId)?.inputs.some(i => i.key === 'prompt');
  function resetResult() { setText(''); setMessage(''); setError(''); }
  useEffect(()=>{
    void apiClient.cloudModels().then(r=>setModels(r.models)).catch(()=>setError('读取模型失败'));
    void apiClient.accounts('list').then(r=>setProfiles(r.accounts)).catch(err=>setError(err.message));
  },[]);
  useEffect(()=>{resetResult();},[modelId]);
  const platform = local ? 'google' : provider;
  async function manage(action:string) {
    if (busy) return;
    resetResult(); onBusy(true);
    setBusy(action==='addGoogle' ? '请在浏览器中授权 Google' : '正在处理…');
    setConfirm('');
    try {
      if(action==='unload'){
        await apiClient.cloudUnload();
        await refreshRuntime();
        setMessage('已卸载创作模型，保留当前实例。');return;
      }
      const secret = (!local && action==='save') ? password.current?.value.trim() : undefined;
      if(password.current) password.current.value='';
      select(''); setMachines([]);setSourceName('');
      const r = await apiClient.accounts(action,platform,selected,label.trim(),secret);
      setProfiles(r.accounts);
      if(action==='save'){
        setLabel('');setSelected(r.accounts[r.accounts.length-1].id);
        setMessage('已保存到系统凭据库。');
      } else if(action==='remove'){
        setSelected('');setMessage('已移除保存的凭据，当前登录不变。');
      } else if(local){
        await refreshAuthStatus();
        if(action==='addGoogle') setSelected('');
        setMessage(action==='addGoogle'?'已切换。填写名称可保存新账号。':'已切换 Google 账号。');
      } else {
        setMachines(r.instances || []);
        setSourceName(r.accounts.find(a=>a.id===selected)?.label || '');
        setMessage(r.instances?.some(m=>m.target)?'请选择 SSH 实例，列表有效期 15 分钟。':'没有可直连的运行中实例。');
      }
    } catch(err){setError((err as Error).message);}
    finally {setBusy('');onBusy(false);}
  }
  async function run(action:'discover'|'seed'|'generate') {
    if (busy) return;
    resetResult();
    onBusy(true);
    setBusy(action === 'discover' ? '查询中' : action === 'seed' ? '传输并验证权重中' : '校验缓存并生成中');
    try {
      if (action === 'discover') {
        const secret = password.current?.value.trim() ?? '';
        if (password.current) password.current.value = '';
        select(''); setMachines([]);
        setSourceName("单次查询");
        const rows = (await apiClient.cloudInstances(provider, secret)).instances;
        setMachines(rows);
        setMessage(rows.some(r => r.target) ? '请选择已运行的 SSH 实例，列表有效期 15 分钟。' : '未找到可直连的运行中实例，请在平台检查 SSH 端口。');
      } else {
        const q=query.trim();
        const context=turns.map(t=>'用户：'+t.q+'\n助手：'+t.a).join('\n');
        const current='\n用户：'+q+'\n助手：';
        const prompt=context && current.length<1600 ? context.slice(-(1600-current.length))+current:q;
        if(action==='generate')setSending(q);
        const result = await apiClient.cloudRun(local ? 'colab' : target, modelId, storage ? alias.trim() : '',
          action === 'seed' || (!fast && !storage), action === 'seed' ? '' : prompt, fast && action==='generate');
        if(action==='generate'){setTurns(rows=>[...rows,{q,a:result.text}]);edit('');}
        setMessage(modelId + ' · ' + (action === 'seed' ? '权重已保存，缓存校验通过' :
          result.cacheHit ? '已复用校验通过的 SSD 缓存' : '已载入 SSD 并校验'));
        setText(result.text);
      }
    } catch (err) { setError((err as Error).message); }
    finally { setBusy(''); setSending(''); onBusy(false); }
  }
  const locked = local && colab.state !== 'disconnected';
  return <section className="border rounded-2xl text-sm bg-[var(--bg-surface)]">
    <div className="px-4 py-4 flex flex-wrap gap-2 items-center">
      <Cloud className="w-5 h-5 text-[var(--accent)]"/><h2 className="font-bold text-lg">{modelId}</h2>
      <span className="text-[var(--text-muted)]">云端文本生成 · GGUF {model && (model.sizeBytes/1e9).toFixed(2)} GB</span>
    </div>
    {busy==='请在浏览器中授权 Google' && <button className={button} onClick={()=>void apiClient.cancelLogin()}>取消登录</button>}
    <fieldset disabled={!!busy} className="p-4 pt-2 grid gap-3 min-w-0">
      <details className="rounded-2xl border p-3">
       <summary className="cursor-pointer font-semibold"><SlidersHorizontal className="inline mr-2 w-4 h-4"/>账号与权重 · {local?'Google Colab':provider==='vast'?'Vast.ai':'RunPod'} · {fast?'Hugging Face':storage?extraName:(local?'Google Drive':'云机目录')}</summary>
       <div className="grid gap-3 mt-4">
      <div className="grid md:grid-cols-2 gap-3">
        <label>算力来源<select className={field} value={provider} onChange={e=>{
          if(password.current) password.current.value = '';
          setSelected(""); setConfirm(""); setSourceName(""); setLabel(""); useFast(false);setProvider(e.target.value); setMachines([]); select(''); setStorage(''); resetResult();
        }}>
          <option value="colab">Google Colab · 当前实例</option>
          <option value="runpod">RunPod · 已有 Pod</option>
          <option value="vast">Vast.ai · 已有实例</option>
        </select></label>
        <label>权重来源<select aria-label="权重来源" className={field} value={fast?'hf':storage}
          onChange={e=>{const value=e.target.value;useFast(value==='hf');setStorage(value==='hf'?'':value);resetResult();}}>
          <option value="">{local ? 'Google Drive' : '云机主目录'}</option>
          <option value="hf">Hugging Face · 直拉到 SSD</option>
          {extraDrive.kind && alias && <option value={extraDrive.kind}>{extraName}</option>}
        </select></label>
      </div>
      <div className="rounded-xl bg-[var(--bg-subtle)] p-3 grid gap-3">
        <h3 className="font-semibold">{local?'Google / Colab':provider==='vast'?'Vast.ai':'RunPod'} 账号
          {local && <span className={'ml-2 font-normal '+(privacyBlur?'privacy-blur':'')}>{auth.email || (auth.authenticated?'已绑定':'未登录')}</span>}
        </h3>
        <div className="flex flex-wrap gap-2">
          <select aria-label="已保存账号" className={field+' flex-1 min-w-[140px] '+(privacyBlur?'privacy-blur':'')} value={selected}
            onChange={e=>{setSelected(e.target.value);setConfirm('');select('');setMachines([]);resetResult();}}>
            <option value="">选择已保存账号</option>
            {profiles.filter(p=>p.provider===platform).map(p=><option key={p.id} value={p.id}>{p.label}</option>)}
          </select>
          <button className={button} disabled={!selected || locked} onClick={()=>void manage('select')}>{local?'切换 Google':'用此账号查询实例'}</button>
          <button className={button} disabled={!selected} onClick={()=>confirm==='remove'?void manage('remove'):setConfirm('remove')}>{confirm==='remove'?'确认移除保存的凭据':'移除'}</button>
        </div>
        <div className="flex flex-wrap gap-2">
          <input className={field+' flex-1 min-w-[140px]'+(privacyBlur?' privacy-blur':'')} value={label} maxLength={20} placeholder="账号备注名" onChange={e=>setLabel(e.target.value)}/>
          {!local && <input aria-label="平台只读密钥" placeholder="平台只读 API Key" type="password" autoComplete="off" ref={password} className={field+' flex-1 min-w-[140px]'}/>}
          <button className={button} disabled={!label.trim() || (local && !auth.authenticated)} onClick={()=>void manage('save')}>{local?'保存当前登录':'保存账号'}</button>
          {local ? <button className={button} disabled={locked} onClick={()=>confirm==='google'?void manage('addGoogle'):setConfirm('google')}>{confirm==='google'?'确认切换并打开浏览器':'添加 Google 账号'}</button>
          : <button className={button} onClick={()=>void run('discover')}>仅查询一次</button>}
        </div>
        <p className="text-xs text-[var(--text-muted)]">已保存账号仅存于系统凭据库。{local?(locked?'断开实例后才可切换账号。':'添加前请先保存原账号。授权成功后会切换登录，再保存新账号即可复用。'):'选择账号查询后，再选择运行中的云机。'}</p>
      </div>
      {local ? <div>{ready?'已连接，使用当前实例。':colab.activeModelId?
        <button className={button} onClick={()=>void manage('unload')}>卸载空闲创作模型，保留实例</button>:'请从算力面板选择「仅连接 Colab」。'} 不会自动申请或更换显卡。</div> :
        <><p>查询前 100 项。需配置 SSH 密钥登录并验证 known_hosts。第三方计费由平台管理，请自行停机。</p>
        <div className="grid gap-2">
          {sourceName && <b className={privacyBlur?'privacy-blur':''}>{sourceName}</b>}
          <select aria-label="已有实例" className={field + (privacyBlur ? ' privacy-blur' : '')} value={target} onChange={e=>{select(e.target.value);resetResult();}}>
            <option value="">选择运行中的实例</option>
            {machines.map(m=><option key={m.id} disabled={!m.target} value={m.target}>{m.id} · {m.gpu} · {m.ssh || m.status}</option>)}
          </select>
        </div></>}
      {fast && <p className="text-xs text-[var(--text-muted)]">权重仅在云机 SSD 缓存，释放实例后需重新下载。</p>}
      {storage && <p className="text-xs">使用已配置的 {extraName}。请先保存权重。</p>}
      {model && !fast && <p className="text-xs break-all text-[var(--text-muted)]">来源 {model.source} · {model.revision.slice(0,10)}<br/>
        {storage ? '远端 /BetterColab/models' : local ? config.driveModelsRoot : '~/BetterColab/models'}/gguf/{model.filename}</p>}
      <div className="flex items-center flex-wrap gap-3">
       {!fast && <button className={button} disabled={disabled} onClick={()=>void run('seed')}>下载并保存权重</button>}
      </div>
      <p className="text-xs text-[var(--text-muted)]">首次推理会在云机下载约 0.85 GB 的 llama.cpp 运行时。默认首次发送自动补齐权重。需要 Linux x86-64 和兼容 CUDA 12.8 的 NVIDIA 驱动。</p>
      </div></details>
      {local && colab.activeModelId && <button className={button} onClick={()=>void manage('unload')}>卸载空闲创作模型，保留实例</button>}
      <div className="rounded-2xl bg-[var(--bg-subtle)] p-4 md:p-6 min-h-[270px] max-h-[52vh] overflow-auto space-y-5" role="log" aria-label="聊天记录">
        {!turns.length && !sending && <div className="flex flex-col items-center justify-center text-center min-h-[230px] gap-3">
          <MessageCircle className="w-9 h-9 text-[var(--accent)]"/>
          <h3 className="text-lg font-semibold">想聊点什么？</h3>
          <span className="text-[var(--text-muted)]">{ready?'直接提问，或将提示词带入对话。':local?'连接 Colab 或展开上方设置选择已有云机。':'请先在上方设置中选择运行中的云机。'}</span>
        </div>}
        {turns.map((t,i)=><div key={i} className="space-y-3">
         <div className="ml-auto max-w-[86%] w-fit bg-[var(--accent)] text-white rounded-2xl rounded-tr-sm px-4 py-3 whitespace-pre-wrap break-words">{t.q}</div>
         <p className="text-xs font-semibold text-[var(--text-muted)]">{modelId}</p>
         <div className="rounded-2xl rounded-tl-sm bg-[var(--bg-surface)] w-fit max-w-[95%] px-4 py-3 leading-7 whitespace-pre-wrap break-words" aria-label="云端生成结果">{t.a}</div>
        </div>)}
        {sending && <div className="space-y-3"><div className="ml-auto max-w-[86%] w-fit bg-[var(--accent)] text-white rounded-2xl p-3 break-words">{sending}</div><span>正在等待云端回复…</span></div>}
        <div ref={last}/>
      </div>
      <div className="border rounded-2xl p-3">
       <textarea className="w-full resize-none outline-none bg-transparent p-1" rows={3} maxLength={1600} value={query} onChange={e=>edit(e.target.value)}
        onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing){e.preventDefault();if(!disabled&&query.trim())void run('generate')}}}
        placeholder="输入消息，Enter 发送，Shift + Enter 换行"/>
       <div className="flex flex-wrap gap-2 items-center">
         <button className={button} onClick={()=>{setTurns([]);edit('');resetResult()}}><RotateCcw className="w-4 h-4 inline mr-1"/>新对话</button>
         <button className={button} onClick={()=>edit(String(draftParams.prompt ?? '').slice(0,1600))}>带入提示词</button>
         {text && canApply && <button className={button} onClick={()=>{setDraftParams(prev=>({...prev,prompt:text}));setLanguage('');}}>将回答用于创作</button>}
         <button className={button+' ml-auto bg-[var(--accent)] text-white'} disabled={disabled || !query.trim()} onClick={()=>void run('generate')}><Send className="inline mr-2 w-4 h-4"/>发送</button>
       </div>
      </div>
      <p className="text-xs text-[var(--text-muted)]">仅保留本次对话，每次最多发送最近 1600 字上下文。切换模型或账号会清空对话。</p>
      {(message || busy) && <p role="status">{busy || message}</p>}
      {error && <p role="alert" className="text-[var(--danger)]">{error}</p>}
    </fieldset>
  </section>;
}
