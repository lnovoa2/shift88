// Guided migration setup. The existing Setup and Agents dialogs are mounted once
// inline and shown per step, so form state survives Back/Continue.
import { fetchPreflightStatus, fetchPreflightOpStatus, fetchProjectSetup, fetchRunErrors } from './api';
import { esc, viabilityDetailsHtml } from './render';
import { markSetupStarted } from './lifecycle';
import { openPreflightModal, pfPersistSourceRepo, pfSaveProjectSetup, pfSaveContext, pfStopOpPoll } from './modals';
import { loadSummaryData, summaryGroups, summaryHtml } from './pages';
import type { AnalysisAvailability, ProjectSetup, ViabilityDetails } from './types';

export type StepId = 'source' | 'project' | 'agents' | 'review' | 'validate' | 'start';

interface Step { id: StepId; title: string }

export const STEPS: Step[] = [
  { id: 'source', title: 'Source' },
  { id: 'project', title: 'Project' },
  { id: 'agents', title: 'Agents' },
  { id: 'review', title: 'Review' },
  { id: 'validate', title: 'Validate documentation' },
  { id: 'start', title: 'Start' },
];

export interface WizardContext {
  postAction(path: string): Promise<boolean>;
  mountAgents(host: HTMLElement): Promise<void>;
  saveStack(value: string): Promise<boolean>;
  go(path: string): void;
}

export type Verdict = 'not-validated' | 'validating' | 'valid' | 'warnings' | 'invalid' | 'error';

const VERDICT: Record<Verdict, { label: string; icon: string; variant: string }> = {
  'not-validated': { label: 'Not validated', icon: '○', variant: 'badge-muted' },
  validating: { label: 'Validating', icon: '⟳', variant: 'badge-info' },
  valid: { label: 'Valid', icon: '✓', variant: 'badge-ok' },
  warnings: { label: 'Valid with warnings', icon: '⚠', variant: 'badge-warn' },
  invalid: { label: 'Invalid', icon: '✕', variant: 'badge-danger' },
  error: { label: 'Error', icon: '✕', variant: 'badge-danger' },
};

let ctx: WizardContext | null = null;
let host: HTMLElement | null = null;
let step: StepId = 'source';
let verdict: Verdict = 'not-validated';
let analysis: AnalysisAvailability | undefined;
let viabilityDetails: ViabilityDetails | undefined;
let setupCache: ProjectSetup | null = null;
let timer: ReturnType<typeof setInterval> | null = null;
let agentsMounted = false;

interface StartIssue { step: StepId; what: string; actions: string[]; detail: string }
let startIssue: StartIssue | null = null;

/** Turns a backend start failure into a functional explanation and the step that fixes it. */
function classifyStartError(raw: string): StartIssue {
  const detail = raw.trim();
  const t = detail.toLowerCase();
  if (/ai runtime|ai provider|runner|provider|model .* not configured|agent .* not configured|api[_ ]key|copilot|github token|no model selected|model list|not offered by/.test(t)) {
    return {
      step: 'agents',
      what: 'The migration could not start because an AI provider, runner or model is not ready.',
      actions: [
        'In Agents, connect GitHub Copilot (or paste a GitHub token) and press “Refresh models”.',
        'Select GitHub Copilot and a model returned by it for every agent.',
        'Return to Start and try again.',
      ],
      detail,
    };
  }
  if (/coherence|documentation/.test(t)) {
    return { step: 'validate', what: 'The documentation does not match the legacy code, so the migration was blocked.', actions: ['Review the issues reported for the documentation.', 'Fix the documentation or the source repository, then validate again.', 'Return to Start and try again.'], detail };
  }
  if (/workspace|input\/code|input\/db|clone|legacy/.test(t)) {
    return { step: 'source', what: 'The imported source is incomplete.', actions: ['Check that the repository contains code and db.', 'Clone and import the source again.', 'Return to Start and try again.'], detail };
  }
  if (/stack|target/.test(t)) {
    return { step: 'project', what: 'The target stack is not valid.', actions: ['Choose a stack in Project.', 'Return to Start and try again.'], detail };
  }
  return { step: 'start', what: 'The migration could not start.', actions: ['Review the technical detail below.', 'Fix the cause and try again.'], detail };
}

