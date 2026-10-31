import type { ActionRecord, PreMigrationSnapshot, PreMigrationUnit, RunData, UsageData, ViabilityDetails } from './types';

export function $(id: string): HTMLElement {
  return document.getElementById(id) as HTMLElement;
}

export function txt(v: unknown, f = '-'): string {
  return v === undefined || v === null || v === '' ? f : String(v);
}

export function esc(v: unknown): string {
  return String(v).replace(/[&<>'"]/g, ch => (
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' } as Record<string, string>)[ch]
  ));
}

/** Why the documentation is not viable, and what to change to fix it. */
export function viabilityDetailsHtml(d?: ViabilityDetails): string {
  if (!d || (!d.summary && !d.reasons?.length)) return '';
  const list = (items?: string[]) => (items || []).map(i => `<li>${esc(i)}</li>`).join('');
  return `<div class="viability-details">`
    + (d.summary ? `<p><strong>${esc(d.summary)}</strong></p>` : '')
    + (d.reasons?.length ? `<p>Reasons:</p><ul>${list(d.reasons)}</ul>` : '')
    + (d.recommendations?.length ? `<p>How to fix it:</p><ul>${list(d.recommendations)}</ul>` : '')
    + (d.requires_human_review?.length ? `<p>Needs human review:</p><ul>${list(d.requires_human_review)}</ul>` : '')
    + `</div>`;
}

export function cleanStatus(s: unknown): string {
  return String(s || 'unknown').toLowerCase().replace(/[^a-z0-9_]+/g, '_') || 'unknown';
}

export function logLine(line: string): string {
  const e = esc(line);
  if (/error|failed|exception|traceback|not logged in|denied|lock/i.test(line)) return `<span class="error">${e}</span>`;
  if (/warning|warn|stopped|blocked/i.test(line)) return `<span class="warn">${e}</span>`;
  if (/passed|completed|exit=0|queued/i.test(line)) return `<span class="ok">${e}</span>`;
  return e;
}

export function currentStep(phase: unknown): number {
  const p = String(phase || '').toLowerCase();
  if (p.includes('codegraph')) return 0;
  if (p.includes('analyst')) return 1;
  if (p.includes('backend')) return 2;
  if (p.includes('frontend')) return 3;
  if (p.includes('validator')) return 4;
  if (p.includes('qa-fix')) return 5;
  return -1;
}

export function stepState(index: number, run: RunData, failedAt = -1): string {
  const status = String(run.status || '').toLowerCase();
  let cur = currentStep(run.phase);
  if (status === 'passed') return 'passed';
  // After a failure the engine phase becomes "failed"; the run summary tells which step stopped.
  if (cur < 0 && failedAt >= 0 && ['failed', 'stopped', 'stale'].includes(status)) cur = failedAt;
  if (cur < 0) return 'pending';
  if (index < cur) return 'passed';
  if (index === cur) return status === 'running' ? 'running' : (['failed', 'stopped', 'stale'].includes(status) ? status : 'running');
  return 'pending';
}

const STEP_ICON: Record<string, string> = { passed: '✓', running: '⟳', failed: '✕', stale: '✕', stopped: '■', pending: '○' };
const STEP_LABEL: Record<string, string> = { passed: 'Done', running: 'Running', failed: 'Failed', stale: 'Failed', stopped: 'Stopped', pending: 'Pending' };
export const stepBadge = (st: string): string =>
  `<span class="badge ${badgeVariant(st)}"><span aria-hidden="true">${STEP_ICON[st] || '○'}</span> ${STEP_LABEL[st] || st}</span>`;

// Tracks current animation state per task key; intentionally persists across renders to avoid bar flicker.
const taskProgress: Record<string, string> = {};

export function setProgressBarState(taskEl: Element, status: string, key: string): void {
  const bar = taskEl.querySelector('.progress-bar');
  if (!bar || !(bar instanceof HTMLElement)) return;
  const normalized = cleanStatus(status);
  const visualState = normalized === 'running' ? 'running'
    : (['failed', 'stale', 'blocked'].includes(normalized) ? 'fail'
      : (['stopped', 'stop'].includes(normalized) ? 'stop' : ''));
  bar.classList.remove('running', 'stop', 'fail', 'passed');
  bar.style.width = '';
  bar.style.transform = '';
  if (visualState === 'running') { bar.classList.add('running'); taskProgress[key] = 'balanced'; return; }
  if (visualState === 'stop' || visualState === 'fail') { bar.classList.add(visualState); taskProgress[key] = 'frozen'; return; }
  if (normalized === 'passed' || normalized === 'skipped') {
    bar.classList.add(normalized === 'passed' ? 'passed' : 'stop');
    taskProgress[key] = 'done';
    return;
  }
  taskProgress[key] = 'pending';
  bar.style.width = '0%';
}

