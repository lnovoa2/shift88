import {
  api, fetchOverview, fetchModules, fetchConfig, fetchAgentModels, fetchAgentRunners,
  postConfigAgentModels, postConfigAgentRunners, postConfigAgentProviders, fetchProgressionStatus, fetchProgressionPendingPath,
  postProgressionDecide, fetchStartTarget, bootstrapServiceToken, runWithProjectReset, fetchProjectExisting, resetProject,
} from './api';
import {
  $, txt, esc, cleanStatus, logLine, renderTasks, setOptions, renderActions,
  usageText, costText, sonnetText, updateLogHealth, badgeVariant, currentStep,
} from './render';
import {
  connectLogStream, disconnectLogStream, getLastSseMessageAt, getSseLogLines,
  isConnected, replaceSseLogLines, setSeedLines, getLogKind, setLogKind,
} from './sse';
import type { LogKind } from './types';
import { setPostAuthCallback, initAuth } from './auth';
import { initThemePicker, journeyPhrase } from './era';
import { initRouter, pageMessage, setLifecycle, navigate } from './router';
import { openAgentsStackModal, fetchAndShowTerminalModal, confirmProjectReset } from './modals';
import { derivePhase, phaseView, runStatusBadge, formatDuration, formatTime } from './lifecycle';
import { renderOverview, renderConfiguration, renderHistory, attentionItems, attentionHtml, loadSummary } from './pages';
import { renderAnalysis, renderStackBuilder } from './product';
import { initActionLoading } from './actionLoading';
import { showWizard, leaveWizard, isStep, type StepId } from './wizard';
import type { OverviewResponse, ConfigResponse, ModuleItem, ProgressionStatus } from './types';

// ── Application state ─────────────────────────────────────────────────────────

const state = {
  busy: false,
  pollSeconds: 5,
  lastAction: '-',
  modules: [] as ModuleItem[],
  pollTimer: null as ReturnType<typeof setInterval> | null,
  lastKnownStatus: null as string | null,
  terminalModalShown: false,
  lastProgStatus: null as string | null,
  progressionModalShown: false,
  afterSubmodule: localStorage.getItem('mg.afterSubmodule') || 'ask',
  /** Agent step where the last run failed (from the run summary), -1 if unknown. */
  failedStep: -1,
  docsReady: false,
  startAllowed: false,
  startMissing: [] as string[],
  startAiErrors: [] as string[],
  isActive: false,
  setupLocked: false,
  actionBusy: false,
  workspaceEpoch: null as string | null,
  _cfg: null as ConfigResponse | null,
};

let _stopPollInterval: ReturnType<typeof setInterval> | null = null;
let targetRequest = 0;
let modulesRequest = 0;

// ── Workspace epoch (auto-reload after clean) ─────────────────────────────────

const EPOCH_RELOAD_KEY = 'mg.epochReloadAt';
const EPOCH_RELOAD_MIN_MS = 15000;

/**
 * Returns true (and triggers a full page reload, like F5) when the workspace
 * epoch changed, i.e. output/ was wiped by the CLI.
 * Rate-limited so a misbehaving backend can never cause a loop.
 */
function reloadIfWorkspaceCleaned(epoch: string | null | undefined): boolean {
  if (!epoch) return false;
  if (state.workspaceEpoch === null) {
    state.workspaceEpoch = epoch;
    return false;
  }
  if (epoch === state.workspaceEpoch) return false;
  state.workspaceEpoch = epoch;
  const last = Number(sessionStorage.getItem(EPOCH_RELOAD_KEY) || 0);
  if (Date.now() - last < EPOCH_RELOAD_MIN_MS) return false;
  sessionStorage.setItem(EPOCH_RELOAD_KEY, String(Date.now()));
  stopPoll();
  window.location.reload();
  return true;
}

// ── Render ────────────────────────────────────────────────────────────────────