/** Start is queued; failures arrive asynchronously, so watch briefly for a new run-error. */
async function waitForStartFailure(since: number): Promise<StartIssue | null> {
  const deadline = Date.now() + 12000;
  while (Date.now() < deadline) {
    await new Promise(r => setTimeout(r, 1000));
    try {
      const errs = (await fetchRunErrors()).filter(e => Date.parse(e.timestamp || '') >= since - 2000);
      const last = errs[errs.length - 1];
      if (last?.error) return classifyStartError(last.error);
    } catch { /* keep polling */ }
  }
  return null;
}

function renderStartIssue(): void {
  const el = host?.querySelector<HTMLElement>('#wizIssue');
  if (!el) return;
  if (!startIssue) { el.hidden = true; el.replaceChildren(); return; }
  const i = startIssue;
  const label = STEPS[idx(i.step)]!.title;
  el.hidden = false;
  el.innerHTML = `<strong><span aria-hidden="true">✕</span> Could not start the migration</strong>
    <p>${esc(i.what)}</p>
    ${i.step !== step ? `<p>Fix it in <b>${esc(label)}</b>:</p>` : '<p>How to fix it:</p>'}
    <ol>${i.actions.map(a => `<li>${esc(a)}</li>`).join('')}</ol>
    <details><summary>Technical detail</summary><pre class="terminal">${esc(i.detail)}</pre></details>
    <div class="cta-row">${i.step !== step ? `<a class="btn btn-secondary btn-sm" href="#/setup/${i.step}">Go to ${esc(label)}</a>` : ''}
    ${step !== 'start' ? '<a class="btn btn-success btn-sm" href="#/setup/start">Back to Start</a>' : ''}
    <button class="btn btn-secondary btn-sm" id="wizIssueDismiss">Dismiss</button></div>`;
  el.querySelector('#wizIssueDismiss')?.addEventListener('click', () => { startIssue = null; renderStartIssue(); });
}

const idx = (id: StepId): number => STEPS.findIndex(s => s.id === id);

const providerLabel = (pid: string | undefined): string => pid === 'copilot' ? 'GitHub Copilot' : pid ? 'Existing provider' : '-';

export function isStep(value: string): value is StepId { return STEPS.some(s => s.id === value); }

export function canStart(): boolean {
  return !!setupCache?.start_allowed && (verdict === 'valid' || verdict === 'warnings');
}

function stepForMissing(text: string): StepId {
  // AI provider/model blockers are fixed in the Agents step.
  if ((setupCache?.ai_errors || []).includes(text)) return 'agents';
  const t = text.toLowerCase();
  if (/repository|name|slug|profile|app/.test(t)) return 'project';
  if (/source|git|clone/.test(t)) return 'source';
  if (/stack|target/.test(t)) return 'project';
  return 'validate';
}

async function computeVerdict(): Promise<void> {
  try {
    const [setup, ps, op] = await Promise.all([fetchProjectSetup(), fetchPreflightStatus(), fetchPreflightOpStatus().catch(() => null)]);
    setupCache = setup;
    analysis = ps.analysis;
    const level = String(op?.viability_level || ps.context?.viability_level || '').toUpperCase();
    viabilityDetails = ps.context?.viability_details;
    if (setup.preflight_running || op?.status === 'running') verdict = 'validating';
    else if (op?.status === 'error') verdict = 'error';
    else if (level === 'INSUFFICIENT' || level === 'BLOCKED') verdict = 'invalid';
    else if (level === 'VIABLE_WITH_WARNINGS' || level === 'REQUIRES_REVIEW') verdict = setup.docs_ready ? 'warnings' : 'invalid';
    else if (setup.docs_ready) verdict = 'valid';
    else verdict = 'not-validated';
  } catch (_e) { verdict = 'error'; }
}

/** No documentation: offer the code analysis when there is code, otherwise explain what is missing. */
function analysisCta(validated: boolean): string {
  const noDocs = !validated && !setupCache?.docs_ready && analysis && analysis.state !== 'docs';
  if (noDocs && analysis!.state === 'code') {
    return `<p>There is no documentation, but the source code is available. Analyse it to generate the documentation.</p><div class="cta-row"><a class="btn btn-primary" id="wizAnalysisBtn" href="#/analysis">Comenzar análisis</a></div>`;
  }
  if (noDocs) {
    return `<p class="issue">There is no documentation and no source code, so there is nothing to analyse. ${esc(analysis!.reason)}</p><div class="cta-row"><button class="btn btn-primary" id="wizValidateBtn" disabled>Validate documentation</button></div>`;
  }
  return `<div class="cta-row"><button class="btn ${validated ? 'btn-secondary' : 'btn-primary'}" id="wizValidateBtn" ${verdict === 'validating' ? 'disabled' : ''}>${verdict === 'validating' ? 'Validating…' : validated ? 'Validate again' : 'Validate documentation'}</button></div>`;
}

