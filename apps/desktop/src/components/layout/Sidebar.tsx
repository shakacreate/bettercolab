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
    <aside
      className="hidden md:flex w-[280px] shrink-0 h-full border-r flex-col justify-between p-4 gap-4 overflow-y-auto"
      style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
    >
      <div className="flex flex-col gap-5">
        {/* Google 风格四色几何 Logo 区 */}
        <div className="flex items-center justify-between px-1.5 pt-1">
          <div className="flex items-center gap-2.5">
            <div
              className="w-10 h-10 rounded-2xl border flex items-center justify-center shadow-[var(--shadow-xs)]"
              style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
            >
              <svg viewBox="0 0 24 24" className="w-5 h-5" aria-hidden="true">
                <circle cx="8" cy="8" r="3.4" fill="#4285F4" />
                <circle cx="16" cy="8" r="3.4" fill="#EA4335" />
                <circle cx="8" cy="16" r="3.4" fill="#FBBC04" />
                <circle cx="16" cy="16" r="3.4" fill="#34A853" />
              </svg>
            </div>
            <div>
              <div className="text-[17px] font-bold tracking-tight leading-tight" style={{ color: 'var(--text-primary)' }}>
                BetterColab
              </div>
              <div className="text-[13px] leading-tight" style={{ color: 'var(--text-muted)' }}>
                Google Colab 创作台
              </div>
            </div>
          </div>
          <span
            className="rounded-full px-2.5 py-0.5 text-[12px] font-semibold"
            style={{
              backgroundColor: backendMode === 'live' ? 'var(--ok-soft)' : 'var(--bg-surface)',
              color: backendMode === 'live' ? 'var(--ok)' : 'var(--text-secondary)'
            }}
          >
            {backendMode === 'live' ? '实机后端' : '演示模式'}
          </span>
        </div>

        {/* Google Material 3 大药丸激活导航 */}
        <nav className="flex flex-col gap-1.5">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = navPage === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setNavPage(item.id)}
                className="w-full text-left rounded-full px-4 py-2.5 flex items-center gap-3 transition-all"
                style={{
                  backgroundColor: active ? 'var(--accent-soft)' : 'transparent',
                  color: active ? 'var(--accent-on-soft)' : 'var(--text-secondary)'
                }}
              >
                <div
                  className="w-8 h-8 rounded-full flex items-center justify-center shrink-0"
                  style={{
                    backgroundColor: active ? 'var(--bg-surface)' : 'transparent',
                    color: active ? 'var(--accent)' : 'var(--text-secondary)'
                  }}
                >
                  <Icon className="w-4 h-4" />
                </div>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-1">
                    <span
                      className="text-[15px] font-semibold truncate"
                      style={{ color: active ? 'var(--accent-on-soft)' : 'var(--text-primary)' }}
                    >
                      {item.label}
                    </span>
                    {item.id === 'warehouse' && brokenVariantCount > 0 && (
                      <span
                        className="rounded-full px-2 py-0.5 text-[12px] font-semibold leading-none"
                        style={{ backgroundColor: 'var(--warn-soft)', color: 'var(--warn)' }}
                      >
                        {brokenVariantCount}待补齐
                      </span>
                    )}
                  </div>
                  <div
                    className="text-[13px] truncate"
                    style={{ color: active ? 'var(--accent-on-soft)' : 'var(--text-muted)' }}
                  >
                    {item.sub}
                  </div>
                </div>
              </button>
            );
          })}
        </nav>
      </div>

      <div className="flex flex-col gap-3">
        <ComputeStatusCard />

        <GoogleAccountCard />
      </div>
    </aside>
  );
};
