import React from 'react';
import { X } from 'lucide-react';
import { GoogleAccountCard } from '../auth/GoogleAccount';
import { ComputeStatusCard } from './ComputeStatusCard';

interface MobileComputeSheetProps {
  open: boolean;
  onClose: () => void;
}

export const MobileComputeSheet: React.FC<MobileComputeSheetProps> = ({ open, onClose }) => {
  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-slate-900/40 backdrop-blur-[1px] md:hidden"
      onClick={onClose}
    >
      <div
        className="w-full max-h-[86vh] rounded-t-3xl border-t p-4 pb-6 flex flex-col gap-3 overflow-y-auto shadow-[var(--shadow-md)]"
        style={{ backgroundColor: 'var(--bg-canvas)', borderColor: 'var(--border-default)' }}
        onClick={(e) => e.stopPropagation()}
      >
        {/* 顶部拖拽指示条与标题 */}
        <div className="flex items-center justify-between px-1">
          <div className="w-8" />
          <div className="w-12 h-1.5 rounded-full" style={{ backgroundColor: 'var(--border-strong)' }} />
          <button
            type="button"
            onClick={onClose}
            className="w-8 h-8 rounded-full flex items-center justify-center"
            style={{ backgroundColor: 'var(--bg-subtle)', color: 'var(--text-secondary)' }}
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <ComputeStatusCard />
        <GoogleAccountCard />
      </div>
    </div>
  );
};
