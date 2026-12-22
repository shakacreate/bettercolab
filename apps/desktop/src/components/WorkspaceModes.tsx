import {useEffect,useState,useRef} from 'react';
import {ArrowUpRight,CheckCircle2,CloudDownload,FolderDown,HardDrive,Loader2,Workflow} from 'lucide-react';
import {useApp} from '../store/AppContext';
import {apiClient} from '../services/apiClient';

const desktop='__TAURI_INTERNALS__' in window && /Windows/i.test(navigator.userAgent);
type Info=Awaited<ReturnType<typeof apiClient.exportInfo>>;
type Session=Awaited<ReturnType<typeof apiClient.panel>>;
const primary="inline-flex items-center justify-center gap-2 rounded-full px-5 py-2.5 font-semibold text-white bg-[var(--accent)] disabled:opacity-50";
const alt="border rounded-full px-4 py-2 font-medium disabled:opacity-50";
export function ExportRecovery(){
 const {jobs,queue,config,colab,auth,setEffectiveOutput,privacyBlur,cloudBusy,setCloudBusy}=useApp();
 const [info,update]=useState<Info>();
 const [hint,notify]=useState('');
 const [retrieving,setRetrieving]=useState('');
 const signature=jobs.map(j=>j.id+j.status).join();
 useEffect(()=>{
   let live=true;
   void apiClient.exportInfo().then(r=>{if(live){update(r);setEffectiveOutput(r.path)}}).catch(()=>{});
   return ()=>{live=false};
 },[signature,queue.recovery,auth.email,auth.authenticated,config.localOutputDir,colab.state,setEffectiveOutput]);
 async function retry(id:string){
   setRetrieving(id);setCloudBusy(true);
   try{
    const result=await apiClient.retryExport(id);
    notify('已重新下载 · '+result.localPath);
    update(await apiClient.exportInfo());
   } catch(e){notify((e as Error).message)}
   finally{setRetrieving('');setCloudBusy(false)}
 }
 if(!info || (!info.errors.length && !info.pending.length && !hint))return null;
 return <aside className="rounded-2xl p-4 mb-4 border bg-[var(--bg-surface)] text-sm grid gap-2">
  {!!info.errors.length && <details><summary className="cursor-pointer font-semibold"><FolderDown className="inline mr-2 w-4 h-4"/>
    {info.path?'本地保存位置已调整 ·':'本机目录不可写，请在创作台更改保存位置'} <span className={privacyBlur?'privacy-blur':'break-all'}>{info.path}</span></summary>
    <p className={privacyBlur?'privacy-blur':'break-all'}>{info.errors.join(' / ')}</p></details>}
  {info.pending.map(p=><div key={p.id} className="flex flex-wrap items-center gap-2">
   <div className="flex-1 min-w-0"><strong>{p.modelId} · {p.id.slice(0,8)}</strong>
     {p.drive?<p className="break-all select-text">已存入 {p.path?.replace('/content/drive/MyDrive/','我的云端硬盘 / ') || p.modelId} · 挂载原账号可取回</p>:<p>{p.cloud==='unknown'?'云端回执待核对，请保留原实例':'请保留原实例'}</p>}</div>
   <button className={alt} disabled={cloudBusy} onClick={()=>void retry(p.id)}>{retrieving===p.id?'下载并校验中…':'重新下载'}</button>
  </div>)}
  {hint && <p role="status" className={privacyBlur?'privacy-blur':'break-all'}>{hint}</p>}
 </aside>
}

