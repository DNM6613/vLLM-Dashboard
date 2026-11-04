import { CheckCircle2, Loader2, Minus, XCircle } from 'lucide-react';
import type { DeployTask } from '../../api/deployment';
import { useI18n } from '../../i18n/context';

// Finished outcomes stay visible for a day, then clear out on their own.
const FRESH_MS = 24 * 3600 * 1000;

export function isFreshFinished(task: DeployTask): boolean {
  if (!task.finished_at) return true;
  const age = Date.now() - new Date(task.finished_at).getTime();
  return Number.isFinite(age) && age <= FRESH_MS;
}

export function taskActive(task: DeployTask | null | undefined): boolean {
  return Boolean(task && (task.status === 'queued' || task.status === 'running'));
}

// Newest "NN %" occurrence in the log tail — download / install progress
// lines (uv, pip, apt emit them). A determinate bar whenever one is found;
// the log panel stays the source of truth either way.
function latestPercent(lines: string[]): number | null {
  for (let i = lines.length - 1; i >= 0; i--) {
    const m = lines[i]?.match(/(\d{1,3})\s?%/);
    if (m) {
      const v = parseInt(m[1]!, 10);
      if (v >= 0 && v <= 100) return v;
    }
  }
  return null;
}

function stepIcon(status: string) {
  if (status === 'done') return <CheckCircle2 className="w-3.5 h-3.5 text-success shrink-0" />;
  if (status === 'running') return <Loader2 className="w-3.5 h-3.5 text-accent animate-spin shrink-0" />;
  if (status === 'failed') return <XCircle className="w-3.5 h-3.5 text-danger shrink-0" />;
  if (status === 'cancelled' || status === 'skipped') return <Minus className="w-3.5 h-3.5 text-text-muted shrink-0" />;
  return <span className="w-3.5 h-3.5 rounded-full border border-text-muted/40 shrink-0" />;
}

interface TaskPanelProps {
  task: DeployTask;
  // Localized panel heading; defaults to the backend task title.
  title?: string;
  // Optional localized one-liner shown when the task succeeds.
  successText?: string;
}

/**
 * In-place deployment task progress card: step list, live log tail,
 * error + suggestion on failure. Rendered ONCE by DeployEnvModal above
 * the tab bar (the replacement for the removed task center, audit
 * 2026-10-20 P3-8) — the tabs no longer render their own copies.
 */
export function TaskPanel({ task, title, successText }: TaskPanelProps) {
  const { t } = useI18n();
  const active = task.status === 'queued' || task.status === 'running';
  const pct = active && task.log_tail?.length ? latestPercent(task.log_tail) : null;
  const tone = task.status === 'failed'
    ? 'border-danger/40 bg-danger/10'
    : task.status === 'success'
      ? 'border-success/40 bg-success/10'
      : active
        ? 'border-accent/40 bg-accent/10'
        : 'border-border bg-bg-hover/30';
  const headIcon = task.status === 'failed' ? (
    <XCircle className="w-4 h-4 text-danger shrink-0" />
  ) : task.status === 'success' ? (
    <CheckCircle2 className="w-4 h-4 text-success shrink-0" />
  ) : active ? (
    <Loader2 className="w-4 h-4 text-accent animate-spin shrink-0" />
  ) : (
    <Minus className="w-4 h-4 text-text-muted shrink-0" />
  );
  const showSteps = active || task.status === 'failed';
  return (
    <div className={`border rounded-lg p-3 ${tone}`}>
      <div className="flex items-center gap-2">
        {headIcon}
        <span className="text-xs font-medium flex-1 min-w-0 truncate">{title ?? task.title}</span>
        <span className="text-[11px] text-text-muted shrink-0">{t(task.status)}</span>
      </div>
      {pct != null && (
        <div className="mt-2">
          <div className="h-1.5 bg-bg rounded-full overflow-hidden">
            <div className="h-full bg-accent rounded-full transition-all duration-500" style={{ width: `${pct}%` }} />
          </div>
          <div className="text-[11px] text-text-muted mt-0.5">{pct}%</div>
        </div>
      )}
      {showSteps && (
        <ul className="mt-2 space-y-1">
          {task.steps.map((s, i) => (
            <li key={i} className="flex items-center gap-2 text-xs">
              {stepIcon(s.status)}
              <span className={s.status === 'pending' ? 'text-text-muted' : ''}>{t(s.name)}</span>
            </li>
          ))}
        </ul>
      )}
      {task.status === 'failed' && (
        <div className="mt-2 space-y-1">
          {task.error && <div className="text-[11px] font-mono text-danger break-all">{task.error}</div>}
          {task.suggestion && (
            <div className="text-[11px] text-text-muted">{t('Suggestion')}: {task.suggestion}</div>
          )}
        </div>
      )}
      {task.status === 'success' && successText && (
        <div className="mt-2 text-xs text-text-muted">{successText}</div>
      )}
      {task.log_tail?.length ? (
        <pre className="mt-2 max-h-28 overflow-y-auto bg-bg rounded px-2 py-1.5 font-mono text-[11px] leading-relaxed text-text-muted whitespace-pre-wrap break-all">
          {task.log_tail.join('\n')}
        </pre>
      ) : null}
    </div>
  );
}
