import React, { useState } from 'react';
import {
  CheckCircle2,
  ClipboardCopy,
  Loader2,
  Play,
  ShieldAlert,
  Terminal
} from 'lucide-react';
import { useApp } from '../store/AppContext';
import type { LogEntry, PipelineStageStatus } from '../types/bettercolab';

function stageBadge(status: PipelineStageStatus) {
  switch (status) {
    case 'done':
      return { text: '已完成', bg: 'var(--ok-soft)', color: 'var(--ok)' };
    case 'running':
      return { text: '进行中', bg: 'var(--accent-soft)', color: 'var(--accent)' };
    case 'blocked':
      return { text: '校验阻断', bg: 'var(--danger-soft)', color: 'var(--danger)' };
    case 'error':
      return { text: '异常', bg: 'var(--danger-soft)', color: 'var(--danger)' };
    default:
      return { text: '等待中', bg: 'var(--bg-subtle)', color: 'var(--text-muted)' };
  }
}

export const DeployLogsPage: React.FC = () => {
  const { pipeline, startDeploy, activeModel, activeVariant, logs, openVerifyDrawer, privacyBlur } = useApp();
  const [levelFilter, setLevelFilter] = useState<'ALL' | LogEntry['level']>('ALL');

  const visibleLogs = logs.filter((l) => (levelFilter === 'ALL' ? true : l.level === levelFilter));

  const copyAllLogs = () => {
    const text = visibleLogs.map((l) => `[${l.timestamp}] [${l.level}] [${l.source}] ${l.message}`).join('\n');
    navigator.clipboard?.writeText(text);
  };

  return (
    <div className="flex flex-col gap-5 pb-6 h-full">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-[22px] font-bold tracking-tight" style={{ color: 'var(--text-primary)' }}>
            6 阶段自动化部署流水线 & 运行诊断
          </h1>
          <p className="text-[14px] mt-0.5" style={{ color: 'var(--text-secondary)' }}>
            彻底告别卡在黑盒 Step 4：每一步状态、耗时与校验闸门结果一目了然
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2.5">
          <button
            type="button"
            onClick={() => startDeploy('minimax-h3', 'fp8', true)}
            className="inline-flex items-center gap-1.5 rounded-xl border px-3.5 py-2 text-[14px] font-semibold"
            style={{
              backgroundColor: 'var(--danger-soft)',
              borderColor: 'var(--danger-border)',
              color: 'var(--danger)'
            }}
          >
            <ShieldAlert className="w-4 h-4" />
            <span>演示：缺文件阻断保护</span>
          </button>

          <button
            type="button"
            onClick={() => startDeploy(activeModel.id, activeVariant.id, false)}
            className="inline-flex items-center gap-1.5 rounded-xl px-4 py-2 text-[14px] font-semibold text-white"
            style={{ backgroundColor: 'var(--accent)' }}
          >
            <Play className="w-4 h-4" />
            <span>一键部署 {activeModel.name}</span>
          </button>
        </div>
      </div>

      {/* 6 阶段可视化轨道：手机端纵向物流时间轴，电脑端 6 列横排 */}
      <div
        className="rounded-2xl border p-4 md:p-5 flex flex-col gap-4 shadow-[var(--shadow-xs)]"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
      >
        <div className="flex flex-col md:grid md:grid-cols-2 xl:grid-cols-6 gap-3">
          {pipeline.stages.map((stage, idx) => {
            const badge = stageBadge(stage.status);
            const isLast = idx === pipeline.stages.length - 1;
            return (
              <div key={stage.id} className="relative flex md:block gap-3">
                {/* 手机端左侧时间轴节点与连线 */}
                <div className="flex md:hidden flex-col items-center pt-1 shrink-0">
                  <div
                    className="w-7 h-7 rounded-full flex items-center justify-center text-[13px] font-bold border-2"
                    style={{
                      backgroundColor: badge.bg,
                      borderColor: badge.color,
                      color: badge.color
                    }}
                  >
                    {idx + 1}
                  </div>
                  {!isLast && (
                    <div
                      className="w-0.5 flex-1 my-1"
                      style={{ backgroundColor: 'var(--border-strong)' }}
                    />
                  )}
                </div>

                <div
                  className="flex-1 rounded-2xl border p-3.5 flex flex-col gap-2"
                  style={{
                    backgroundColor: 'var(--bg-canvas)',
                    borderColor:
                      stage.status === 'blocked'
                        ? 'var(--danger)'
                        : stage.status === 'running'
                          ? 'var(--accent)'
                          : 'var(--border-default)'
                  }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="hidden md:inline text-[13px] font-bold tabular-nums" style={{ color: 'var(--text-muted)' }}>
                      STEP {idx + 1}
                    </span>
                    <span className="md:hidden text-[15px] font-bold" style={{ color: 'var(--text-primary)' }}>
                      {stage.label}
                    </span>
                    <span
                      className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[12px] font-semibold"
                      style={{ backgroundColor: badge.bg, color: badge.color }}
                    >
                      {stage.status === 'running' && <Loader2 className="w-3 h-3 animate-spin" />}
                      {stage.status === 'done' && <CheckCircle2 className="w-3 h-3" />}
                      {stage.status === 'blocked' && <ShieldAlert className="w-3 h-3" />}
                      <span>{badge.text}</span>
                    </span>
                  </div>

                  <div className="hidden md:block text-[15px] font-bold" style={{ color: 'var(--text-primary)' }}>
                    {stage.label}
                  </div>

                  <div
                    className={`text-[13px] leading-snug md:min-h-[36px] ${privacyBlur && stage.message ? 'privacy-blur' : ''}`}
                    style={{ color: 'var(--text-secondary)' }}
                  >
                    {stage.message ?? ({done:'已完成',pending:'等待上一阶段完成',running:'正在执行',blocked:'等待处理',error:'执行失败'})[stage.status]}
                  </div>

                  {stage.durationMs !== undefined && (
                    <div className="text-[12px] tabular-nums" style={{ color: 'var(--text-muted)' }}>
                      耗时 {(stage.durationMs / 1000).toFixed(2)}s
                    </div>
                  )}
                </div>
              </div>
            );
          })}
        </div>

        {pipeline.overallStatus === 'blocked' && pipeline.targetModelId && pipeline.targetVariantId && (
          <div
            className="rounded-2xl border p-4 flex items-center justify-between gap-4"
            style={{ backgroundColor: 'var(--danger-soft)', borderColor: 'var(--danger-border)' }}
          >
            <div className="text-[14px] font-semibold" style={{ color: 'var(--danger)' }}>
              第 4 步 Manifest Gate 已拦截此次部署：检测到 Google Drive 上存在缺失文件或 .part 残留！
            </div>
            <button
              type="button"
              onClick={() => openVerifyDrawer(pipeline.targetModelId!, pipeline.targetVariantId!)}
              className="rounded-xl px-4 py-2 text-[14px] font-semibold text-white shrink-0"
              style={{ backgroundColor: 'var(--danger)' }}
            >
              打开清单仅补齐缺失文件
            </button>
          </div>
        )}
      </div>

      {/* 结构化诊断日志控制台 */}
      <div
        className="flex-1 min-h-[260px] rounded-2xl border p-5 flex flex-col gap-3 shadow-[var(--shadow-xs)]"
        style={{ backgroundColor: 'var(--bg-surface)', borderColor: 'var(--border-default)' }}
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2 text-[16px] font-bold" style={{ color: 'var(--text-primary)' }}>
            <Terminal className="w-4 h-4" style={{ color: 'var(--accent)' }} />
            <span>实时诊断日志流</span>
          </div>

          <div className="flex items-center gap-2">
            {(['ALL', 'INFO', 'WARN', 'ERROR'] as const).map((lv) => (
              <button
                key={lv}
                type="button"
                onClick={() => setLevelFilter(lv)}
                className="rounded-lg border px-2.5 py-1 text-[13px] font-semibold"
                style={{
                  backgroundColor: levelFilter === lv ? 'var(--accent-soft)' : 'var(--bg-canvas)',
                  borderColor: levelFilter === lv ? 'var(--accent)' : 'var(--border-default)',
                  color: levelFilter === lv ? 'var(--accent)' : 'var(--text-secondary)'
                }}
              >
                {lv === 'ALL' ? '全部' : lv}
              </button>
            ))}

            <button
              type="button"
              onClick={copyAllLogs}
              className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1 text-[13px] font-semibold hover:bg-[var(--bg-subtle)]"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-primary)' }}
            >
              <ClipboardCopy className="w-3.5 h-3.5" />
              <span>复制日志</span>
            </button>
          </div>
        </div>

        <div
          className="flex-1 rounded-xl border p-3.5 font-mono text-[13px] leading-relaxed overflow-y-auto flex flex-col gap-1.5"
          style={{ backgroundColor: '#12151C', borderColor: '#252B38', color: '#E2E8F0' }}
        >
          {visibleLogs.map((entry) => (
            <div key={entry.id} className="flex items-start gap-2.5">
              <span className="text-slate-400 shrink-0 tabular-nums">{entry.timestamp}</span>
              <span
                className="font-bold shrink-0 w-[48px]"
                style={{
                  color:
                    entry.level === 'ERROR'
                      ? '#F87171'
                      : entry.level === 'WARN'
                        ? '#FBBF24'
                        : '#34D399'
                }}
              >
                {entry.level}
              </span>
              <span className="text-sky-300 shrink-0">[{entry.source}]</span>
              <span className={`break-all ${privacyBlur ? 'privacy-blur' : ''}`}>{entry.message}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};
