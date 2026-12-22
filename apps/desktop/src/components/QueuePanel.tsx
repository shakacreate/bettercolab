import { useState } from 'react';
import { useApp } from '../store/AppContext';
import type { GenerationJob } from '../types/bettercolab';

const labels = { unconfirmed:'待核对', queued: '等待', running: '生成中', downloading_result: '回传中', completed: '已保存', failed: '失败', cancelled: '已取消' };
const chip = 'rounded-full border px-3 py-1.5 disabled:opacity-40 hover:bg-[var(--accent-soft)]';

export function BatchSettings({ count, setCount, duration }: { duration?: number; count: number; setCount: (n: number) => void }) {
  const { queue, changeQueue, colab, draftParams, activeModel, activeVariant, activeTaskId, jobs } = useApp();
  const samples = jobs.filter(j => !duration && j.status === 'completed' && j.elapsedSeconds &&
    j.gpuTier === colab.gpuTier && j.modelId === activeModel.id && j.variantId === activeVariant.id &&
    j.taskId === activeTaskId && ['resolution','aspect','durationSec','steps','editMode'].every(k =>
      j.params[k] === draftParams[k])).map(j => j.elapsedSeconds!).sort((a,b) => a-b);
  const seconds = samples.length ? count * samples[Math.floor(samples.length / 2)] : 0;
  const rate = colab.cuBurnRatePerHour;
  return <div className="space-y-3 text-sm">
    <div className="flex items-center gap-2 flex-wrap">
      {duration ? <strong>连续分镜 · 共 {duration} 秒</strong> : <><strong>抽卡次数</strong>
      {[1, 2, 4, 8].map(n => <button key={n} className={chip} aria-pressed={n === count}
        style={n === count ? {background: 'var(--accent)', color: 'white'} : {}} onClick={() => setCount(n)}>{n}</button>)}
      <input aria-label="自定义次数" className="w-16 border rounded-xl p-1 bg-transparent" type="number" min={1} max={64}
        value={count} onChange={e => setCount(Math.max(1, Math.min(64, Math.floor(+e.target.value))))}/></>}
    </div>
    <p style={{color:'var(--text-secondary)'}}>{seconds ? `按同卡同参数的 ${samples.length} 条记录，本批约 ${Math.ceil(seconds/60)} 分钟${rate > 0 ? ' · ' + (seconds*rate/3600).toFixed(2) + ' CU' : ''}，不含部署和排队。` : '暂无同卡同参数记录，采样后按实测步速估算剩余时间。'}{count > 1 && '每条使用不同随机种子。'}</p>
    <label className="flex gap-2"><input type="checkbox" checked={queue.autoDisconnect} disabled={queue.releasing}
      onChange={e => void changeQueue({autoDisconnect:e.target.checked})}/>全部排队任务结束并确认本地回传后释放 GPU（仅本轮）</label>
    <label className="flex gap-2"><input type="checkbox" checked={queue.pauseOnError}
      onChange={e => void changeQueue({pauseOnError:e.target.checked})}/>遇错暂停后续任务</label>
  </div>;
}

