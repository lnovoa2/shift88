// Migration lifecycle derived from the existing overview payload. No new backend state:
// every phase is computed from fields the API already returns.
import type { OverviewResponse, ProjectSetup, RunData } from './types';
import { badgeVariant, cleanStatus, esc } from './render';

export type Phase = 'none' | 'setup' | 'validating' | 'ready' | 'running' | 'paused' | 'stopped' | 'failed' | 'completed';

export interface PhaseInfo { label: string; icon: string; variant: string; headline: string; hint: string }

export const PHASES: Record<Phase, PhaseInfo> = {
  none: { label: 'No migration', icon: '○', variant: 'badge-muted', headline: 'No active migration', hint: 'Start a new migration to begin configuring your project.' },
  setup: { label: 'Setup', icon: '◔', variant: 'badge-warn', headline: 'Migration setup in progress', hint: 'Finish the setup steps, then validate the documentation.' },
  validating: { label: 'Validating', icon: '⟳', variant: 'badge-info', headline: 'Validating documentation', hint: 'The documentation is being checked. This can take a few minutes.' },
  ready: { label: 'Ready', icon: '✓', variant: 'badge-ok', headline: 'Ready to start', hint: 'Setup and documentation validation are complete.' },
  running: { label: 'Running', icon: '▶', variant: 'badge-info', headline: 'Migration running', hint: 'Agents are working on the current submodule.' },
  paused: { label: 'Paused', icon: '❚❚', variant: 'badge-warn', headline: 'Migration paused', hint: 'Waiting for you to continue with the next submodule.' },
  stopped: { label: 'Stopped', icon: '■', variant: 'badge-warn', headline: 'Migration stopped', hint: 'The migration was stopped. You can start it again.' },
  failed: { label: 'Failed', icon: '✕', variant: 'badge-danger', headline: 'Migration failed', hint: 'Action required: review the issue and start again.' },
  completed: { label: 'Completed', icon: '✓', variant: 'badge-ok', headline: 'Migration completed', hint: 'All submodules have been migrated.' },
};

// A pause right after a submodule passed is good news, not a warning: show it green, like any completed step.
const SUBMODULE_DONE: PhaseInfo = { label: 'Submodule done', icon: '✓', variant: 'badge-ok', headline: 'Submodule completed', hint: 'Ready for the next submodule. Resume the migration to continue.' };

/** What to show for a lifecycle (top pill, progress header). Use this instead of PHASES[lc.phase]. */
export function phaseView(lc: { phase: Phase; status: string }): PhaseInfo {
  return lc.phase === 'paused' && lc.status === 'passed' ? SUBMODULE_DONE : PHASES[lc.phase];
}

const ACTIVE = ['running', 'starting', 'stopping'];
const FAILED = ['failed', 'aborted', 'stale', 'blocked'];
const SETUP_STARTED_KEY = 'mg.setupStarted';

export interface Lifecycle {
  phase: Phase;
  status: string;
  stopping: boolean;
  locked: boolean;
  /** A migration exists: output was generated or a run is active. */
  started: boolean;
  run: RunData;
  setup: ProjectSetup | null;
  total: number;
  completed: number;
  pct: number;
}

export function markSetupStarted(): void { localStorage.setItem(SETUP_STARTED_KEY, '1'); }

export function derivePhase(data: OverviewResponse): Lifecycle {
  const run = data.state?.data || { status: 'unknown' };
  const status = cleanStatus(run.status || 'unknown');
  const setup = data.project_setup || null;
  const c = data.modules?.completion || {};
  const total = c.total ?? 0;
  const completed = c.completed ?? 0;
  const pending = c.pending ?? Math.max(total - completed, 0);
  const pct = total > 0 ? Math.round(completed / total * 100) : 0;
  const terminalEvidence = !!run.finished_at || (run.exit_code !== undefined && run.exit_code !== null);
  const active = ACTIVE.includes(status) && !terminalEvidence;
  // A run that already ended (stopped/failed) counts as started even when it left no output yet,
  // so the progress panel keeps Resume and New migration available.
  const locked = !!setup?.locked || (!active && (status === 'stopped' || FAILED.includes(status)));
  const base = { status, stopping: status === 'stopping', locked, run, setup, total, completed, pct };

  let phase: Phase;
  if (active) phase = 'running';
  else if (locked) {
    if (FAILED.includes(status)) phase = 'failed';
    else if (status === 'stopped') phase = 'stopped';
    else if (total > 0 && pending === 0 && status === 'passed') phase = 'completed';
    else phase = 'paused';
  } else if (setup?.preflight_running) phase = 'validating';
  else if (setup?.start_allowed) phase = 'ready';
  else phase = setup?.docs_ready || localStorage.getItem(SETUP_STARTED_KEY) ? 'setup' : 'none';
  return { ...base, phase, started: active || locked };
}

/** One vocabulary for run statuses shown to the user. */
export function statusLabel(status: string): string {
  const map: Record<string, string> = {
    running: 'Running', starting: 'Starting', stopping: 'Stopping', passed: 'Completed',
    failed: 'Failed', aborted: 'Failed', stale: 'Failed', blocked: 'Blocked', stopped: 'Stopped',
    not_started: 'Not started', pending: 'Pending', unknown: 'Not started', skipped: 'Skipped',
  };
  return map[status] || status;
}

const STATUS_ICON: Record<string, string> = {
  running: '▶', starting: '⟳', stopping: '■', passed: '✓', failed: '✕', aborted: '✕', stale: '✕',
  blocked: '⛔', stopped: '■', skipped: '–', pending: '○', not_started: '○', unknown: '○',
};

/** Badge for a run status: icon and colour follow the status itself (a passed run is always green ✓). */
export function runStatusBadge(status: string): string {
  const st = cleanStatus(status);
  return `<span class="badge ${badgeVariant(st)}"><span aria-hidden="true">${STATUS_ICON[st] || '○'}</span> ${esc(statusLabel(st))}</span>`;
}

export function formatDuration(from?: string, to?: string): string {
  if (!from) return '-';
  const a = Date.parse(from);
  const b = to ? Date.parse(to) : Date.now();
  if (Number.isNaN(a) || Number.isNaN(b)) return '-';
  const s = Math.max(0, Math.round((b - a) / 1000));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h}h ${m}m` : m ? `${m}m ${s % 60}s` : `${s}s`;
}

/** Human-readable local date/time for ISO timestamps from the API. */
export function formatTime(iso?: string): string {
  if (!iso) return '-';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay
    ? `Today ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`
    : d.toLocaleString([], { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' });
}
