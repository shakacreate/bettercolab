import { useState } from 'react';
import { formatBytes } from '../../data/catalog';
import { useApp } from '../../store/AppContext';
import type { UninstallScope } from '../../types/bettercolab';
import { ConfirmActionDialog } from '../common/ConfirmActionDialog';

const locations: [UninstallScope, string][] = [['drive','仅云端 Drive'], ['local','仅本地备份'], ['both','云端与本地']];
export function UninstallModal({modelId, variantId}: {modelId: string; variantId: string}) {
  const {models, verifyMap, uninstall, setCleanupTarget, backendMode} = useApp();
  const report = verifyMap[modelId]?.[variantId];
  const [scope, setScope] = useState<UninstallScope>(report?.files.some(f=>f.actualBytes > 0 || f.hasPartFile) ? 'drive':'local');
  const [residual, setResidual] = useState(true);
  const model = models.find(m => m.id === modelId);
  const variant = model?.variants.find(v => v.id === variantId);
  if (!model || !variant) return null;
  const measured = report?.files.reduce((n, f) => n + f.actualBytes, 0);
  return <ConfirmActionDialog title="卸载 / 清理文件" confirmLabel={residual ? '确认清理残留' : '确认卸载权重'}
    onClose={() => setCleanupTarget(null)}
    onConfirm={() => uninstall(modelId,{variantId,scope,cleanResidualsOnly:residual})}>
    <p><strong>{model.name}</strong> · {variant.label}</p>
    {backendMode === 'mock' && <p style={{color:'var(--accent)'}}>演示模式：仅模拟清理，不访问本地文件或 Drive。</p>}
    <div className="font-semibold">清理位置</div>
    <div className="flex flex-wrap gap-2">
      {locations.map(([id,label]) => <button type="button" key={id} aria-pressed={scope === id} onClick={() => setScope(id)}
        className="rounded-full border px-3 py-2 font-semibold" style={{backgroundColor:scope === id ? 'var(--accent-soft)' : 'var(--bg-surface)',color:scope === id ? 'var(--accent-on-soft)' : 'var(--text-secondary)',borderColor:scope === id ? 'var(--accent)' : 'var(--border-default)'}}>{label}</button>)}
    </div>
    <label className="flex items-start gap-2 rounded-2xl p-3" style={{backgroundColor:'var(--bg-canvas)'}}>
      <input type="checkbox" checked={residual} onChange={e => setResidual(e.target.checked)} className="mt-1 accent-[var(--accent)]"/>
      <span><strong>仅清理下载残留</strong><br/>只删除该版本的 .part、.tmp、.aria2 文件，保留完整权重。</span>
    </label>
    <p className="tabular-nums" style={{color:'var(--text-secondary)'}}>
      {residual ? '预计释放：残留大小未单独统计。' : scope === 'local' ? '预计释放：本地副本未单独统计。' :
        measured === undefined ? '预计释放：尚无校验记录。' :
          `预计释放：Drive 上次实测约 ${formatBytes(measured)}${scope === 'both' ? '；本地副本另计' : ''}。`}
      实际释放量以完成结果为准。
    </p>
    <p>{residual ? '' : '将删除所选位置的该版本权重和残留文件，使用前需要重新下载。'}不会删除成品或移动作品目录。</p>
  </ConfirmActionDialog>;
}