export function QueuePanel() {
  const { jobs, queue, changeQueue, cancelJob } = useApp();
  const pending = queue.pending;
  const move = (i:number, delta:number) => {
    const order = [...pending];
    [order[i], order[i+delta]] = [order[i+delta], order[i]];
    void changeQueue({pending:order});
  };
  const rows = [...jobs.filter(j => ['running','downloading_result'].includes(j.status)),
    ...pending.map(id => jobs.find(j => j.id === id)).filter((j): j is GenerationJob => Boolean(j)),
    ...jobs.filter(j => ['unconfirmed','failed','completed','cancelled'].includes(j.status)).slice(0,8)];
  return <section className="rounded-3xl border p-4 space-y-2 text-sm" style={{background:'var(--bg-surface)', borderColor:'var(--border-default)'}}>
    <header className="flex justify-between items-center"><strong>{queue.releasing ? '正在核对释放' : '串行排程'} · {pending.length} 项等待</strong>
      <button className={chip} disabled={queue.releasing} onClick={() => void changeQueue({paused:!queue.paused})}>{queue.paused ? '继续排程' : '暂停后续'}</button></header>
    {queue.paused && <p style={{color:'var(--warn)'}}>已暂停，当前任务会继续。GPU 仍可能计费。</p>}
    <div className="max-h-64 overflow-y-auto">
      {rows.map(j => {
        const i = pending.indexOf(j.id);
        return <div key={j.id} className="flex items-center gap-2 py-2 border-t">
          <div className="flex-1 min-w-0">
            <div className="truncate">{i >= 0 && (i+1) + '. '}{String(j.params.prompt || j.taskId)} · {j.params.seed}</div>
            {j.errorMessage && <p role="status" className="select-text text-xs mt-1 break-words" style={{color:'var(--danger)'}}>{j.errorMessage}</p>}
          </div>
          <span className="text-right text-xs" title={j.driveBackupPath || j.errorMessage}>
            {j.status==='unconfirmed' ? j.stepLabel || '待核对' : labels[j.status]} {Math.round(j.progress)}%
            {j.cloudState && <span className="block">Drive · {j.cloudState==='failed' && (j.status==='failed'||j.status==='cancelled') ? '未生成成品' : ({off:'未开启',waiting:'等待回执',saved:'已校验',failed:'未保存',unknown:'待核对'})[j.cloudState]}</span>}
            {j.localOutputPath && <span className="block">本地已保存</span>}
          </span>
          {i >= 0 && <><button className={chip} disabled={!i} onClick={() => move(i,-1)}>上移</button>
            <button className={chip} disabled={i === pending.length-1} onClick={() => move(i,1)}>下移</button></>}
          {(i >= 0 || (j.status === 'running' && !queue.recovery?.startsWith('正在只读'))) && <button className={chip} onClick={() => cancelJob(j.id)}>取消</button>}
        </div>;
      })}
    </div>
  </section>;
}

export function BatchGrid({render}: {render: (job: import('../types/bettercolab').GalleryItem) => React.ReactNode}) {
  const {gallery, changeGallery, redraw, stitch} = useApp();
  const [selected, select] = useState('');
  const batches = [...new Set(gallery.map(i => i.batchId).filter((id): id is string => Boolean(id)))];
  const batch = batches.includes(selected) ? selected : batches[0];
  if (!batch) return null;
  const items = gallery.filter(i => i.batchId === batch);
  const rejected = items.filter(i => !i.favorite).map(i => i.id);
  return <section className="border rounded-2xl p-4 space-y-3 text-sm" style={{background:'var(--bg-surface)',borderColor:'var(--border-default)'}}>
    <div className="flex flex-wrap items-center gap-2">
      <strong>同批对比</strong>
      <select aria-label="选择批次" className="rounded-lg border p-1 bg-transparent" value={batch} onChange={e => select(e.target.value)}>
        {batches.map(id => <option key={id} value={id}>批次 {id.slice(0,8)} · {gallery.filter(i => i.batchId === id).length} 件</option>)}
      </select>
      {items.some(i => i.segment) && <button className={chip} onClick={() => void stitch(batch)}>重新拼接最新分段</button>}
      <button className={chip} disabled={!rejected.length} onClick={() => {
        if (window.confirm('将本批 ' + rejected.length + ' 件未收藏作品移至本地 bettercolab_trash 目录？保留云端备份。'))
          void changeGallery(rejected,'archive');
      }}>清理未收藏</button>
    </div>
    <div className="grid grid-cols-2 gap-3 max-h-[480px] overflow-y-auto">
      {items.map(i => <div key={i.id} className="min-w-0 space-y-2">
        {i.segmentCount && <div>{i.segment ? '第 ' + i.segment + ' 段' : '完整合片'}</div>}
        {render(i)}
        {i.segment && <button className={chip} onClick={() => void redraw(i)}>重抽本段</button>}
        <button className={chip} onClick={() => void changeGallery([i.id], i.favorite ? 'unfavorite' : 'favorite')}>{i.favorite ? '★ 已收藏' : '☆ 收藏'} · {i.params.seed ?? '合片'}</button>
      </div>)}
    </div>
  </section>;
}