export function WorkspaceModes({onActive}:{onActive:(active:boolean)=>void}){
 const {config,professional,setProfessional,language,activeModel,activeVariant,cloudBusy,setCloudBusy,
   updateConfig,connectColab,colab,refreshRuntime,preparingEnv,pipeline,setNavPage,jobs}=useApp();
 const [source,choose]=useState('drive');
 const [flows,setFlows]=useState(true);
 const [session,setSession]=useState<Session>({});
 const [notice,say]=useState('');
 const [working,setWorking]=useState(false);
 const chat=!!language;
 const blocked=cloudBusy||preparingEnv||pipeline.overallStatus==='running'||jobs.some(j=>['queued','running','downloading_result'].includes(j.status));
 const supported=chat || activeModel.pinnedEnv.engine==='comfyui';
 const h3=!chat && activeModel.id==='minimax-h3' && activeVariant.id==='int8' && colab.gpuTier==='T4';
 const flight=useRef<AbortController|null>(null);
 const status=useRef(colab.state);
 status.current=colab.state;
 const stage=pipeline.stages.find(s=>s.status==='running');
 const [elapsed,tick]=useState(0);
 useEffect(()=>{
   if(!working)return;
   const begin=Date.now();
   tick(0);
   const timer=window.setInterval(()=>tick(Math.floor((Date.now()-begin)/1000)),1000);
   return ()=>window.clearInterval(timer);
 },[working]);
 useEffect(()=>{
   if(colab.state==='error'||colab.state==='disconnected'){
     if(flight.current){
       flight.current.abort(); flight.current=null;
       setWorking(false);setCloudBusy(false);
       say('连接已中断，已停止准备。请在部署与诊断中核对实例状态。');
     }else say('');
     setSession({});onActive(false);
     return;
   }
   if(colab.state!=='connected'||flight.current)return;
   const controller=new AbortController();
   void apiClient.panel(undefined,controller.signal).then(r=>{
     if(!controller.signal.aborted&&!flight.current){
       setSession(r);onActive(!!r.port);if(r.port)setProfessional(true);
     }
   }).catch(()=>{});
   return ()=>controller.abort();
 },[colab.state,onActive,setProfessional,setCloudBusy]);
 async function invoke(action:string){
  if(working||flight.current)return;
  const controller=new AbortController();
  flight.current=controller;
  const alive=()=>!controller.signal.aborted && flight.current===controller;
  setWorking(true);setCloudBusy(true);say('');
  try{
   if(action==='open' && colab.state!=='connected' && !await connectColab())return;
   if(!alive())return;
   if(action==='unload'){await apiClient.cloudUnload();if(alive())say('空闲模型已卸载，实例已保留。');return}
   const r=await apiClient.panel({action,kind:chat?'chat':'comfy',modelId:language||activeModel.id,variantId:chat?'':activeVariant.id,source,workflows:!chat&&flows,desktopOpen:desktop},controller.signal);
   if(!alive()||status.current!=='connected')return;
   setSession(r);onActive(!!r.port);
   if(action==='close'){say('已结束面板管理，请关闭浏览器旧标签页。实例仍在计费。');return}
   let opened=r.opened;
   if(desktop && r.port){
     try{const {invoke:desktopInvoke}=await import('@tauri-apps/api/core');if(!alive())return;await desktopInvoke('open_external_url',{url:'http://127.0.0.1:'+r.port+'/'});opened=true}
     catch{opened=false}
   }
   if(alive())say(opened?'已请求默认浏览器打开。没有弹窗时可复制本机入口。':'浏览器未响应，请复制本机入口。');
  }catch(e){
   if(!alive())return;
   say((e as Error).message);
   try{const r=await apiClient.panel(undefined,controller.signal);if(alive()){setSession(r);onActive(!!r.port)}}catch{/* keep prior state */}
  }finally{if(alive()){flight.current=null;setWorking(false);setCloudBusy(false);void refreshRuntime().catch(()=>{})}}
 }
 return <section className="bc-modes mb-4 text-sm">
  <div className="flex flex-wrap gap-3 items-center">
   <div className="inline-flex rounded-full border p-1 bg-[var(--bg-surface)]">
    {['Easy · 简易','专业模式'].map((label,i)=><button key={label} aria-pressed={professional===!!i}
      disabled={cloudBusy||!!session.port&&i===0} className={'rounded-full px-4 py-2 font-semibold disabled:opacity-50 '+(professional===!!i?'bg-[var(--accent)] text-white':'')}
      onClick={()=>{setProfessional(!!i);say('')}}>{label}</button>)}
   </div>
   <span className="text-[var(--text-muted)]">{professional?'通过当前实例的 SSH 转发访问原生界面':chat?'对话与提示词':'表单创作'}</span>
  </div>
  {h3 && <div className="mt-3 rounded-2xl border p-4 bg-[var(--bg-surface)]">
    <label className="font-semibold flex items-center gap-2"><input type="checkbox" disabled={blocked||!!session.port||colab.activeModelId==='minimax-h3'}
      checked={!!config.experimentalT4H3} onChange={e=>updateConfig({experimentalT4H3:e.target.checked})}/>
      MiniMax H3 · T4 低显存实验</label>
    <p className="mt-1 text-[var(--text-muted)]">INT8 仍需约 21 GB 主权重。CPU 卸载可能很慢，系统内存不足时会失败。Easy 限单条文生或图生，512×288 或竖屏，3 秒。{professional?'原生工作流参数由你控制，请按此上限设置。可先用 Wan 2.1 1.3B 测试面板。':''}</p>
  </div>}
  {professional && <div className="mt-4 rounded-3xl border bg-[var(--bg-surface)] p-5 md:p-7 space-y-5">
    <h2 className="text-xl font-bold flex items-center gap-2"><Workflow className="w-5 h-5 text-[var(--accent)]"/>{(session.kind|| (chat?'chat':'comfy'))==='chat'?'llama.cpp 原生对话':'ComfyUI 原生工作流'} · {session.modelId||language||activeModel.name}</h2>
    {session.port ? <>
      <div className="p-4 rounded-xl bg-[var(--bg-subtle)]"><CheckCircle2 className="inline w-4 h-4 mr-2"/>本机入口 <code className="select-all font-semibold">http://127.0.0.1:{session.port}/</code>
      <button className="ml-2 underline" onClick={()=>void navigator.clipboard.writeText('http://127.0.0.1:'+session.port+'/').then(()=>say('已复制入口')).catch(()=>say('请手动选中入口复制'))}>复制入口</button>
      {session.kind==='comfy'&&<p className="mt-2">本次导入 {session.workflows||0} 个工作流。在原生面板的 Workflows / Drive 中打开。{config.backupToDrive?'保存节点的默认输出目录映射到 MyDrive/BetterColab/outputs/ComfyUI，原生任务不自动回传本机。':'未启用 Drive 备份，请在释放实例前手动保存原生成品。'}</p>}</div>
      <p>原生任务由面板管理。返回 Easy 前先等待队列结束，并关闭旧标签页。结束面板不会释放显卡。</p>
      <div className="flex flex-wrap gap-2"><button disabled={working} className={primary} onClick={()=>void invoke('reopen')}>重新打开 <ArrowUpRight size={16}/></button>
       <button disabled={working} className={alt} onClick={()=>void invoke('close')}>结束面板会话</button></div>
    </> : !supported?<p>此配方使用独立推理引擎，请在 Easy 中生成。专业模式支持 ComfyUI 配方与 GGUF 对话。</p>:<>
     <div className="grid gap-3 md:grid-cols-2">
      {['drive','hf'].map((v,i)=><button key={v} disabled={blocked} aria-pressed={source===v} onClick={()=>choose(v)}
       className={'rounded-2xl border p-5 text-left '+(source===v?'bg-[var(--accent-soft)] border-[var(--accent)]':'')}>
       <b className="flex items-center gap-2 text-base">{i?<CloudDownload size={18}/>:<HardDrive size={18}/>}{i?'Hugging Face 直拉':'Google Drive 加载'}</b>
       <span className="block mt-2">{i?'直接下载至云机 SSD。实例释放后需重新下载。':'复用已校验的权重，缺失时补齐。SSD 缓存跟随设置。'}</span></button>)}
     </div>
     {!chat && <label className="flex items-start gap-2"><input type="checkbox" disabled={blocked} checked={flows} onChange={e=>setFlows(e.target.checked)}/>
       <span>导入 MyDrive/ComfyUI_Storage/workflows 下的 JSON 工作流，不覆盖同名文件。自定义节点需另行准备。</span></label>}
     {!chat && <p>{config.backupToDrive?'原生默认输出写入 MyDrive/BetterColab/outputs/ComfyUI。':'仅写入实例临时存储，释放前请下载成品。'}</p>}
     <p>默认在 Colab 部署。当前未连接时会申请所选显卡并产生费用。仅本机可访问，没有公网链接。</p>
     <div className="flex flex-wrap gap-2 items-center">
      {chat && colab.activeModelId?<button className={primary} disabled={blocked} onClick={()=>void invoke('unload')}>卸载空闲创作模型，保留实例</button>:
       <button className={primary} disabled={blocked || colab.state==='connecting'||(h3&&!config.experimentalT4H3)} onClick={()=>void invoke('open')}>{working?<Loader2 size={17} className="animate-spin"/>:<ArrowUpRight size={17}/>}{working?'正在准备原生面板…':colab.state==='connected'?'一键部署并打开':'连卡、部署并打开'}</button>}
      <button className={alt} onClick={()=>setNavPage('deploy')}>查看部署日志</button>
     </div>
    </>}
    {working && <p role="status" className="rounded-xl p-3 bg-[var(--bg-subtle)]">{stage?.message||stage?.label||(colab.state==='connected'?'核对引擎与端口':'连接云端')} · 已用 {elapsed} 秒</p>}
    {notice && <p role="status" className="break-words">{notice}</p>}
  </div>}
 </section>
}
