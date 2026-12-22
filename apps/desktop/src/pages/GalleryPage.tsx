import { BatchGrid } from '../components/QueuePanel';
import React, { useEffect, useState } from 'react';
import { Cloud, Copy, Film, HardDrive, Image as ImageIcon, RotateCcw, Volume2, X } from 'lucide-react';
import { useApp } from '../store/AppContext';
import type { GalleryItem, OutputType } from '../types/bettercolab';

const GalleryMediaPlayer: React.FC<{
  item: GalleryItem;
  privacyBlur: boolean;
  compact?: boolean;
}> = ({ item, privacyBlur, compact = false }) => {
  const [src, setSrc] = useState('');
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let active = true;
    setFailed(false);
    setSrc('');
    const tauriWindow = window as unknown as { __TAURI_INTERNALS__?: unknown };
    if (!item.localPath || privacyBlur || !tauriWindow.__TAURI_INTERNALS__) return;
    if (compact && item.outputType === 'audio') return;
    void import('@tauri-apps/api/core')
      .then(({ convertFileSrc }) => {
        if (active) setSrc(convertFileSrc(item.localPath));
      })
      .catch(() => {
        if (active) setFailed(true);
      });
    return () => {
      active = false;
    };
  }, [item.localPath, item.outputType, privacyBlur, compact]);

  if (!src || failed) return null;

  if (compact) {
    if (item.outputType === 'image') {
      return (
        <img
          src={src}
          alt={item.modelName}
          onError={() => setFailed(true)}
          className="absolute inset-0 w-full h-full object-cover"
        />
      );
    }
    if (item.outputType === 'video') {
      return (
        <video
          src={src}
          muted
          playsInline
          preload="metadata"
          onError={() => setFailed(true)}
          className="absolute inset-0 w-full h-full object-cover"
        />
      );
    }
    return null;
  }

  if (item.outputType === 'video') {
    return (
      <video
        src={src}
        controls
        playsInline
        preload="metadata"
        onError={() => setFailed(true)}
        className="w-full max-h-[320px] rounded-2xl bg-black object-contain"
      />
    );
  }
  if (item.outputType === 'image') {
    return (
      <img
        src={src}
        alt={item.modelName}
        onError={() => setFailed(true)}
        className="w-full max-h-[320px] rounded-2xl bg-black/10 object-contain"
      />
    );
  }
  return (
    <div className="rounded-xl p-3 border" style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}>
      <audio src={src} controls onError={() => setFailed(true)} className="w-full" />
    </div>
  );
};