export function renderTasks(run: RunData, failedAt = -1): void {
  const pm = run.pre_migration;
  if (pm && Array.isArray(pm.units)) {
    renderPreMigrationTasks(run, pm);
    return;
  }
  setStepsHeader('Agent steps', 'Current submodule');
  const items: [string, string][] = [
    ['CodeGraph sync', 'Index source before analysis'],
    ['Analyst', 'Prepare submodule task pack'],
    ['Backend', 'Generate target backend code'],
    ['Frontend', 'Generate target UI where applicable'],
    ['Validator', 'Run verification checks'],
    ['QA fix loop', 'Fix and revalidate until pass'],
  ];
  $('tasks').innerHTML = items.map(([name, detail], i) => {
    const st = stepState(i, run, failedAt);
    return `<li class="task ${st}" data-task-key="task-${i}" data-state="${st}"><span class="task-no" aria-hidden="true">${i + 1}</span><span class="taskname">${name}</span><span class="taskdetail">${esc(detail)}</span><div class="progress-track"><div class="progress-bar"></div></div>${stepBadge(st)}</li>`;
  }).join('');
  [...$('tasks').querySelectorAll<HTMLElement>('.task')].forEach(task => {
    setProgressBarState(task, task.dataset['state'] || 'pending', task.dataset['taskKey'] || '');
  });
}

function setStepsHeader(title: string, meta: string): void {
  const titleEl = document.getElementById('stepsTitle');
  const metaEl = document.getElementById('stepsMeta');
  if (titleEl) titleEl.textContent = title;
  if (metaEl) metaEl.textContent = meta;
}

// Unit states written by scripts/stack_pre_migration.py -> [row state, badge label].
const PRE_MIGRATION_UNIT: Record<string, [string, string]> = {
  pending: ['pending', 'Pending'],
  generating: ['running', 'Generating'],
  building: ['running', 'Building'],
  installing: ['running', 'Installing'],
  promoted: ['passed', 'In input/libs'],
  skipped: ['passed', 'Already in input/libs'],
  failed: ['failed', 'Failed'],
  stopped: ['stopped', 'Stopped'],
};

function preMigrationUnitDetail(u: PreMigrationUnit): string {
  return [
    u.schema ? `Schema ${u.schema}` : '',
    u.objects !== undefined ? `${u.objects} objects` : '',
    u.attempt ? `attempt ${u.attempt}/${u.max_attempts || u.attempt}` : '',
    u.detail || '',
  ].filter(Boolean).join(' · ');
}

/** Stack pre-migration submodule: one row per library instead of the agent steps. */
export function renderPreMigrationTasks(run: RunData, pm: PreMigrationSnapshot): void {
  setStepsHeader(pm.title || 'Stack pre-migration', 'Libraries of this submodule');
  const status = cleanStatus(run.status);
  const ended = ['failed', 'stopped', 'stale'].includes(status);
  $('tasks').innerHTML = pm.units.length ? pm.units.map((u, i) => {
    let [st, label] = PRE_MIGRATION_UNIT[u.state] || ['pending', u.state];
    // A run that already ended freezes the library that was in progress.
    if (st === 'running' && ended) [st, label] = status === 'stopped' ? ['stopped', 'Stopped'] : ['failed', 'Failed'];
    return `<li class="task ${st}" data-task-key="pre-${esc(u.unit)}" data-state="${st}"><span class="task-no" aria-hidden="true">${i + 1}</span><span class="taskname">${esc(u.unit)}</span><span class="taskdetail">${esc(preMigrationUnitDetail(u))}</span><div class="progress-track"><div class="progress-bar"></div></div><span class="badge ${badgeVariant(st)}"><span aria-hidden="true">${STEP_ICON[st] || '○'}</span> ${esc(label)}</span></li>`;
  }).join('') : '<li class="task passed" data-state="passed"><span class="taskname">No libraries to generate</span><span class="taskdetail">The current input has no schema to build.</span></li>';
  [...$('tasks').querySelectorAll<HTMLElement>('.task')].forEach(task => {
    setProgressBarState(task, task.dataset['state'] || 'pending', task.dataset['taskKey'] || '');
  });
}

const BADGE_VARIANT: Record<string, string> = {
  running: 'badge-info', passed: 'badge-ok', pending: 'badge-muted',
  failed: 'badge-danger', aborted: 'badge-danger', stopped: 'badge-warn', stale: 'badge-danger', blocked: 'badge-danger',
  stopping: 'badge-warn', starting: 'badge-warn', not_started: 'badge-warn',
};
export const badgeVariant = (st: string): string => BADGE_VARIANT[st] || 'badge-muted';

