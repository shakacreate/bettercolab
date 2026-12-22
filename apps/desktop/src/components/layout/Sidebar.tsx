import React from 'react';
import { Activity, HardDriveDownload, Images, Sparkles } from 'lucide-react';
import { useApp } from '../../store/AppContext';
import type { NavPage } from '../../types/bettercolab';
import { GoogleAccountCard } from '../auth/GoogleAccount';
import { ComputeStatusCard } from './ComputeStatusCard';

const NAV_ITEMS: Array<{
  id: NavPage;
  label: string;
  sub: string;
  icon: React.ComponentType<{ className?: string }>;
}> = [
  { id: 'studio', label: '创作台', sub: '提示词 · 生视频/生图', icon: Sparkles },
  { id: 'warehouse', label: '模型仓库', sub: '本地/云端 · 强校验', icon: HardDriveDownload },
  { id: 'gallery', label: '作品画廊', sub: '本地成品 · 配方复现', icon: Images },
  { id: 'deploy', label: '部署与诊断', sub: '6步轨道 · 实时日志', icon: Activity }
];

export const Sidebar: React.FC = () => {
  const { navPage, setNavPage, backendMode, verifyMap, models } = useApp();

  const brokenVariantCount = models.reduce((acc, m) => {
    const reports = Object.values(verifyMap[m.id] ?? {});
    return acc + reports.filter((r) => r.verifiedCount > 0 && !r.passed).length;
  }, 0);

  return (
    <aside className="bc-rail hidden md:flex">
      <div className="bc-brand">
        <svg width="32" height="32" viewBox="0 0 32 32" aria-hidden="true">
          <defs><linearGradient id="brand-fill" x2=".85" y2="1"><stop stopColor="#6bf4ff"/><stop offset=".5" stopColor="#617fff"/><stop offset="1" stopColor="#916bff"/></linearGradient></defs>
          <rect width="32" height="32" rx="9" fill="url(#brand-fill)"/>
          <path fill="white" fillRule="evenodd" d="M9 6h9a5.3 5.3 0 0 1 3 9.7A5.6 5.6 0 0 1 18 26H9v-8l4.4-2.5v6.7h4.5a2.3 2.3 0 0 0 0-4.6h-3.4l6-3.5-7.1.1V10h4a2 2 0 0 1 0 4H9Z"/>
        </svg>
        <strong>BetterColab</strong><span>1.4.0</span>
      </div>
      <nav aria-label="主导航">
        <p className="bc-eyebrow">工作区</p>
        {NAV_ITEMS.map(({id,label,icon:Icon})=><button type="button" key={id}
          aria-current={navPage===id?'page':undefined} onClick={()=>setNavPage(id)}>
          <Icon className="w-[17px] h-[17px]"/>{label}
          {id==='warehouse' && brokenVariantCount>0 && <small>{brokenVariantCount} 待补齐</small>}
        </button>)}
      </nav>
      <section className="bc-machine">
        <p className="bc-eyebrow">计算资源 <span>{backendMode==='live'?'Google Colab':'演示模式'}</span></p>
        <ComputeStatusCard />
      </section>
      <footer><GoogleAccountCard /></footer>
    </aside>
  );
};