function issuesHtml(): string {
  const missing = setupCache?.missing || [];
  if (!missing.length) return '';
  return `<ul class="issue-list">${missing.map(m => {
    const target = stepForMissing(m);
    const fix = `<a href="#/setup/${target}">Go to ${esc(STEPS[idx(target)]!.title)}</a>`;
    return `<li><span class="badge badge-danger"><span aria-hidden="true">✕</span> Missing</span> <span>${esc(m)}</span> ${fix}</li>`;
  }).join('')}</ul>`;
}

function verdictBadge(): string {
  const v = VERDICT[verdict];
  return `<span class="badge ${v.variant}"><span aria-hidden="true">${v.icon}</span> ${v.label}</span>`;
}

async function renderNative(): Promise<void> {
  const pane = host?.querySelector<HTMLElement>('#wizNative');
  if (!pane) return;
  if (step === 'review') {
    const { setup, cfg } = await loadSummaryData();
    const groups = summaryGroups(setup, cfg).filter(g => g.step !== 'validate');
    groups.push({ title: 'Agents', step: 'agents', rows: (cfg?.agents || []).map(a => [a.label || a.name, `${a.runner || '-'} · ${providerLabel(a.provider)} · ${a.model || '-'}`] as [string, string]) });
    await computeVerdict();
    const pending = setupCache?.missing || [];
    const blocking = pending.filter(m => !/documentation/i.test(m));
    pane.innerHTML = `${summaryHtml(groups, true)}<div class="verdict" role="status"><strong>${blocking.length ? 'Not ready to validate' : 'Ready to validate'}</strong>${blocking.length ? `<ul class="issue-list">${blocking.map(m => `<li><span>${esc(m)}</span> <a href="#/setup/${stepForMissing(m)}">Fix</a></li>`).join('')}</ul>` : ''}</div>`;
  } else if (step === 'validate') {
    await computeVerdict();
    const next = verdict === 'valid' || verdict === 'warnings';
    const detail = verdict === 'validating' ? 'This can take a few minutes.' : verdict === 'warnings' ? 'Review the warnings before starting.' : verdict === 'invalid' ? 'Fix the issues and validate again.' : verdict === 'error' ? 'Check the details below and try again.' : '';
    pane.innerHTML = `<div class="verdict" role="status" aria-live="polite">${verdictBadge()}
      ${detail ? `<p>${detail}</p>` : ''}
      ${issuesHtml()}
      ${verdict === 'invalid' || verdict === 'warnings' ? viabilityDetailsHtml(viabilityDetails) : ''}
      ${analysisCta(next)}</div>`;
    pane.querySelector('#wizValidateBtn')?.addEventListener('click', () => (document.getElementById('pfRunIntakeBtn') as HTMLButtonElement | null)?.click());
  } else if (step === 'start') {
    await computeVerdict();
    const { setup, cfg } = await loadSummaryData();
    const ok = canStart();
    const docsOk = verdict === 'valid' || verdict === 'warnings';
    pane.innerHTML = `<div class="verdict" role="status">${verdictBadge()}<p>${ok ? 'Ready to start. Starting locks the configuration; agents can still be edited.' : docsOk ? 'The migration cannot start until the issues below are fixed.' : 'The migration cannot start until the documentation is valid.'}</p>${ok ? '' : issuesHtml()}</div>
      ${summaryHtml(summaryGroups(setup, cfg).filter(g => g.step !== 'validate'), false)}
      <div class="cta-row"><button class="btn btn-success btn-lg" id="wizStartBtn" ${ok ? '' : 'disabled'}>Start migration</button>${ok ? '' : '<a class="btn btn-secondary" href="#/setup/validate">Go to validation</a>'}</div>`;
    pane.querySelector('#wizStartBtn')?.addEventListener('click', async ev => {
      const btn = ev.currentTarget as HTMLButtonElement;
      btn.disabled = true; btn.textContent = 'Starting…';
      startIssue = null; renderStartIssue();
      const since = Date.now();
      await pfSaveContext(ctx!.postAction);
      await computeVerdict();
      if (document.getElementById('preflightModal')) { btn.disabled = !canStart(); btn.textContent = 'Start migration'; return; }
      const issue = await waitForStartFailure(since);
      if (issue) {
        startIssue = issue;
        btn.disabled = !canStart(); btn.textContent = 'Start migration';
        if (issue.step === step) renderStartIssue(); else ctx!.go(`/setup/${issue.step}`);
        return;
      }
      ctx!.go('/overview');
    });
  }
}