// ── Loader: DeLorean leaving fire trails while the road scrolls beneath it ──
/** Centered loading state. `inline` is the compact variant for tables and panels. */
export function loaderHtml(label = 'Loading…', size: 'page' | 'inline' = 'page'): string {
  const text = size === 'page' ? 'shift88 loading…' : label;
  return `<div class="sem-loader sem-loader--${size}" role="status" aria-live="polite" aria-label="${esc(label)}">`
    + `<div class="sem-loader-graphic" aria-hidden="true">`
    + `<svg class="sem-loader-scene" viewBox="0 0 200 80" focusable="false">`
    + `<g class="dl-road"><path d="M0 68H200" class="dl-ground"/><path d="M0 75H200" class="dl-dash"/></g>`
    + `<g class="dl-fire"><path d="M58 66H22" class="dl-flame dl-f1"/><path d="M58 66H6" class="dl-flame dl-f2"/><path d="M150 66H128" class="dl-flame dl-f1"/></g>`
    + `<g class="dl-car">`
    + `<path class="dl-body" d="M56 62L57 50L66 47L84 38L128 36L152 46L172 52L176 58L174 63H56Z"/>`
    + `<path class="dl-glass" d="M90 40L126 38L146 47L98 47Z"/>`
    + `<path class="dl-door" d="M98 47V57H140L146 52"/>`
    + `<path class="dl-louver" d="M60 51L74 45M60 55L78 47M60 59L82 49"/>`
    + `<path class="dl-flux" d="M58 56H172"/>`
    + `<path class="dl-light" d="M170 53L174 55V57L170 56Z"/>`
    + `<g class="dl-wheel dl-w1"><circle cx="80" cy="62" r="8"/><path d="M80 55V69M73 62H87"/></g>`
    + `<g class="dl-wheel dl-w2"><circle cx="150" cy="62" r="8"/><path d="M150 55V69M143 62H157"/></g>`
    + `</g></svg></div><span class="sem-loader-label">${esc(text)}</span></div>`;
}

export function setOptions(
  select: HTMLSelectElement,
  items: Array<{ value: string; label: string }>,
  value: string,
): void {
  const previous = select.value || value || '';
  select.innerHTML = items.map(item => `<option value="${esc(item.value)}">${esc(item.label)}</option>`).join('');
  if ([...select.options].some(o => o.value === previous)) select.value = previous;
}

let lastRenderedAction = '';

export function renderActions(actions: ActionRecord[], lastAction: string): string {
  const latest = (actions || []).slice(-1)[0];
  if (!latest) { $('lastAction').textContent = lastAction; return lastAction; }
  const identity = JSON.stringify(latest);
  if (identity === lastRenderedAction) {
    $('lastAction').textContent = lastAction;
    return lastAction;
  }
  lastRenderedAction = identity;
  const ok = latest.ok === false ? 'failed' : 'queued';
  const newLastAction = `${latest.action || 'action'} ${ok}`;
  $('lastAction').textContent = newLastAction;

  const eb = $('errorBanner');
  if (latest.ok === false && latest.error) {
    eb.textContent = '⚠ ' + (latest.action || 'Action') + ' failed: ' + latest.error;
    eb.style.display = '';
  } else {
    eb.style.display = 'none';
  }
  return newLastAction;
}

export function updateLogHealth(lines: string[]): void {
  const el = document.getElementById('logHealth');
  if (!el) return;
  const errors = lines.filter(x => /error|failed|exception|traceback|not logged in|denied|lock/i.test(x)).length;
  const warns = lines.filter(x => /warning|warn|stopped|blocked/i.test(x)).length;
  el.textContent = errors ? `${errors} errors` : warns ? `${warns} warnings` : 'Clean';
  el.className = errors ? 'error' : warns ? 'warn' : 'ok';
}

export function usageText(data: UsageData | undefined): string {
  const total = data?.total || {};
  const cache = (total.cache_creation_input_tokens || 0) + (total.cache_read_input_tokens || 0);
  return `Total ${(total.total_tokens || 0).toLocaleString()} tokens\nIn ${(total.input_tokens || 0).toLocaleString()} | Cache ${cache.toLocaleString()} | Out ${(total.output_tokens || 0).toLocaleString()}`;
}

export function costText(data: UsageData | undefined): string {
  const total = data?.total || {};
  const parts: string[] = [];
  if (total.reported_cost_usd) parts.push(`Reported $${Number(total.reported_cost_usd).toFixed(4)}`);
  if (total.estimated_cost_usd) parts.push(`Estimated $${Number(total.estimated_cost_usd).toFixed(4)}`);
  return parts.join('\n') || ((total.usage_events || 0) ? 'No cost reported' : 'No usage yet');
}

export function sonnetText(data: UsageData | undefined): string {
  const s = data?.sonnet || {};
  const cache = (s.cache_creation_input_tokens || 0) + (s.cache_read_input_tokens || 0);
  if (!(s.usage_events || 0)) return 'No Sonnet usage yet';
  const cost = s.reported_cost_usd || s.estimated_cost_usd;
  return `${(s.total_tokens || 0).toLocaleString()} tokens | ${cost ? '$' + Number(cost).toFixed(4) : 'n/a'}\nIn ${(s.input_tokens || 0).toLocaleString()} | Cache ${cache.toLocaleString()} | Out ${(s.output_tokens || 0).toLocaleString()}`;
}
