import type { Shot } from '../types/bettercolab';

const cameras = ['Push in','Pull out','Pan left','Pan right','Truck left','Truck right','Orbit','Crane up'];
const input = 'w-full min-w-0 bg-transparent rounded-xl border px-3 py-2 text-sm';
const chip = 'border px-3 py-1 rounded-full hover:bg-[var(--accent-soft)] text-xs';

export function Director({parts, change, append, refs}: {
  parts: string[]; change: (parts:string[]) => void; append:(tag:string)=>void; refs:boolean;
}) {
  return <>
    <div className="flex gap-1.5 flex-wrap">
      {[...cameras.map(v => '['+v+']'), ...(refs ? ['@Image1','@Video1','@Audio1'] : [])].map(v =>
        <button type="button" className={chip} key={v} onClick={() => append(v)}>{v}</button>)}
    </div>
    <details className="text-sm rounded-xl border p-3">
      <summary className="cursor-pointer">导演提示词 · 提交时自动拼入正文</summary>
      <div className="grid grid-cols-2 gap-2 mt-3">
        {['主体与动作','场景环境','配乐与立体声音效','镜头过渡'].map((v,i) =>
          <label key={v}>{v}<textarea rows={2} className={input} value={parts[i]}
            onChange={e => change(parts.map((old,j) => i === j ? e.target.value : old))}/></label>)}
      </div>
    </details>
  </>;
}

const blank = (): Shot => ({prompt:'', sound:'', camera:'', durationSec:5});
export function Storyboard({shots, change}:{shots:Shot[]; change:(v:Shot[])=>void}) {
  const update = (i:number, patch:Partial<Shot>) => change(shots.map((v,j) => i === j ? {...v,...patch} : v));
  return <section className="space-y-3 text-sm">
    <label className="flex gap-2"><input type="checkbox" checked={!!shots.length}
      onChange={e => change(e.target.checked ? [blank(),blank()] : [])}/>连续分镜 · 自动尾帧接力和拼接</label>
    {shots.length > 0 && <>
      <p>上方提示词用作全片风格和音色。需本机 FFmpeg，分段原片与合片都保留在本地。</p>
      {shots.map((shot,i) => <div key={i} className="border rounded-2xl p-3 space-y-2">
        <div className="flex justify-between items-center"><b>第 {i+1} 段</b>
          <select className="bg-transparent" aria-label="时长" value={shot.durationSec} onChange={e => update(i,{durationSec:+e.target.value})}>
            {[3,4,5,6,7,8].map(v => <option key={v} value={v}>{v} 秒</option>)}
          </select>
          {shots.length>2 && <button className={chip} onClick={() => change(shots.filter((_,j)=>j!==i))}>移除</button>}
        </div>
        <textarea placeholder="本段画面与动作（必填）" className={input} value={shot.prompt} onChange={e => update(i,{prompt:e.target.value})}/>
        <div className="flex gap-2"><input className={input} placeholder="运镜" value={shot.camera} onChange={e => update(i,{camera:e.target.value})}/>
          <input className={input} placeholder="音效" value={shot.sound} onChange={e => update(i,{sound:e.target.value})}/></div>
      </div>)}
      <button className={chip} disabled={shots.length>=24} onClick={() => change([...shots, blank()])}>＋ 添加分镜</button>
    </>}
  </section>;
}
