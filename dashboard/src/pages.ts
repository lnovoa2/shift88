// Native (non-modal) pages: overview, read-only configuration and history.
import { fetchOverview, fetchConfig, fetchProjectSetup, postOutputConfig, fetchRunSummary, fetchSubmoduleLog, fetchTraceability, fetchTraceArchive } from './api';
import { esc, loaderHtml } from './render';
import { PHASES, formatTime, runStatusBadge, statusLabel, type Lifecycle, type Phase } from './lifecycle';
import { isCurrentRoute, lockNavigation, routeToken } from './router';
import type { ConfigResponse, OverviewResponse, ProjectSetup, RunSummaryResponse, SubmoduleState, TraceRun, TraceSnapshot, TraceSubmodule, TraceabilityResponse } from './types';

const ICON = { critical: '✕', warning: '⚠', info: 'ℹ', ok: '✓' } as const;

export interface Attention { level: 'critical' | 'warning' | 'info'; title: string; text: string; href?: string; cta?: string }

/** Run failures the user can fix by editing one Configuration card (kind -> card title, fields). */
const FIXABLE_FAILURES: Record<string, { attention: string; card: string; fields: Array<{ name: 'repository'; label: string; placeholder: string }> }> = {
  output_git: { attention: 'Output repository not reachable', card: 'Project', fields: [{ name: 'repository', label: 'Output repository', placeholder: 'git@gitlab.com:org/repo.git' }] },
};

const LEVEL_LABEL = { critical: 'Action required', warning: 'Can continue', info: 'No action required' };
const LEVEL_BADGE = { critical: 'badge-danger', warning: 'badge-warn', info: 'badge-info' };

let summaryCache: { runId: string; value: RunSummaryResponse | null } | null = null;

export async function loadSummary(runId: string | undefined): Promise<RunSummaryResponse | null> {
  const key = runId || '';
  if (summaryCache && summaryCache.runId === key && summaryCache.value) return summaryCache.value;
  try {
    const s = await fetchRunSummary(runId);
    const value = s && s.available ? s : null;
    summaryCache = { runId: key, value };
    return value;
  } catch (_e) { return null; }
}

export function attentionItems(lc: Lifecycle, data: OverviewResponse, summary: RunSummaryResponse | null): Attention[] {
  const items: Attention[] = [];
  if (data.workspace_ok === false) items.push({ level: 'critical', title: 'Workspace problem', text: data.error || 'The workspace is not available.' });
  if (lc.phase === 'failed') {
    const f = (summary?.failure || {}) as Record<string, unknown>;
    const cause = (f.cause || null) as Record<string, unknown> | null;
    const text = cause
      ? `${String(cause.title || 'Model or provider problem')}${cause.hint ? ' — ' + String(cause.hint) : ''}`
      : (f.message ? String(f.message).slice(0, 240) : 'The migration stopped because the process could not continue.');
    const fixTitle = FIXABLE_FAILURES[String(f.kind || '')]?.attention;
    const failedLibrary = (data.state?.data?.pre_migration?.units || []).find(u => u.state === 'failed');
    if (failedLibrary) {
      const reason = failedLibrary.detail ? ` Last rejection: ${failedLibrary.detail}.` : '';
      const report = failedLibrary.report ? ` Report: ${failedLibrary.report}.` : '';
      items.push({
        level: 'critical', title: `Library ${failedLibrary.unit} could not be generated`,
        text: `The stack pre-migration blocks the migration.${reason}${cause ? ` ${text}.` : ''}${report} Resume the migration to retry.`,
        href: '#/run', cta: 'Open technical log',
      });
    } else if (fixTitle) {
      items.push({
        level: 'critical', title: fixTitle,
        text: `${String(f.message || '')} Correct it in Configuration, then resume the migration.`.trim(),
        href: '#/configuration', cta: 'Fix in Configuration',
      });
    } else {
      items.push({ level: 'critical', title: 'Migration failed', text, href: '#/run', cta: 'Open technical log' });
    }
  }
  const last = (data.actions || []).slice(-1)[0];
  if (last && last.ok === false && last.error) {
    items.push({ level: 'critical', title: `${actionLabel(last.action)} failed`, text: last.error });
  }
  if (lc.phase === 'paused') {
    items.push({ level: 'info', title: 'Waiting for you', text: 'The submodule is complete. Resume the migration to continue with the next one.' });
  }
  if (lc.phase === 'stopped') items.push({ level: 'warning', title: 'Migration stopped', text: 'The run was stopped before finishing. Resume it when you are ready.' });
  // AI provider blockers (GitHub Copilot not connected, no model…) prevent resuming.
  const aiErrors = lc.setup?.ai_errors || [];
  if (lc.started && lc.phase !== 'running' && lc.phase !== 'completed' && aiErrors.length) {
    items.push({ level: 'critical', title: 'AI provider not ready', text: aiErrors.join(' '), href: '#/agents', cta: 'Open Agents' });
  }
  return items;
}