export const GalleryPage: React.FC = () => {
  const { gallery, loadGalleryParamsToStudio, privacyBlur } = useApp();
  const [filter, setFilter] = useState<'all' | OutputType>('all');
  const [selected, setSelected] = useState<GalleryItem | null>(null);

  const items = gallery.filter((i) => (filter === 'all' ? true : i.outputType === filter));

  return (
    <div className="flex flex-col gap-5 pb-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-[22px] font-bold tracking-tight" style={{ color: 'var(--text-primary)' }}>
            作品画廊
          </h1>
          <p className="text-[14px] mt-0.5" style={{ color: 'var(--text-secondary)' }}>
            本机作品与生成参数 · 云端备份位于「我的云端硬盘 / BetterColab / outputs / 模型名」
          </p>
        </div>

        <div
          className="inline-flex items-center gap-1 rounded-xl p-1 border"
          style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
        >
          {[
            { id: 'all', label: '全部作品' },
            { id: 'video', label: '视频' },
            { id: 'image', label: '图像' },
            { id: 'audio', label: '音频' }
          ].map((tab) => (
            <button
              key={tab.id}
              type="button"
              onClick={() => setFilter(tab.id as 'all' | OutputType)}
              className="rounded-lg px-3.5 py-1.5 text-[14px] font-semibold"
              style={{
                backgroundColor: filter === tab.id ? 'var(--accent-soft)' : 'transparent',
                color: filter === tab.id ? 'var(--accent)' : 'var(--text-secondary)'
              }}
            >
              {tab.label}
            </button>
          ))}
        </div>
      </div>

      <BatchGrid render={item => <GalleryMediaPlayer item={item} privacyBlur={privacyBlur}/>}/>
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
        {items.map((item) => (
          <div
            key={item.id}
            onClick={() => setSelected(item)}
            className="rounded-2xl border overflow-hidden cursor-pointer transition-all hover:shadow-[var(--shadow-sm)] flex flex-col"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
          >
            {/* 视觉预览封面 */}
            <div
              className="h-[176px] p-4 flex flex-col justify-between text-white relative overflow-hidden"
              style={{
                background:
                  item.accentGradient ??
                  'linear-gradient(135deg, #1E3A8A 0%, #0F172A 60%, #0F766E 100%)'
              }}
            >
              <GalleryMediaPlayer item={item} privacyBlur={privacyBlur} compact />
              <div className="relative z-10 flex items-center justify-between gap-2">
                <span className="inline-flex items-center gap-1.5 rounded-full bg-black/45 backdrop-blur px-2.5 py-1 text-[13px] font-semibold">
                  {item.outputType === 'video' ? (
                    <Film className="w-3.5 h-3.5" />
                  ) : item.outputType === 'image' ? (
                    <ImageIcon className="w-3.5 h-3.5" />
                  ) : (
                    <Volume2 className="w-3.5 h-3.5" />
                  )}
                  <span>{item.modelName}</span>
                </span>
                <span className="rounded-full bg-black/40 backdrop-blur px-2.5 py-0.5 text-[12px] font-semibold">
                  {item.variantId.toUpperCase()}
                </span>
              </div>

              <div className="relative z-10 text-[13px] text-white/95 line-clamp-2 rounded-lg bg-black/35 px-2.5 py-1 backdrop-blur-sm">
                {String(item.params.prompt ?? item.params.text ?? '')}
              </div>
            </div>

            {/* 卡片信息区 */}
            <div className="p-4 flex flex-col gap-3 flex-1 justify-between">
              <div className="flex items-center flex-wrap gap-2 text-[13px]">
                <span
                  className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-semibold"
                  style={{ backgroundColor: 'var(--ok-soft)', color: 'var(--ok)' }}
                >
                  <HardDrive className="w-3.5 h-3.5" />
                  <span>本地已保存</span>
                </span>
                {item.driveBackedUp && (
                  <span
                    className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-semibold"
                    style={{ backgroundColor: 'var(--accent-soft)', color: 'var(--accent)' }}
                  >
                    <Cloud className="w-3.5 h-3.5" />
                    <span>Drive 已备份</span>
                  </span>
                )}
              </div>

              <div
                className={`text-[13px] font-mono truncate ${privacyBlur ? 'privacy-blur' : ''}`}
                style={{ color: 'var(--text-muted)' }}
              >
                {item.localPath}
              </div>

              <button
                type="button"
                hidden={Array.isArray(item.params.segments)}
                onClick={(e) => {
                  e.stopPropagation();
                  loadGalleryParamsToStudio(item);
                }}
                className="w-full inline-flex items-center justify-center gap-1.5 rounded-xl border px-3 py-2 text-[14px] font-semibold hover:bg-[var(--bg-subtle)]"
                style={{ borderColor: 'var(--border-strong)', color: 'var(--text-primary)' }}
              >
                <RotateCcw className="w-4 h-4" />
                <span>载入同款参数继续改</span>
              </button>
            </div>
          </div>
        ))}
      </div>

      {/* 详情弹窗 */}
      {selected && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/35 p-4">
          <div
            className="w-full max-w-[620px] rounded-3xl border shadow-[var(--shadow-md)] overflow-hidden"
            style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
          >
            <div className="px-6 py-4 border-b flex items-center justify-between" style={{ borderColor: 'var(--border-default)' }}>
              <h3 className="text-[18px] font-bold" style={{ color: 'var(--text-primary)' }}>
                {selected.modelName} · 作品配方详情
              </h3>
              <button
                type="button"
                onClick={() => setSelected(null)}
                className="rounded-xl p-2 hover:bg-[var(--bg-subtle)]"
              >
                <X className="w-5 h-5" />
              </button>
            </div>
            <div className="p-6 flex flex-col gap-4 max-h-[82vh] overflow-y-auto">
              <GalleryMediaPlayer item={selected} privacyBlur={privacyBlur} />
              <div className={`text-[13px] font-mono rounded-xl p-3 border ${privacyBlur ? 'privacy-blur' : ''}`} style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}>
                <div>本地路径：{selected.localPath}</div>
                {selected.driveBackupPath && <div className="break-all mt-2">Drive · {selected.driveBackupPath.replace('/content/drive/MyDrive/','我的云端硬盘 / ')}
                  <button className="block mt-2 text-sm underline" onClick={async()=>{
                    const filename=selected.driveBackupPath?.split('/').pop();
                    if(!filename)return;
                    const url='https://drive.google.com/drive/search?q='+encodeURIComponent(filename);
                    try{
                      if('__TAURI_INTERNALS__' in window){
                        const {invoke}=await import('@tauri-apps/api/core');
                        await invoke('open_external_url',{url});
                      }else window.open(url,'_blank','noopener,noreferrer');
                    }catch{window.prompt('请复制文件名到 Google Drive 搜索',filename)}
                  }}>在 Drive 搜索此作品</button></div>}
                <div>锁定配方：{selected.recipeVersion}</div>
              </div>
              <pre
                className="text-[13px] font-mono rounded-xl p-3.5 border overflow-x-auto"
                style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
              >
                {JSON.stringify(selected.params, null, 2)}
              </pre>
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => navigator.clipboard?.writeText(JSON.stringify(selected.params, null, 2))}
                  className="inline-flex items-center gap-1.5 rounded-xl border px-4 py-2 text-[14px] font-semibold"
                  style={{ borderColor: 'var(--border-strong)' }}
                >
                  <Copy className="w-4 h-4" />
                  <span>复制参数</span>
                </button>
                <button
                  type="button"
                  hidden={Array.isArray(selected.params.segments)}
                  onClick={() => {
                    loadGalleryParamsToStudio(selected);
                    setSelected(null);
                  }}
                  className="inline-flex items-center gap-1.5 rounded-xl px-4 py-2 text-[14px] font-semibold text-white"
                  style={{ backgroundColor: 'var(--accent)' }}
                >
                  <RotateCcw className="w-4 h-4" />
                  <span>载入同款参数到工作台</span>
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