function renderChrome(): void {
  if (!host) return;
  const i = idx(step);
  const s = STEPS[i]!;
  const root = host.querySelector<HTMLElement>('.wizard')!;
  root.dataset['step'] = step;
  host.querySelector('#wizStepper')!.innerHTML = STEPS.map((x, n) => `<li class="${n === i ? 'current' : n < i ? 'done' : ''}"${n === i ? ' aria-current="step"' : ''}><a href="#/setup/${x.id}"><span class="step-no">${n < i ? '✓' : n + 1}</span><span class="step-name">${esc(x.title)}</span></a></li>`).join('');
  host.querySelector('#wizMeta')!.innerHTML = `<div class="wizard-count">Step ${i + 1} of ${STEPS.length}</div><h2>${esc(s.title)}</h2>`;
  renderStartIssue();
  const back = host.querySelector<HTMLAnchorElement>('#wizBack')!;
  back.hidden = i === 0;
  if (i > 0) back.href = `#/setup/${STEPS[i - 1]!.id}`;
  const next = host.querySelector<HTMLButtonElement>('#wizNext')!;
  next.hidden = step === 'start';
  next.textContent = step === 'review' ? 'Continue to validation' : 'Continue';
  next.disabled = step === 'validate' && !(verdict === 'valid' || verdict === 'warnings');
}

async function onNext(): Promise<void> {
  const i = idx(step);
  const next = host!.querySelector<HTMLButtonElement>('#wizNext')!;
  next.disabled = true;
  try {
    if (step === 'source') await pfPersistSourceRepo();
    else if (step === 'project') {
      if (!(await pfSaveProjectSetup())) return;
    } else if (step === 'review') {
      const pending = (setupCache?.missing || []).filter(m => !/documentation/i.test(m));
      if (pending.length) return;
    }
    ctx!.go(`/setup/${STEPS[Math.min(i + 1, STEPS.length - 1)]!.id}`);
  } finally { next.disabled = false; renderChrome(); }
}

function stopTimer(): void { if (timer) { clearInterval(timer); timer = null; } }

export function leaveWizard(): void {
  stopTimer();
  pfStopOpPoll();
  agentsMounted = false;
  host = null;
}

export async function showWizard(target: HTMLElement, requested: StepId, context: WizardContext, locked: boolean): Promise<void> {
  ctx = context;
  markSetupStarted();
  const fresh = !target.querySelector('.wizard') || host !== target;
  host = target;
  step = requested;
  if (fresh) {
    target.replaceChildren();
    target.innerHTML = `<div class="wizard" data-step="${step}">
      <ol class="stepper" id="wizStepper" aria-label="Setup steps"></ol>
      <div class="wizard-card">
        <div class="wizard-meta" id="wizMeta"></div>
        <div class="notice notice-error" id="wizIssue" role="alert" hidden></div>
        <div class="wiz-pane" id="wizNative" aria-live="polite"></div>
        <div class="wiz-pane" id="wizSetup"></div>
        <div class="wiz-pane" id="wizAgents"></div>
        <div class="wizard-footer"><a class="btn btn-secondary" id="wizBack" href="#/setup/source">Back</a><button class="btn btn-primary" id="wizNext">Continue</button></div>
      </div></div>`;
    openPreflightModal('', ctx.postAction, locked, undefined, target.querySelector<HTMLElement>('#wizSetup')!, ctx.saveStack);
    target.querySelector('#wizNext')!.addEventListener('click', () => void onNext());
    agentsMounted = false;
  }
  renderChrome();
  if (step === 'agents' && !agentsMounted) {
    agentsMounted = true;
    await ctx.mountAgents(target.querySelector<HTMLElement>('#wizAgents')!);
  }
  stopTimer();
  if (step === 'review' || step === 'validate' || step === 'start') {
    await renderNative();
    renderChrome();
    if (step === 'validate') {
      // Do not rebuild the panel while the user is interacting; refresh only on verdict change.
      let shown = verdict;
      timer = setInterval(async () => {
        await computeVerdict();
        if (verdict !== shown) { shown = verdict; await renderNative(); }
        renderChrome();
      }, 3000);
    }
  }
}
