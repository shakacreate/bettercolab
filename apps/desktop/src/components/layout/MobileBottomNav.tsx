import React from 'react';
import { Activity, HardDriveDownload, Images, Sparkles } from 'lucide-react';
import { useApp } from '../../store/AppContext';
import type { NavPage } from '../../types/bettercolab';

const MOBILE_TABS: Array<{
  id: NavPage;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}> = [
  { id: 'studio', label: '创作台', icon: Sparkles },
  { id: 'warehouse', label: '模型仓库', icon: HardDriveDownload },
  { id: 'gallery', label: '作品画廊', icon: Images },
  { id: 'deploy', label: '部署轨道', icon: Activity }
];

export const MobileBottomNav: React.FC = () => {
  const { navPage, setNavPage, verifyMap, models } = useApp();

  const brokenVariantCount = models.reduce((acc, m) => {
    const reports = Object.values(verifyMap[m.id] ?? {});
    return acc + reports.filter((r) => r.verifiedCount > 0 && !r.passed).length;
  }, 0);

  return (
    <nav
      className="grid md:hidden grid-cols-4 fixed bottom-0 left-0 right-0 z-40 border-t h-[70px] px-2 pt-1.5 pb-1"
      style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
    >
      {MOBILE_TABS.map((tab) => {
        const Icon = tab.icon;
        const active = navPage === tab.id;
        return (
          <button
            key={tab.id}
            type="button"
            onClick={() => setNavPage(tab.id)}
            className="flex flex-col items-center justify-center gap-1 min-h-[48px] rounded-2xl transition-colors"
          >
            {/* Google Material 3 宽胶囊指示器 */}
            <div
              className="relative px-4 py-1 rounded-full transition-colors"
              style={{
                backgroundColor: active ? 'var(--accent-soft)' : 'transparent',
                color: active ? 'var(--accent-on-soft)' : 'var(--text-secondary)'
              }}
            >
              <Icon className="w-5 h-5" />
              {tab.id === 'warehouse' && brokenVariantCount > 0 && (
                <span
                  className="absolute -top-1 right-1 min-w-[16px] h-[16px] rounded-full px-1 text-[11px] font-bold leading-[16px] text-center text-white"
                  style={{ backgroundColor: 'var(--warn)' }}
                >
                  {brokenVariantCount}
                </span>
              )}
            </div>
            <span
              className="text-[12px] font-semibold leading-none"
              style={{ color: active ? 'var(--accent-on-soft)' : 'var(--text-secondary)' }}
            >
              {tab.label}
            </span>
          </button>
        );
      })}
    </nav>
  );
};