export function actionLabel(action: string | undefined): string {
  const a = String(action || 'action').replace(/^\/?api\//, '').replace(/[-_]/g, ' ');
  return a.charAt(0).toUpperCase() + a.slice(1);
}

export function attentionHtml(items: Attention[]): string {
  if (!items.length) return '';
  return `<div class="attention" role="status">${items.map(i => `
    <div class="issue issue-${i.level}">
      <span class="badge ${LEVEL_BADGE[i.level]}"><span aria-hidden="true">${ICON[i.level]}</span> ${LEVEL_LABEL[i.level]}</span>
      <div><div class="issue-title">${esc(i.title)}</div><div class="issue-text">${esc(i.text)}</div>${i.href ? `<a href="${i.href}">${esc(i.cta || 'Open')}</a>` : ''}</div>
    </div>`).join('')}</div>`;
}

const SETUP_NEXT: Record<string, string> = { none: '#/setup/source', setup: '#/setup/source', validating: '#/setup/validate', ready: '#/setup/start' };
const SETUP_CTA: Record<string, string> = { none: 'Start new migration', setup: 'Continue setup', validating: 'View validation', ready: 'Start migration' };

function fact(label: string, value: string): string {
  return `<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`;
}

/** Start page shown while no migration has started. Once started, Overview shows the progress panel. */
export async function renderOverview(host: HTMLElement, lc: Lifecycle, data: OverviewResponse): Promise<void> {
  const info = PHASES[lc.phase];
  const summary = lc.phase === 'none' ? await loadSummary(lc.run.run_id) : null;
  const hint = ['validating', 'paused', 'stopped'].includes(lc.phase) ? info.hint : '';
  const welcome = `<section class="panel welcome"><div class="hero-status"><h2 class="hero-title">${esc(info.headline)}</h2>${hint ? `<p class="hero-hint">${esc(hint)}</p>` : ''}</div>
    <a class="btn btn-primary" href="${SETUP_NEXT[lc.phase] || '#/setup/source'}" data-start-setup="1">${SETUP_CTA[lc.phase] || 'Start new migration'}</a></section>`;
  let last = '';
  if (summary) {
    const mins = summary.elapsed_seconds ? `${Math.round(summary.elapsed_seconds / 60)} min` : '-';
    last = `<section class="panel summary-group"><header class="panel-head"><h2 class="panel-title">Last migration</h2><a href="#/history">Open history</a></header><dl class="info-group">${fact('Result', statusLabel(String(summary.terminal_status || 'stopped')))}${fact('Scope', [summary.module, summary.submodule].filter(Boolean).join(' / ') || '-')}${fact('Duration', mins)}</dl></section>`;
  } else if (lc.phase === 'none') {
    const archives = await fetchTraceability().then(t => t.archives.length).catch(() => 0);
    if (archives) last = `<section class="panel summary-group"><header class="panel-head"><h2 class="panel-title">Previous migrations (${archives})</h2><a href="#/history">Open history</a></header></section>`;
  }
  host.innerHTML = `<div class="overview" data-phase="${lc.phase}">${welcome}${attentionHtml(attentionItems(lc, data, null))}${last}</div>`;
}

export function phaseFromRoute(p: Phase): boolean { return p !== 'none'; }

// ── Read-only configuration ───────────────────────────────────────────────────

interface Group { title: string; step: string; rows: Array<[string, string]>; editor?: string }

export function summaryGroups(setup: ProjectSetup, cfg: ConfigResponse | null): Group[] {
  const ts = cfg?.target_stack;
  const stackLabel = ts ? (ts.options?.find(o => o.id === ts.active)?.label || ts.active_label || ts.active) : '-';
  return [
    { title: 'Source', step: 'source', rows: [['Repository', setup.source_repository || '-'], ['Branch', setup.source_branch || '-']] },
    { title: 'Project', step: 'project', rows: [['Name', setup.name || '-'], ['Slug', setup.slug || '-'], ['Stack', stackLabel || '-'], ['Output repository', setup.repository || '-']] },
    { title: 'Documentation', step: 'validate', rows: [['Validated', setup.docs_ready ? 'Yes' : 'No']] },
  ];
}

export function summaryHtml(groups: Group[], editLinks: boolean): string {
  return `<div class="summary">${groups.map(g => `
    <section class="panel summary-group"><header class="panel-head"><h3 class="panel-title">${esc(g.title)}</h3>${editLinks ? `<a class="btn btn-secondary btn-sm" href="#/setup/${g.step}" aria-label="Edit ${esc(g.title)}">Edit</a>` : ''}</header>
    <dl>${g.rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>${g.editor || ''}</section>`).join('')}</div>`;
}

export async function loadSummaryData(): Promise<{ setup: ProjectSetup; cfg: ConfigResponse | null }> {
  const [setup, cfg] = await Promise.all([fetchProjectSetup(), fetchConfig().catch(() => null)]);
  return { setup, cfg: cfg && cfg.ok ? cfg : null };
}

function editorHtml(kind: string, message: string, setup: ProjectSetup): string {
  const fix = FIXABLE_FAILURES[kind];
  if (!fix) return '';
  const rows = fix.fields.map(f => `<div class="field"><label for="fix-${f.name}">${esc(f.label)}</label><input type="text" id="fix-${f.name}" name="${f.name}" value="${esc(String(setup[f.name] ?? ''))}" placeholder="${esc(f.placeholder)}" autocomplete="off" spellcheck="false"></div>`).join('');
  return `<details class="disclosure fix-card" open><summary>Fix this setting</summary>
    <p class="muted">${esc(message)}</p>
    <form class="fix-form" data-fix-kind="${esc(kind)}"><div class="options-grid">${rows}</div>
      <div class="pf-provider-actions"><button class="btn btn-primary" type="submit">Save</button></div>
      <div class="pf-provider-msg" role="status" aria-live="polite"></div></form></details>`;
}

export async function renderConfiguration(host: HTMLElement): Promise<void> {
  const { setup, cfg } = await loadSummaryData();
  const overview = await fetchOverview().catch(() => null);
  const summary = await loadSummary(overview?.state?.data?.run_id);
  const failure = summary?.terminal_status === 'failed' ? summary.failure : undefined;
  const kind = String(failure?.kind || '');
  const fix = FIXABLE_FAILURES[kind];
  const groups = summaryGroups(setup, cfg).map(g => (fix && g.title === fix.card ? { ...g, editor: editorHtml(kind, String(failure?.message || ''), setup) } : g));
  const notice = fix
    ? `<div class="notice notice-warn" role="note"><span aria-hidden="true">⚠</span> The last run failed on a setting that can be corrected. The card below is unlocked; everything else stays locked.</div>`
    : `<div class="notice notice-lock" role="note"><span aria-hidden="true">🔒</span> Configuration locked after migration start. To use a different configuration, run <code>mg clean --generated-only</code> in the CLI and start a new migration. Agents can still be changed from <a href="#/agents">Agents</a>.</div>`;
  host.innerHTML = `<div class="page-body">${notice}${summaryHtml(groups, false)}</div>`;
  host.querySelectorAll<HTMLFormElement>('form.fix-form').forEach(form => {
    form.addEventListener('submit', ev => {
      ev.preventDefault();
      const msg = form.querySelector<HTMLElement>('.pf-provider-msg');
      const button = form.querySelector<HTMLButtonElement>('button[type=submit]');
      const body: Record<string, string> = {};
      form.querySelectorAll<HTMLInputElement>('input[name]').forEach(i => { body[i.name] = i.value.trim(); });
      if (button) button.disabled = true;
      if (msg) { msg.className = 'pf-provider-msg'; msg.textContent = 'Saving…'; }
      void postOutputConfig(body).then(res => {
        if (!res.ok) throw new Error(res.error || 'The server rejected the value.');
        if (msg) { msg.className = 'pf-provider-msg done'; msg.textContent = 'Saved. Resume the migration to retry.'; }
      }).catch(err => {
        if (msg) { msg.className = 'pf-provider-msg error'; msg.textContent = (err as Error).message; }
      }).finally(() => { if (button) button.disabled = false; });
    });
  });
}

// ── History: per-submodule traceability, runs and archived migrations ─────────

const STATE_BADGE: Record<SubmoduleState, [string, string, string]> = {
  completed: ['badge-ok', '✓', 'Completed'], running: ['badge-info', '⟳', 'Running'], failed: ['badge-danger', '✕', 'Failed'],
  stopped: ['badge-warn', '■', 'Stopped'], in_progress: ['badge-warn', '◐', 'Partially completed'], pending: ['badge-muted', '○', 'Pending'],
  not_applicable: ['badge-muted', '–', 'Not applicable'],
  blocked: ['badge-warn', '⛔', 'Blocked'],
};
const STATE_ORDER: SubmoduleState[] = ['completed', 'running', 'blocked', 'in_progress', 'failed', 'stopped', 'pending', 'not_applicable'];
const STEP_NAME: Record<string, string> = { analyst: 'Analyst', backend: 'Backend', frontend: 'Frontend', validator: 'Validator', fix: 'Fix', 'qa-fix-loop': 'QA loop' };
const RUN_OK = new Set(['passed', 'completed', 'ok', 'success']);

function stateBadge(st: SubmoduleState): string {
  const [variant, icon, label] = STATE_BADGE[st] || STATE_BADGE.pending;
  return `<span class="badge ${variant}"><span aria-hidden="true">${icon}</span> ${label}</span>`;
}

function runBadge(status: string): string {
  return runStatusBadge(RUN_OK.has(status) ? 'passed' : status);
}

function durationText(seconds?: number): string {
  if (!seconds && seconds !== 0) return '-';
  const m = Math.floor(seconds / 60);
  return m ? `${m}m ${seconds % 60}s` : `${seconds}s`;
}

function stepsMeter(sub: TraceSubmodule, steps: string[]): string {
  const done = steps.filter(k => sub.steps[k]).length;
  const label = steps.map(k => `${STEP_NAME[k] || k}: ${sub.steps[k] ? 'done' : 'pending'}`).join(', ');
  return `<span class="steps-meter" role="img" aria-label="${esc(label)}" title="${esc(label)}">${steps.map(k => `<i class="${sub.steps[k] ? 'on' : ''}"></i>`).join('')}</span><span class="muted">${done}/${steps.length}</span>`;
}

function subDetail(mod: string, sub: TraceSubmodule, steps: string[], archiveId: string): string {
  const r = sub.last_run;
  const runFacts = r ? `<dl class="info-group">
      ${fact('Last run', formatTime(r.started_at))}${fact('Result', statusLabel(RUN_OK.has(r.status) ? 'passed' : r.status))}
      ${fact('Duration', durationText(r.elapsed_seconds))}${r.failure_message ? fact('Issue', `${STEP_NAME[r.failure_step] || r.failure_step}: ${r.failure_message}`) : ''}
      <dt>Run ID</dt><dd class="mono">${esc(r.run_id)}</dd></dl>` : '<p class="muted">No run has finished on this submodule yet.</p>';
  const chips = steps.map(k => `<li class="${sub.steps[k] ? 'done' : ''}"><span aria-hidden="true">${sub.steps[k] ? '✓' : '○'}</span> ${esc(STEP_NAME[k] || k)}</li>`).join('');
  return `<div class="trace-detail">
    <div><div class="field-label">Steps</div><ul class="step-chips">${chips}</ul>${sub.note ? `<p class="muted">${esc(sub.note)}</p>` : ''}</div>
    <div><div class="field-label">Runs (${sub.runs})</div>${runFacts}</div>
    ${sub.has_log ? `<div class="span-all"><button class="btn btn-secondary" data-log="${esc(mod)}" data-sub="${esc(sub.stem)}" data-archive="${esc(archiveId)}">Show submodule log</button><pre class="terminal trace-log" hidden></pre></div>` : ''}
  </div>`;
}

function traceRows(snap: TraceSnapshot, query: string, filter: string, archiveId: string): string {
  const q = query.trim().toLowerCase();
  const rows: string[] = [];
  snap.modules.forEach((m, mi) => {
    const subs = m.submodules.filter(sb => (!filter || sb.state === filter) && (!q || `${m.title} ${sb.title}`.toLowerCase().includes(q)));
    if (!subs.length) return;
    const done = m.submodules.filter(sb => sb.state === 'completed').length;
    rows.push(`<tr class="group-row"><th colspan="5" scope="colgroup">${esc(m.title)} <span class="muted">${done}/${m.submodules.length} completed</span></th></tr>`);
    subs.forEach(sb => {
      const id = `trace-${mi}-${m.submodules.indexOf(sb)}`;
      rows.push(`<tr class="trace-row" data-state="${sb.state}">
        <td><button class="link-btn" aria-expanded="false" aria-controls="${id}" data-toggle="${id}"><span class="chev" aria-hidden="true">▸</span> ${esc(sb.title)}</button></td>
        <td>${stateBadge(sb.state)}</td><td class="nowrap">${stepsMeter(sb, snap.steps)}</td>
        <td class="num">${sb.runs || '-'}</td><td class="nowrap col-last">${sb.last_run ? esc(formatTime(sb.last_run.started_at)) : '-'}</td></tr>
        <tr id="${id}" class="detail-row" hidden><td colspan="5">${subDetail(m.directory, sb, snap.steps, archiveId)}</td></tr>`);
    });
  });
  return rows.join('') || '<tr><td colspan="5" class="muted">No submodule matches the filter.</td></tr>';
}

function runsTable(runs: TraceRun[]): string {
  if (!runs.length) return '<p class="panel-empty muted">No finished runs.</p>';
  return `<div class="table-scroll"><table class="md-table"><thead><tr><th scope="col">Started</th><th scope="col">Result</th><th scope="col">Submodule</th><th scope="col">Duration</th><th scope="col">Issue</th></tr></thead><tbody>
    ${runs.map(r => `<tr><td class="nowrap">${esc(formatTime(r.started_at))}</td><td>${runBadge(r.status)}</td><td>${esc(r.submodule || '-')}</td><td class="nowrap">${durationText(r.elapsed_seconds)}</td>
      <td>${r.failure_message ? `<span class="muted">${esc(STEP_NAME[r.failure_step] || r.failure_step)}:</span> ${esc(r.failure_message.slice(0, 160))}` : '-'}</td></tr>`).join('')}
  </tbody></table></div>`;
}

function totalsHtml(snap: TraceSnapshot, filter: string): string {
  const total = snap.modules.reduce((n, m) => n + m.submodules.length, 0);
  const chips = STATE_ORDER.filter(st => snap.totals[st]).map(st =>
    `<button class="filter-chip${filter === st ? ' active' : ''}" data-filter="${st}" aria-pressed="${filter === st}">${STATE_BADGE[st][2]} <b>${snap.totals[st]}</b></button>`).join('');
  return `<button class="filter-chip${filter ? '' : ' active'}" data-filter="" aria-pressed="${!filter}">All <b>${total}</b></button>${chips}`;
}

export async function renderHistory(host: HTMLElement): Promise<void> {
  // The router already shows the loader; the token drops this render if the user leaves the page meanwhile.
  const token = routeToken();
  let data: TraceabilityResponse;
  try { data = await fetchTraceability(); } catch (e) {
    if (!isCurrentRoute(token)) return;
    host.innerHTML = `<div class="empty-state"><h2>History is not available</h2><p>${esc((e as Error).message)}</p></div>`;
    return;
  }
  if (!isCurrentRoute(token)) return;
  const { current, archives } = data;
  const hasCurrent = current.runs.length > 0 || current.modules.some(m => m.submodules.some(sb => sb.state !== 'pending'));
  if (!hasCurrent && !archives.length) {
    host.innerHTML = `<div class="empty-state"><h2>No migration history yet</h2><a class="btn btn-primary" href="#/overview">Back to overview</a></div>`;
    return;
  }
  const view = { snap: hasCurrent ? current : null as TraceSnapshot | null, archiveId: '', query: '', filter: '' };
  if (!view.snap) {
    view.archiveId = archives[0].archive_id;
    view.snap = await fetchTraceArchive(view.archiveId).catch(() => current);
    if (!isCurrentRoute(token)) return;
  }
  const sourceOptions = `${hasCurrent ? '<option value="">Current migration</option>' : ''}${archives.map(a =>
    `<option value="${esc(a.archive_id)}">Archived ${esc(formatTime(a.archived_at))} · ${a.totals.completed || 0} completed</option>`).join('')}`;

  host.innerHTML = `<div class="page-body">
    <section class="panel panel-flush" aria-labelledby="traceTitle">
      <header class="panel-head"><h2 class="panel-title" id="traceTitle">Submodules</h2>
        ${archives.length ? `<label class="inline-field"><span>Migration</span><select id="traceSource">${sourceOptions}</select></label>` : `<span class="panel-meta">Current migration</span>`}</header>
      <div class="toolbar"><div class="filter-chips" id="traceTotals"></div><input type="search" id="traceQuery" placeholder="Filter submodules" aria-label="Filter submodules"></div>
      <div class="table-scroll"><table class="md-table trace-table"><thead><tr><th scope="col">Submodule</th><th scope="col">Status</th><th scope="col">Steps</th><th scope="col" class="num">Runs</th><th scope="col" class="col-last">Last run</th></tr></thead><tbody id="traceBody"></tbody></table></div>
    </section>
    <section class="panel panel-flush" aria-labelledby="runsTitle">
      <header class="panel-head"><h2 class="panel-title" id="runsTitle">Runs</h2><span class="panel-meta" id="runsMeta"></span></header>
      <div id="runsBody"></div>
    </section></div>`;

  const paint = (): void => {
    const snap = view.snap as TraceSnapshot;
    (host.querySelector('#traceTotals') as HTMLElement).innerHTML = totalsHtml(snap, view.filter);
    (host.querySelector('#traceBody') as HTMLElement).innerHTML = traceRows(snap, view.query, view.filter, view.archiveId);
    (host.querySelector('#runsMeta') as HTMLElement).textContent = `${snap.runs.length} finished`;
    (host.querySelector('#runsBody') as HTMLElement).innerHTML = runsTable(snap.runs);
  };
  paint();

  host.querySelector<HTMLInputElement>('#traceQuery')?.addEventListener('input', e => { view.query = (e.target as HTMLInputElement).value; paint(); });
  let sourceRequest = 0;
  host.querySelector<HTMLSelectElement>('#traceSource')?.addEventListener('change', async e => {
    const request = ++sourceRequest;
    const select = e.target as HTMLSelectElement;
    view.archiveId = select.value;
    let release: (() => void) | null = null;
    if (view.archiveId) {
      // Archived snapshots are read from disk: show the compact loader in the tables meanwhile,
      // and block navigation and another selection until it is shown.
      (host.querySelector('#traceBody') as HTMLElement).innerHTML = `<tr><td colspan="5">${loaderHtml('Loading archived migration…', 'inline')}</td></tr>`;
      (host.querySelector('#runsBody') as HTMLElement).innerHTML = '';
      (host.querySelector('#runsMeta') as HTMLElement).textContent = '';
      release = lockNavigation();
      select.disabled = true;
    }
    const snap = view.archiveId ? await fetchTraceArchive(view.archiveId).catch(() => view.snap) : current;
    release?.();
    select.disabled = false;
    if (request !== sourceRequest) return;
    view.snap = snap;
    view.filter = '';
    paint();
  });
  host.addEventListener('click', async e => {
    const el = e.target as HTMLElement;
    const chip = el.closest<HTMLElement>('[data-filter]');
    if (chip) { view.filter = chip.dataset['filter'] || ''; paint(); return; }
    const toggle = el.closest<HTMLElement>('[data-toggle]');
    if (toggle) {
      const row = host.querySelector<HTMLElement>('#' + CSS.escape(toggle.dataset['toggle'] || ''));
      if (!row) return;
      row.hidden = !row.hidden;
      toggle.setAttribute('aria-expanded', String(!row.hidden));
      return;
    }
    const logBtn = el.closest<HTMLButtonElement>('[data-log]');
    if (logBtn) {
      const pre = logBtn.nextElementSibling as HTMLElement;
      if (!pre.hidden) { pre.hidden = true; logBtn.textContent = 'Show submodule log'; return; }
      logBtn.disabled = true;
      logBtn.textContent = 'Loading log…';
      try {
        const res = await fetchSubmoduleLog(logBtn.dataset['log'] || '', logBtn.dataset['sub'] || '', logBtn.dataset['archive'] || '');
        pre.textContent = res.lines.join('\n') || 'The log is empty.';
      } catch (err) { pre.textContent = 'Unable to load the log: ' + (err as Error).message; }
      pre.hidden = false; logBtn.disabled = false; logBtn.textContent = 'Hide submodule log';
    }
  });
}