function render(data: OverviewResponse): { status: string; runId: string | undefined } {
  const run = data.state?.data || { status: 'unknown' };
  const status = cleanStatus(run.status || 'unknown');

  if (data.workspace_ok === false) {
    $('target').textContent = '⚠ ' + (data.error || 'workspace error');
    $('target').className = 'warn';
    $('target').style.display = '';
  } else {
    $('target').style.display = 'none';
  }
  const lc = derivePhase(data);
  const phaseInfo = phaseView(lc);
  $('statusPill').className = `status ${phaseInfo.variant} ${status}`;
  $('statusPill').querySelector('span')!.textContent = `${phaseInfo.icon} ${lc.stopping ? 'Stopping' : phaseInfo.label}`;

  const _mod = txt(run.module || run.next_module);
  const _sub = txt(run.submodule_title || run.next_submodule || run.submodule);
  const _end = lc.phase === 'running' ? undefined : run.finished_at || run.updated_at;
  $('scopeStatus').innerHTML = [
    ['Module', _mod], ['Submodule', _sub],
    ['Elapsed', formatDuration(run.started_at, _end)], ['Last update', formatTime(run.updated_at || run.finished_at)],
  ].map(([k, v]) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join('');

  renderTasks(run, state.failedStep);

  $('runId').textContent = txt(run.run_id);
  $('phase').textContent = txt(run.phase);
  $('pid').textContent = txt(run.child_pid || run.pid);
  // The run badge follows the run status (passed → green ✓), not the lifecycle phase.
  $('activityStatus').innerHTML = runStatusBadge(status);
  $('startedAt').textContent = formatTime(run.started_at);
  $('updatedAt').textContent = formatTime(run.updated_at || run.finished_at);
  $('moduleCount').textContent = String(data.modules?.count ?? 0);
  state.docsReady = !!data.docs_ready;
  state.startAllowed = !!data.project_setup?.start_allowed;
  state.startMissing = data.project_setup?.missing || [];
  state.startAiErrors = data.project_setup?.ai_errors || [];
  state.setupLocked = !!data.project_setup?.locked;

  const _c = data.modules?.completion || {};
  const _total = _c.total ?? 0;
  const _completed = _c.completed ?? 0;
  const _pct = _total > 0 ? Math.round(_completed / _total * 100) : 0;
  const showProgress = _total > 0;
  $('ringFill').setAttribute('stroke-dasharray', `${_pct} ${100 - _pct}`);
  $('ringPct').textContent = _pct + '%';
  $('ringCaption').textContent = showProgress ? `${_completed} of ${_total} submodules` : 'No migration scope';
  const _slug = data.project_setup?.slug || '';
  const ringApp = $('ringApp');
  ringApp.textContent = _slug;
  ringApp.title = _slug ? `Application: ${_slug}` : '';
  ringApp.hidden = !_slug;

  const usage = data.usage?.data;
  $('tokenUsage').textContent = usageText(usage);
  $('tokenCost').textContent = costText(usage);
  $('sonnetUsage').textContent = sonnetText(usage);
  const hasSonnet = (usage?.sonnet?.total_tokens || 0) > 0;
  document.querySelectorAll<HTMLElement>('[data-sonnet]').forEach(el => { el.hidden = !hasSonnet; });

  // Seed SSE lines from overview on first load; skip DOM update if SSE is active
  if (getLogKind() === 'migration') {
  const lines = data.logs?.lines || [];
  setSeedLines(lines);
  const sseLines = getSseLogLines();
  const newestOverviewLine = lines[lines.length - 1] || '';
  const newestSseLine = sseLines[sseLines.length - 1] || '';
  const sseStale = isConnected() && sseLines.length > 0 && lines.length > 0
    && newestOverviewLine !== newestSseLine
    && Date.now() - getLastSseMessageAt() > Math.max(10000, state.pollSeconds * 2000);
  if (sseStale) replaceSseLogLines(lines);
  const displayLines = (sseStale || !isConnected() || getSseLogLines().length === 0) ? lines : getSseLogLines();
  const logs = $('logs');
  const atBottom = logs.scrollHeight - logs.scrollTop - logs.clientHeight < 80;
  logs.innerHTML = displayLines.length ? displayLines.map(logLine).join('\n') : '<span class="muted">No logs available</span>';
  if (atBottom) logs.scrollTop = logs.scrollHeight;
  updateLogHealth(displayLines);
  }

  $('remoteLatency').textContent = `${data.state?.remote?.elapsed_seconds ?? '-'}s`;
  $('lastRefresh').textContent = new Date().toLocaleTimeString();
  state.lastAction = renderActions(data.actions || [], state.lastAction);

  const hasTerminalEvidence = !!run.finished_at || (run.exit_code !== undefined && run.exit_code !== null);
  const isActive = ['running', 'starting', 'stopping'].includes(status) && !hasTerminalEvidence;
  state.isActive = isActive;
  { const j = $('journey'); j.textContent = journeyPhrase(_pct, isActive); j.hidden = !j.textContent; }
  applyStartGate();
  // One primary action at a time: Stop while a run is active, Start/Resume otherwise.
  ($('stopBtn') as HTMLButtonElement).disabled = state.actionBusy || !isActive;
  $('stopBtn').hidden = !isActive;
  ($('newMigrationBtn') as HTMLButtonElement).disabled = isActive || state.actionBusy;
  $('newMigrationBtn').hidden = isActive;
  $('startBtn').hidden = isActive || lc.phase === 'completed';
  $('startBtn').textContent = ['failed', 'stopped', 'paused'].includes(lc.phase) ? 'Resume migration' : 'Start migration';
  refreshStartTarget();

  $('progressState').innerHTML = `<span class="badge ${phaseInfo.variant}"><span aria-hidden="true">${phaseInfo.icon}</span> ${esc(lc.stopping ? 'Stopping' : phaseInfo.label)}</span> <span class="muted">${esc(lc.stopping ? 'Waiting for the current agent step to end.' : phaseInfo.hint)}</span>`;
  void loadSummary(run.run_id).then(sum => {
    $('progressAttention').innerHTML = attentionHtml(attentionItems(lc, data, sum));
    const failedStep = currentStep(sum?.failure?.phase || sum?.failure?.agent);
    if (failedStep !== state.failedStep) {
      state.failedStep = failedStep;
      renderTasks(run, failedStep);
    }
  });
  setLifecycle(lc, data);

  return { status, runId: run.run_id };
}

// ── Setup → Start gating ────────────────────────────────────────────────

/** Blockers that are not about AI providers (Setup, documentation, preflight...). */
function setupBlockers(): string[] {
  return state.startMissing.filter(item => !state.startAiErrors.includes(item));
}

function startBlockedMessage(): string {
  const setup = setupBlockers();
  if (!setup.length && state.startAiErrors.length) return 'Cannot start: ' + state.startAiErrors.join(' ');
  return 'Complete the setup and validate the documentation first: ' + (state.startMissing.join('; ') || 'pending');
}

function applyStartGate(): void {
  const start = $('startBtn') as HTMLButtonElement;
  // AI provider problems keep Start clickable so the click explains them
  // (e.g. "You are not logged in to GitHub Copilot"); Setup problems disable it.
  const onlyAi = !state.startAllowed && !setupBlockers().length && state.startAiErrors.length > 0;
  start.disabled = state.actionBusy || state.isActive || (!state.startAllowed && !onlyAi);
  start.title = state.startAllowed ? '' : startBlockedMessage();
}

// ── Refresh target preview ────────────────────────────────────────────────────

async function refreshStartTarget(): Promise<void> {
  const request = ++targetRequest;
  const el = $('startTarget');
  if (!el) return;
  const mod = ($('moduleSelect') as HTMLSelectElement).value;
  const sub = ($('submoduleSelect') as HTMLSelectElement).value;
  try {
    const t = await fetchStartTarget(mod, sub);
    if (request !== targetRequest) return;
    if (t.is_running) { el.textContent = 'Run in progress'; el.className = 'scopebox'; return; }
    if (!t.has_target) {
      const ready = state.docsReady && hasDetectedMigrationScope();
      el.textContent = ready ? '✓ Migration complete — nothing pending' : 'Validate the documentation to detect the migration scope.';
      el.className = ready ? 'scopebox ok' : 'scopebox warn';
      return;
    }
    const label = ({ resume: '↻ Resume from', next: '➜ Next to migrate', explicit: '▶ Will migrate' } as Record<string, string>)[t.mode || ''] || 'Start';
    el.textContent = `${label}: ${t.module_title} / ${t.submodule_title}`;
    el.className = 'scopebox' + (t.mode === 'resume' ? ' warn' : '');
  } catch (e) {
    if (request !== targetRequest) return;
    el.textContent = 'Unable to load migration target: ' + (e as Error).message;
    el.className = 'scopebox error';
  }
}

// ── Modules ───────────────────────────────────────────────────────────────────

async function loadModules(): Promise<void> {
  const request = ++modulesRequest;
  const payload = await fetchModules();
  if (request !== modulesRequest) return;
  const modules = payload.items || [];
  const select = $('moduleSelect') as HTMLSelectElement;
  if (JSON.stringify(modules) === JSON.stringify(state.modules) && select.options.length) return;
  const selectedModule = select.value;
  const selectedSubmodule = ($('submoduleSelect') as HTMLSelectElement).value;
  state.modules = modules;
  const opts = [{ value: '', label: '🔄 Auto (resume / next pending)' }]
    .concat(state.modules.map(m => ({ value: m.title || m.name, label: m.code ? `${m.title || m.name} (${m.code})` : (m.title || m.name) })));
  setOptions(select, opts, opts.some(option => option.value === selectedModule) ? selectedModule : '');
  renderSubmodules(select.value === selectedModule ? selectedSubmodule : '');
  refreshStartTarget();
}

function renderSubmodules(selected: string): void {
  const auto = !($('moduleSelect') as HTMLSelectElement).value;
  const module = state.modules.find(m => (m.title || m.name) === ($('moduleSelect') as HTMLSelectElement).value) || { submodules: [] };
  const subs = auto
    ? [{ value: '', label: 'Auto (detected by engine)' }]
    : (module.submodules || []).map(s => ({ value: s.title || s.name, label: s.code ? `${s.title || s.name} (${s.code})` : (s.title || s.name) }));
  setOptions($('submoduleSelect') as HTMLSelectElement, subs, selected);
  ($('submoduleSelect') as HTMLSelectElement).disabled = auto;
}

function hasDetectedMigrationScope(): boolean {
  return (state.modules || []).some(m => Array.isArray(m.submodules) && m.submodules.length > 0);
}

function showError(message: string): void {
  $('errorBanner').textContent = '⚠ ' + message;
  $('errorBanner').style.display = '';
}

// ── Polling ───────────────────────────────────────────────────────────────────

async function refresh(): Promise<void> {
  if (state.busy) return;
  state.busy = true;
  try {
    const data = await fetchOverview();
    if (reloadIfWorkspaceCleaned(data.workspace_epoch)) return;
    const { status, runId } = render(data);
    await loadModules();
    checkTerminalTransition(status, runId);
    void checkProgressionTransition(status);
  } catch (err) {
    state.startAllowed = false;
    applyStartGate();
    $('target').textContent = '⚠ ' + (err as Error).message;
    $('target').style.display = '';
  } finally {
    state.busy = false;
  }
}

function refreshAfterAction(): void {
  void refresh();
  setTimeout(() => void refresh(), 700);
  setTimeout(() => void refresh(), 2000);
}

async function postAction(path: string): Promise<boolean> {
  if (state.actionBusy) return false;
  state.actionBusy = true;
  for (const id of ['startBtn', 'stopBtn']) ($(`${id}`) as HTMLButtonElement).disabled = true;
  try {
    const _mod = ($('moduleSelect') as HTMLSelectElement).value;
    const body = path === '/api/start'
      ? JSON.stringify({ use_selection: !!_mod, module: _mod, submodule: (_mod ? ($('submoduleSelect') as HTMLSelectElement).value : '') })
      : undefined;
    const res = path === '/api/start'
      ? await runWithProjectReset(() => api<{ ok?: boolean; error?: string }>(path, { method: 'POST', body }), confirmProjectReset)
      : await api<{ ok?: boolean; error?: string }>(path, { method: 'POST', body });
    if (res === null) return false;
    if (res.ok === false) throw new Error(res.error || 'Operation was rejected.');
    $('errorBanner').style.display = 'none';
    const label = path.slice(5);
    state.lastAction = `${label} queued`;
    $('lastAction').textContent = state.lastAction;
    refreshAfterAction();
    return true;
  } catch (err) {
    $('errorBanner').textContent = '⚠ ' + (err as Error).message;
    $('errorBanner').style.display = '';
    return false;
  } finally {
    state.actionBusy = false;
    ($('stopBtn') as HTMLButtonElement).disabled = !state.isActive;
    applyStartGate();
  }
}

function schedulePoll(): void {
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = setInterval(() => void refresh(), Math.max(2000, state.pollSeconds * 1000));
}

function stopPoll(): void {
  if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
  if (_stopPollInterval) { clearInterval(_stopPollInterval); _stopPollInterval = null; }
}

function stopSse(): void {
  disconnectLogStream();
}

// ── Terminal transition ───────────────────────────────────────────────────────

function checkTerminalTransition(status: string, runId: string | undefined): void {
  const terminal = ['failed', 'aborted', 'stale', 'blocked', 'stopped'];
  const wasActive = state.lastKnownStatus && ['running', 'starting', 'stopping'].includes(state.lastKnownStatus);
  const isTerminal = terminal.includes(status);
  if (wasActive && isTerminal && !state.terminalModalShown) {
    state.terminalModalShown = true;
    void fetchAndShowTerminalModal(runId);
  }
  if (['running', 'starting', 'stopping'].includes(status)) state.terminalModalShown = false;
  state.lastKnownStatus = status;
}

// ── Progression controls ──────────────────────────────────────────────────────

async function progressionDecide(decision: string, module = '', submodule = ''): Promise<void> {
  try {
    const res = await postProgressionDecide(decision, module, submodule);
    const label = res.ok === false ? 'failed' : 'queued';
    state.lastAction = `progression ${decision} ${label}`;
    $('lastAction').textContent = state.lastAction;
    if (res.ok === false && res.error) {
      $('errorBanner').textContent = '⚠ progression ' + decision + ': ' + res.error;
      $('errorBanner').style.display = '';
    }
    refreshAfterAction();
  } catch (err) {
    $('errorBanner').textContent = '⚠ ' + (err as Error).message;
    $('errorBanner').style.display = '';
  }
}

async function showProgressionModal(pstatus: ProgressionStatus): Promise<boolean> {
  const id = 'progressionModal';
  const existing = document.getElementById(id);
  if (existing) existing.remove();

  let pending: string[] = [];
  try {
    const pp = await fetchProgressionPendingPath();
    pending = pp.if_auto_chosen || [];
  } catch (_) { /* fall back to next_pending only */ }
  if (!pending.length && pstatus.next_pending) pending = [pstatus.next_pending];
  if (!pending.length) return false;

  const done = pstatus.completed_submodule || pstatus.completed_module || 'submodule';

  const overlay = document.createElement('div');
  overlay.id = id;
  overlay.className = 'tm-overlay';
  overlay.innerHTML = `<div class="tm-dialog" role="dialog" aria-modal="true">
    <div class="tm-title">Submodule complete</div>
    <div class="tm-body">✓ Completed: <strong>${esc(done)}</strong> · ${pending.length} pending. Choose how to continue.</div>
    <div class="tm-actions">
      <button class="btn btn-primary" data-decision="next">➜ Next</button>
      <button class="btn btn-primary" data-decision="auto">⚡ Auto</button>
      <button class="btn btn-danger" data-decision="stop">⏹ Stop</button>
    </div>
    <div class="tm-details"><span class="muted">Run ID: ${esc(pstatus.current_run_id || '-')}</span></div>
  </div>`;
  document.body.appendChild(overlay);

  function close(): void { overlay.remove(); }
  overlay.querySelectorAll<HTMLButtonElement>('button[data-decision]').forEach(btn => {
    btn.addEventListener('click', () => {
      const d = btn.dataset['decision'] || '';
      if (d === 'auto' || d === 'stop') {
        state.afterSubmodule = d;
        localStorage.setItem('mg.afterSubmodule', d);
        setAfterSubmoduleRadio(d);
      }
      close();
      void progressionDecide(d);
    });
  });
  overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
  return true;
}

async function checkProgressionTransition(status: string): Promise<void> {
  const justPassed = status === 'passed';
  if (justPassed && !state.progressionModalShown) {
    state.progressionModalShown = true;
    try {
      const p = await fetchProgressionStatus();
      if (p.in_decision_point && !p.is_auto) {
        state.progressionModalShown = true;
        const mode = state.afterSubmodule || 'ask';
        if (mode === 'auto') {
          state.lastAction = 'after-submodule: auto → running all pending';
          $('lastAction').textContent = state.lastAction;
          void progressionDecide('auto');
        } else if (mode === 'stop') {
          state.lastAction = 'after-submodule: stop → holding';
          $('lastAction').textContent = state.lastAction;
        } else {
          void showProgressionModal(p);
        }
      } else {
        state.progressionModalShown = false;
      }
    } catch (e) {
      state.progressionModalShown = false;
      showError('Unable to load continuation options: ' + (e as Error).message);
    }
  }
  if (['running', 'starting', 'stopping'].includes(status)) state.progressionModalShown = false;
  state.lastProgStatus = status;
}

// ── Config loading ────────────────────────────────────────────────────────────

async function loadConfig(): Promise<boolean> {
  try {
    const cfg = await fetchConfig();
    if (!cfg.ok) throw new Error(cfg.error || 'Unable to load configuration.');
    state._cfg = cfg;
    try {
      const agentModelsRes = await fetchAgentModels();
      if (agentModelsRes.ok && agentModelsRes.models) {
        (state._cfg.agents || []).forEach(agent => {
          if (agentModelsRes.models[agent.name]) agent.model = agentModelsRes.models[agent.name];
        });
      }
    } catch (e) { throw new Error('Unable to load agent models: ' + (e as Error).message); }
    try {
      const agentRunnersRes = await fetchAgentRunners();
      if (agentRunnersRes.ok && agentRunnersRes.runners) {
        (state._cfg.agents || []).forEach(agent => {
          if (agentRunnersRes.runners[agent.name]) agent.runner = agentRunnersRes.runners[agent.name];
        });
      }
    } catch (e) { throw new Error('Unable to load agent runners: ' + (e as Error).message); }
    return true;
  } catch (e) {
    showError((e as Error).message);
    return false;
  }
}

async function saveAgentModel(agentName: string, model: string): Promise<void> {
  if (!state._cfg) throw new Error('Agent configuration is not loaded.');
  const agent = (state._cfg.agents || []).find(a => a.name === agentName);

  const models: Record<string, string> = {};
  (state._cfg.agents || []).forEach(a => {
    if (a.name && a.model) models[a.name] = a.model;
  });
  models[agentName] = model;

  try {
    const res = await postConfigAgentModels(models);
    if (res.ok) {
      if (agent) agent.model = model;
      state.lastAction = `Agent model: ${agentName} = ${model}`;
      $('lastAction').textContent = state.lastAction;
    } else {
      $('errorBanner').textContent = '⚠ Failed to save agent model: ' + (res.error || 'unknown error');
      $('errorBanner').style.display = '';
      throw new Error(res.error || 'Failed to save agent model.');
    }
  } catch (err) {
    $('errorBanner').textContent = '⚠ ' + (err as Error).message;
    $('errorBanner').style.display = '';
    throw err;
  }
}

async function saveAgentRunner(agentName: string, runner: string): Promise<void> {
  if (!state._cfg) throw new Error('Agent configuration is not loaded.');
  const agent = (state._cfg.agents || []).find(a => a.name === agentName);
  // The model belongs to the provider, not to the runner: changing the runner keeps it.
  const runners: Record<string, string> = {};
  (state._cfg.agents || []).forEach(a => {
    if (a.name && a.runner) runners[a.name] = a.name === agentName ? runner : a.runner;
  });

  try {
    const runnerRes = await postConfigAgentRunners(runners);
    if (runnerRes.ok) {
      if (agent) agent.runner = runner;
      state.lastAction = `Agent runner: ${agentName} = ${runner}`;
      $('lastAction').textContent = state.lastAction;
    } else {
      $('errorBanner').textContent = '⚠ Failed to save agent runner: ' + (runnerRes.error || 'unknown error');
      $('errorBanner').style.display = '';
      throw new Error(runnerRes.error || 'Failed to save runner.');
    }
  } catch (err) {
    $('errorBanner').textContent = '⚠ ' + (err as Error).message;
    $('errorBanner').style.display = '';
    await loadConfig();
    throw err;
  }
}

/** Persist the AI provider of one agent and the model chosen from that provider. */
async function saveAgentProvider(agentName: string, provider: string, model: string): Promise<void> {
  if (!state._cfg) throw new Error('Agent configuration is not loaded.');
  const agent = (state._cfg.agents || []).find(a => a.name === agentName);
  const providers: Record<string, string> = {};
  const models: Record<string, string> = {};
  (state._cfg.agents || []).forEach(a => {
    if (a.name && a.provider) providers[a.name] = a.name === agentName ? provider : a.provider;
    if (a.name && a.model) models[a.name] = a.model;
  });
  providers[agentName] = provider;
  if (model) models[agentName] = model;
  try {
    const [providerRes, modelRes] = await Promise.all([postConfigAgentProviders(providers), postConfigAgentModels(models)]);
    if (!providerRes.ok || !modelRes.ok) throw new Error(providerRes.error || modelRes.error || 'Failed to save provider/model.');
    if (agent) { agent.provider = provider; agent.model = model; }
    state.lastAction = `Agent provider: ${agentName} = ${provider}${model ? ` / ${model}` : ''}`;
    $('lastAction').textContent = state.lastAction;
  } catch (err) {
    $('errorBanner').textContent = '⚠ ' + (err as Error).message;
    $('errorBanner').style.display = '';
    throw err;
  }
}

async function saveConfigField(field: string, value: string): Promise<boolean> {
  try {
    const res = await api<{ ok?: boolean; error?: string }>(`/api/config/${field}`, {
      method: 'POST', body: JSON.stringify({ value }),
    });
    if (res.ok) {
      if (state._cfg) {
        if (field === 'target-stack') {
          if (!state._cfg.target_stack) state._cfg.target_stack = { active: '', available: [] };
          state._cfg.target_stack.active = value;
        } else if (field === 'frontend-style') {
          if (!state._cfg.frontend_style) state._cfg.frontend_style = {};
          state._cfg.frontend_style.selected = value;
          state._cfg.frontend_style.enabled = !!value;
        }
      }
      state.lastAction = `config ${field}: ${value}`;
      $('lastAction').textContent = state.lastAction;
      return true;
    } else {
      $('errorBanner').textContent = '⚠ ' + field + ' failed: ' + (res.error || 'unknown error');
      $('errorBanner').style.display = '';
      return false;
    }
  } catch (e) {
    $('errorBanner').textContent = '⚠ ' + (e as Error).message;
    $('errorBanner').style.display = '';
    return false;
  }
}

// ── Init ──────────────────────────────────────────────────────────────────────

let routerStarted = false;

function initApp(): void {
  if (!routerStarted) {
    routerStarted = true;
    initActionLoading();
    initRouter({
      overview: (host, lc, data) => renderOverview(host, lc, data),
      wizard: (host, step, locked) => showWizard(host, (isStep(step) ? step : 'source') as StepId, {
        postAction,
        go: navigate,
        saveStack: value => saveConfigField('target-stack', value),
        mountAgents: async h => {
          const loaded = await loadConfig();
          if (!loaded || !state._cfg) { pageMessage(h, 'Agents', 'Configuration is not available.'); return; }
          await openAgentsStackModal(state._cfg, saveAgentModel, saveAgentRunner, saveAgentProvider, h);
        },
      }, locked),
      wizardLeave: () => leaveWizard(),
      agents: async host => {
        const loaded = await loadConfig();
        if (!loaded || !state._cfg) { pageMessage(host, 'Agents', 'Configuration is not available.'); return; }
        await openAgentsStackModal(state._cfg, saveAgentModel, saveAgentRunner, saveAgentProvider, host);
      },
      configuration: host => renderConfiguration(host),
      history: host => renderHistory(host),
      analysis: host => renderAnalysis(host),
      stackBuilder: host => renderStackBuilder(host),
    });
  }
  void refresh();
  schedulePoll();
  void connectLogStream();
  void loadConfig();
  $('logKind').addEventListener('change', e => setLogKind((e.target as HTMLSelectElement).value as LogKind));
}

// Set the callback that auth.ts calls after successful login
setPostAuthCallback(initApp);

// Initialise auth overlay + event listeners (no-op if AUTH_ENABLED=0)
{ const tp = document.getElementById('timeCircuits'); if (tp) initThemePicker(tp); }
initAuth(
  stopPoll,
  stopSse,
);

if (window.__MG_CONFIG__.authEnabled) {
  // Login enabled: start only when a valid token is already present; otherwise
  // initAuth() has shown the overlay and initApp() runs after successful login.
  if (localStorage.getItem('mg.jwt')) initApp();
} else {
  // Login inactive: mint a JWT from the API key, then start.
  void (async () => {
    if (!localStorage.getItem('mg.jwt')) await bootstrapServiceToken();
    initApp();
  })();
}

// ── Event listeners ───────────────────────────────────────────────────────────

$('startBtn').addEventListener('click', async () => {
  if (!state.startAllowed) { showError(startBlockedMessage()); return; }
  try {
    await loadModules();
  } catch (e) { showError('Unable to load migration scope: ' + (e as Error).message); return; }
  if (!hasDetectedMigrationScope()) { showError('No migration scope yet: add functional documents, then validate the documentation and wait for module ordering to complete.'); return; }
  void postAction('/api/start');
});

window.addEventListener('mg:project-setup-changed', () => void refresh());
window.addEventListener('mg:modules-changed', () => { void loadModules().catch(e => showError('Unable to refresh migration scope: ' + (e as Error).message)); });

$('newMigrationBtn').addEventListener('click', async () => {
  try {
    const existing = await fetchProjectExisting();
    if (!(await confirmProjectReset(existing))) return;
    const r = await resetProject({ confirm: true, slug: existing.slug, keep_config: false });
    if (!r.ok) { showError(r.error || 'The previous migration could not be deleted.'); return; }
    window.dispatchEvent(new Event('mg:project-setup-changed'));
    location.reload();
  } catch (e) { showError('New migration failed: ' + (e as Error).message); }
});

$('stopBtn').addEventListener('click', () => {
  if (!confirm('Stop the migration? The current agent step will be terminated.')) return;
  $('statusPill').className = `status ${badgeVariant('stopping')} stopping`;
  $('statusPill').querySelector('span')!.textContent = '⟳ Stopping';
  postAction('/api/stop').then(ok => {
    if (!ok) { void refresh(); return; }
    if (_stopPollInterval) { clearInterval(_stopPollInterval); _stopPollInterval = null; }
    let polls = 0;
    _stopPollInterval = setInterval(async () => {
      polls++;
      if (polls > 20) {
        clearInterval(_stopPollInterval!); _stopPollInterval = null;
        showError('Stop requested, but termination is not yet confirmed. Check the run status and logs.');
        return;
      }
      try {
        const data = await fetchOverview();
        const s = cleanStatus(data?.state?.data?.status || '');
        if (!['running', 'starting', 'stopping'].includes(s)) {
          clearInterval(_stopPollInterval!); _stopPollInterval = null;
          render(data);
        }
      } catch (e) { showError('Unable to confirm stop: ' + (e as Error).message); }
    }, 500);
  }).catch(() => { /* ignore */ });
});

$('moduleSelect').addEventListener('change', () => { renderSubmodules(''); void refreshStartTarget(); });
$('submoduleSelect').addEventListener('change', () => void refreshStartTarget());

$('refreshEvery').addEventListener('change', () => {
  state.pollSeconds = Number(($('refreshEvery') as HTMLSelectElement).value) || 5;
  schedulePoll();
  void refresh();
});

function setAfterSubmoduleRadio(value: string): void {
  document.querySelectorAll<HTMLInputElement>('input[name="afterSubmodule"]').forEach(r => { r.checked = r.value === value; });
}
setAfterSubmoduleRadio(state.afterSubmodule);
$('afterSubmodule').addEventListener('change', () => {
  state.afterSubmodule = document.querySelector<HTMLInputElement>('input[name="afterSubmodule"]:checked')?.value || 'ask';
  localStorage.setItem('mg.afterSubmodule', state.afterSubmodule);
  state.lastAction = 'after-submodule mode: ' + state.afterSubmodule;
  $('lastAction').textContent = state.lastAction;
});
