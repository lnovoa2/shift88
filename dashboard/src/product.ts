// Code analysis (Code2Doc) and Stack Builder pages. Same layout, components and
// endpoints style as the rest of the dashboard; each step is run by one agent.
import {
  fetchAnalysisStatus, startAnalysis, stopAnalysis, publishAnalysis, cleanAnalysis,
  runWithProjectReset, ApiError, fetchStackSchema, createStackDraft, fetchSkillCatalog, skillPrompt, generateSkill, validateSkill, fetchSkillProgress, deleteSkill,
} from './api';
import { esc, loaderHtml, stepBadge, setProgressBarState } from './render';
import { isCurrentRoute, routeToken } from './router';
import { setLogKind } from './sse';
import { confirmProjectReset } from './modals';
import type {
  AgentInfo, AnalysisStatus, AnalysisStep, StackBuildResult, StackIssue, StackMissing,
} from './types';

const POLL_MS = 3000;

const agentLine = (a: AgentInfo | undefined): string => !a ? '' :
  `<p class="muted">Agent <b>${esc(a.name || 'analyst')}</b> · ${esc(a.runner)} / ${esc(a.provider || '-')} / ${esc(a.model || '-')}. Change it in <a href="#/agents">Agents</a> or in the setup.</p>`;

/** Runs `tick` every few seconds while the page is the current route and still attached. */
function poll(host: HTMLElement, token: number, tick: () => Promise<void>): void {
  const timer = setInterval(() => {
    if (!host.isConnected || !isCurrentRoute(token)) { clearInterval(timer); return; }
    void tick().catch(() => undefined);
  }, POLL_MS);
}

// ── Code analysis ────────────────────────────────────────────────────────────

const STEP_STATE: Record<string, string> = { pending: 'pending', running: 'running', passed: 'passed', failed: 'failed', stopped: 'stopped' };

function stepRow(s: AnalysisStep, i: number): string {
  const st = STEP_STATE[s.status] || 'pending';
  const progress = s.total > 0 ? ` (${s.done}/${s.total})` : '';
  const detail = s.status === 'failed' && s.error ? s.error : s.status === 'running' && s.current ? s.current : s.goal;
  return `<li class="task ${st}" data-task-key="analysis-${esc(s.id)}" data-state="${st}"><span class="task-no" aria-hidden="true">${i + 1}</span><span class="taskname">${esc(s.title)}${progress}</span><span class="taskdetail">${esc(detail)}</span><div class="progress-track"><div class="progress-bar"></div></div>${stepBadge(st)}</li>`;
}

function percent(steps: AnalysisStep[]): number {
  if (!steps.length) return 0;
  const sum = steps.reduce((n, s) => n + (s.status === 'passed' ? 1 : s.total > 0 ? Math.min(s.done / s.total, 1) * 0.95 : 0), 0);
  return Math.round(sum / steps.length * 100);
}

function analysisHtml(st: AnalysisStatus): string {
  const { availability: av, state, running } = st;
  const finished = state.status === 'passed' || state.status === 'published';
  const blocked = !av.can_start;
  const pct = finished ? 100 : percent(state.steps);
  const doneCount = state.steps.filter(s => s.status === 'passed').length;
  const stateLine = blocked ? `<span class="badge badge-danger">Blocked</span> ${esc(av.reason || 'There is nothing to analyse.')}`
    : running ? '<span class="badge badge-info">Running</span>'
    : state.published ? '<span class="badge badge-success">Documentation published</span>'
    : finished ? '<span class="badge badge-info">Ready to publish</span>'
    : state.status === 'failed' ? '<span class="badge badge-danger">Failed</span>'
    : state.status === 'stopped' ? '<span class="badge badge-warn">Stopped</span>'
    : av.state === 'docs' ? '<span class="badge badge-muted">Idle</span> Documentation already exists; a new analysis replaces the generated one.'
    : '<span class="badge badge-muted">Idle</span>';
  const errors = state.errors?.length ? `<ul class="issue-list">${state.errors.map(e => `<li>${esc(e)}</li>`).join('')}</ul>` : '';
  return `<section class="panel run-panel" aria-label="Current analysis">
      <div class="run-summary">
        <div class="ring-col"><div class="ring" role="img" aria-label="Analysis progress">
          <svg viewBox="0 0 120 120" aria-hidden="true"><circle class="ring-track" cx="60" cy="60" r="52" pathLength="100"></circle><circle class="ring-fill" cx="60" cy="60" r="52" pathLength="100" stroke-dasharray="${pct} ${100 - pct}"></circle></svg>
          <div class="ring-label"><span>${pct}%</span><small>${doneCount} of ${state.steps.length} steps</small></div></div></div>
        <div class="progress-side"><div class="progress-top">
          <div class="progress-state" role="status" aria-live="polite">${stateLine}</div>
          <div class="btnrow page-actions">
            <button class="btn btn-primary" id="anStart" ${blocked || running ? 'disabled' : ''}>${running ? (state.resumed ? 'Resume analysis' : 'Running…') : st.can_resume ? 'Resume analysis' : 'Start analysis'}</button>
            <button class="btn btn-danger" id="anStop" ${running ? '' : 'disabled'}>Stop</button>
            <button class="btn btn-secondary" id="anClean" ${running ? 'disabled' : ''} title="Delete the generated analysis and the documentation it published to the input">Clean</button>
            <button class="btn btn-success" id="anPublish" ${finished && !state.published && !running ? '' : 'disabled'} title="Copy the generated documentation to the migration input">Publish documentation</button>
          </div></div>
          ${agentLine(st.agent)}${errors}</div>
      </div></section>
    <section class="panel panel-flush" aria-labelledby="anSteps"><header class="panel-head"><h2 class="panel-title" id="anSteps">Agent steps</h2><span class="panel-meta">Source code</span></header>
      <ol class="tasklist" id="anTasks">${state.steps.map(stepRow).join('')}</ol></section>
    <p class="muted">${state.published ? 'Documentation published. Next: <a href="#/setup/validate">validate it in New migration</a>. ' : 'When it finishes, publish the documentation to continue with the migration. '}The log is in <a href="#/run" id="anLogLink">Logs</a>.</p>`;
}

export async function renderAnalysis(host: HTMLElement): Promise<void> {
  const token = routeToken();
  let last = '';
  let lastStatus: AnalysisStatus | null = null;
  const paint = async (force = false): Promise<void> => {
    const st = await fetchAnalysisStatus();
    if (!host.isConnected || !isCurrentRoute(token)) return;
    lastStatus = st;
    const key = JSON.stringify([st.availability, st.state, st.running, st.can_resume]);
    if (force || key !== last) {
      last = key;
      host.innerHTML = `<div class="page-body">${analysisHtml(st)}</div>`;
      host.querySelectorAll<HTMLElement>('#anTasks .task').forEach(t => setProgressBarState(t, t.dataset['state'] || 'pending', t.dataset['taskKey'] || ''));
      bind();
    }
  };
  const run = (fn: () => Promise<{ ok: boolean; error?: string }>, fallback: string) => async (): Promise<void> => {
    const r = await fn().catch((e: Error) => ({ ok: false, error: e.message }));
    if (!r.ok) alert(r.error || fallback);
    await paint(true);
  };
  const bind = (): void => {
    host.querySelector('#anStart')?.addEventListener('click', run(async () => (await runWithProjectReset(() => startAnalysis(!!lastStatus?.can_resume), confirmProjectReset)) ?? { ok: true }, 'The analysis could not be started.'));
    host.querySelector('#anStop')?.addEventListener('click', run(async () => stopAnalysis(), ''));
    host.querySelector('#anClean')?.addEventListener('click', () => {
      if (confirm('Delete the generated analysis and the documentation it published to the input?')) void run(() => cleanAnalysis(), 'Clean failed.')();
    });
    host.querySelector('#anLogLink')?.addEventListener('click', () => {
      const sel = document.getElementById('logKind') as HTMLSelectElement | null;
      if (sel) { sel.value = 'analysis'; setLogKind('analysis'); }
    });
    host.querySelector('#anPublish')?.addEventListener('click', run(async () => {
      try { return await publishAnalysis(); } catch (err) {
        const body = err instanceof ApiError && err.status === 409 ? err.body : null;
        if (!body || body.code !== 'would_replace') throw err;
        const names = (body.replaced as string[]).join(', ');
        if (!confirm(`Publishing will REPLACE documentation that already exists in the migration input:\n\n${names}\n\nContinue?`)) return { ok: true };
        return publishAnalysis(true);
      }
    }, 'The documentation could not be published.'));
  };
  await paint(true);
  poll(host, token, () => paint());
}

// ── Stack Builder ────────────────────────────────────────────────────────────

const RESULT_BADGE: Record<string, [string, string]> = {
  running: ['badge-info', 'Building'], needs_input: ['badge-warn', 'More information needed'],
  invalid: ['badge-danger', 'Validation failed'], registered: ['badge-success', 'Registered'],
  failed: ['badge-danger', 'Failed'], stopped: ['badge-warn', 'Stopped'],
  validated: ['badge-info', 'Static contract valid'],
  ready: ['badge-info', 'Input checked'],
};

function issueList(items: StackIssue[], cls: string): string {
  return items.length ? `<ul class="issue-list ${cls}">${items.map(i => `<li><code>${esc(i.code)}</code> ${esc(i.message)}</li>`).join('')}</ul>` : '';
}

function missingList(items: StackMissing[]): string {
  return `<ul class="issue-list">${items.map(m => `<li><b>${esc(m.field)}</b>${m.why || m.message ? ': ' + esc(m.why || m.message || '') : ''}${m.question ? `<br><span class="muted">${esc(m.question)}</span>` : ''}</li>`).join('')}</ul>`;
}

export function stackResultHtml(r: StackBuildResult): string {
  if (!r.status || r.status === 'idle') return '<p class="muted">No stack has been built yet.</p>';
  const [cls, label] = RESULT_BADGE[r.status] || ['badge-muted', r.status];
  const parts = [`<div class="verdict" role="status" aria-live="polite"><span class="badge ${cls}">${esc(label)}</span>${r.stack_id ? ` <code>${esc(r.stack_id)}</code>` : ''}${r.phase && r.status === 'running' ? ` <span class="muted">${esc(r.phase)}</span>` : ''}</div>`];
  if (r.status === 'needs_input') parts.push('<p>Complete these fields. Nothing was published.</p>', missingList(r.missing || []));
  if (r.status === 'registered') parts.push('<p>Select it in <a href="#/setup/project">New migration</a>.</p>');
  if (r.validation) {
    parts.push(issueList(r.validation.errors, 'issue-error'), issueList(r.validation.warnings, 'issue-warning'));
    if (r.validation.valid) parts.push('<p>Static checks passed. Build, tests and runtime are not verified.</p>');
  }
  if (r.errors?.length) parts.push(`<ul class="issue-list">${r.errors.map(e => `<li>${esc(e)}</li>`).join('')}</ul>`);
  if (r.error) parts.push(`<p class="issue">${esc(r.error)}</p>`);
  if (r.message) parts.push(`<p>${esc(r.message)}</p>`);
  return parts.join('');
}

export async function renderStackBuilder(host: HTMLElement): Promise<void> {
  const token = routeToken();
  const schema = await fetchStackSchema();
  if (!isCurrentRoute(token)) return;
  let stacks = schema.stacks;
  let drafts = schema.draft_stacks || {};
  const stackOptions = (): string => `<option value="">Create a new stack</option>` +
    Object.keys(stacks).map(id => `<option value="${esc(id)}">${esc(id)}</option>`).join('') +
    Object.entries(drafts).map(([id, draft]) =>
      `<option value="${esc(id)}">${esc(draft.name)} (draft)</option>`).join('');
  host.innerHTML = `<div class="page-body">
    <section class="panel span-all" aria-labelledby="pageTitle" data-manual-loading>
      <div class="sb-feedback sb-feedback--warning" role="note">Skills affect migration behavior and quality. Review every instruction carefully before saving.</div>
      <div id="sbResult" class="sb-feedback" role="status" aria-live="polite" hidden></div>
      <div class="sb-form">
        <div class="sb-step">
          <h3>1. Choose or create a stack</h3>
          <div class="field"><label for="sbStack">Stack</label>
            <select id="sbStack">${stackOptions()}</select></div>
          <div id="sbNewStack" class="sb-form">
            <div class="field"><label for="sbName">Stack name</label><input id="sbName" maxlength="120" placeholder="e.g. Python + Vue"></div>
            <div class="field"><label for="sbDescription">Brief stack description</label>
              <textarea id="sbDescription" rows="2" maxlength="2048" placeholder="Purpose and target technology"></textarea></div>
            <button type="button" class="btn btn-primary" id="sbCreate" disabled>Create stack</button>
          </div>
        </div>
        <div id="sbSkillStage" class="sb-step sb-form" hidden>
          <h3>2. Add or edit a skill</h3>
          <p id="sbDraftNote" class="muted" hidden>This stack is a draft. Define its first skill and validate it to activate the stack.</p>
          <div id="sbExisting" class="field" hidden><div class="sb-label-row">
            <label for="sbSkill">Skill to edit or add</label>
            <button type="button" class="btn btn-danger" id="sbDelete" hidden>Delete selected skill</button></div>
            <select id="sbSkill"><option value="">Add new skill</option></select></div>
          <div id="sbCreation" class="sb-form sb-creation">
            <div class="field"><label for="sbRequest" id="sbRequestLabel">Describe the skill you want</label>
              <textarea id="sbRequest" rows="4" placeholder="Describe the technology-specific behavior, when it applies and how to verify it."></textarea>
              <div class="cta-row sb-request-actions"><button type="button" class="btn btn-secondary" id="sbPrompt">Prepare external prompt</button>
                <button type="button" class="btn btn-secondary" id="sbGenerate">Generate with tool</button></div></div>
            <div id="sbPromptPanel" hidden><div class="sb-label-row">
              <label for="sbPromptText">Prompt for an external AI</label>
              <button type="button" class="btn btn-secondary" id="sbCopy" aria-label="Copy prompt" title="Copy prompt">⧉</button></div>
              <textarea id="sbPromptText" rows="8" readonly></textarea>
              <button type="button" class="btn btn-secondary" id="sbDownloadPrompt">Download prompt (.md)</button></div></div>
          <p id="sbEditNote" class="muted" hidden>The stack definition cannot be deleted while the stack exists.</p>
          <div class="field"><label for="sbContent" id="sbContentLabel">Skill YAML (paste external result or edit generated skill)</label>
            <textarea id="sbContent" rows="16" spellcheck="false" placeholder="Paste the complete English YAML skill here."></textarea></div>
          <p class="muted">Validation checks the full skill against this stack and common skills with Skill Creator.</p>
          <div class="cta-row sb-form-actions" role="group" aria-label="Skill actions"><button type="button" class="btn btn-secondary" id="sbValidate">Validate</button>
            <button type="button" class="btn btn-primary" id="sbSave" disabled>Save validated skill</button></div>
        </div>
      </div></section>
    </div>`;

  const q = <T extends HTMLElement>(sel: string): T => host.querySelector<T>(sel)!;
  let resultTimer: ReturnType<typeof setTimeout> | undefined;
  const hideResult = (): void => {
    clearTimeout(resultTimer);
    resultTimer = undefined;
    q('#sbResult').hidden = true;
  };
  const show = (html: string, level: 'info' | 'warning' | 'success' | 'error' = 'info'): void => {
    clearTimeout(resultTimer);
    resultTimer = undefined;
    const result = q('#sbResult');
    result.className = `sb-feedback sb-feedback--${level}`;
    result.setAttribute('role', level === 'error' ? 'alert' : 'status');
    result.innerHTML = html;
    result.hidden = false;
    result.scrollIntoView({ block: 'start', behavior: 'smooth' });
    if (level !== 'info') resultTimer = setTimeout(hideResult, 10_000);
  };
  const fields = ['#sbStack', '#sbName', '#sbDescription', '#sbSkill', '#sbRequest', '#sbContent'];
  const draft = () => ({
    stack_id: q<HTMLSelectElement>('#sbStack').value, skill_id: q<HTMLSelectElement>('#sbSkill').value,
    name: q<HTMLSelectElement>('#sbStack').value ? '' : q<HTMLInputElement>('#sbName').value.trim(),
    description: q<HTMLSelectElement>('#sbStack').value ? '' : q<HTMLTextAreaElement>('#sbDescription').value.trim(),
    request: q<HTMLTextAreaElement>('#sbRequest').value.trim(), content: q<HTMLTextAreaElement>('#sbContent').value.trim(),
  });
  let busy = false;
  let validated = '';
  const invalidate = (): void => { validated = ''; q<HTMLButtonElement>('#sbSave').disabled = true; };
  const updateCreate = (): void => {
    q<HTMLButtonElement>('#sbCreate').disabled = !!q<HTMLSelectElement>('#sbStack').value
      || !q<HTMLInputElement>('#sbName').value.trim()
      || q<HTMLTextAreaElement>('#sbDescription').value.trim().length < 15;
  };
  const setMode = (): void => {
    const id = q<HTMLSelectElement>('#sbStack').value;
    const draftStack = !!drafts[id];
    const editing = !!id && !draftStack && !!q<HTMLSelectElement>('#sbSkill').value;
    const definition = editing && !!skills.find(s => s.id === q<HTMLSelectElement>('#sbSkill').value)?.is_definition;
    q('#sbNewStack').hidden = !!id;
    q('#sbSkillStage').hidden = !id;
    q('#sbDraftNote').hidden = !draftStack;
    q('#sbExisting').hidden = !id || draftStack;
    q('#sbDelete').hidden = !editing || definition;
    q('#sbRequestLabel').textContent = draftStack ? 'Describe the stack definition skill' : 'Describe the skill you want';
    q('#sbContentLabel').textContent = draftStack ? 'Stack definition YAML (paste or edit)' : 'Skill YAML (paste external result or edit generated skill)';
    q('#sbCreation').hidden = editing;
    q('#sbEditNote').hidden = !definition;
    q('#sbPromptPanel').hidden = true;
    q('#sbGenerate').hidden = false;
    if (editing) q<HTMLTextAreaElement>('#sbRequest').value = '';
    updateCreate();
  };
  const run = async (label: string, task: () => Promise<void>, progress = false): Promise<void> => {
    if (busy) return;
    busy = true;
    q<HTMLSelectElement>('#sbStack').disabled = true;
    q<HTMLSelectElement>('#sbSkill').disabled = true;
    host.querySelectorAll<HTMLButtonElement>('button').forEach(button => { button.disabled = true; });
    hideResult();
    const overlay = document.createElement('div');
    overlay.className = 'action-loading';
    overlay.setAttribute('role', 'status');
    overlay.innerHTML = loaderHtml(`${label}…`, 'inline');
    document.body.appendChild(overlay);
    const timer: ReturnType<typeof setInterval> | 0 = progress ? setInterval(() => {
      void fetchSkillProgress().then(state => {
        const text = overlay.querySelector('.sem-loader-label');
        if (text && state.step) text.textContent = `${label}… ${state.step} · ${state.elapsed}s`;
      }).catch(() => undefined);
    }, 2000) : 0;
    try { await task(); }
    catch (err) {
      const message = err instanceof ApiError && typeof err.body?.['error'] === 'string'
        ? err.body['error'] as string : (err as Error).message;
      show(`<p>${esc(message)}</p>`, 'error');
    }
    finally {
      if (timer) clearInterval(timer);
      overlay.remove();
      busy = false;
      q<HTMLSelectElement>('#sbStack').disabled = false;
      q<HTMLSelectElement>('#sbSkill').disabled = false;
      host.querySelectorAll<HTMLButtonElement>('button').forEach(button => { button.disabled = false; });
      q<HTMLButtonElement>('#sbSave').disabled = !validated;
      updateCreate();
    }
  };
  const refreshSkills = async (selectedSkill = ''): Promise<void> => {
    const id = q<HTMLSelectElement>('#sbStack').value;
    skills = [];
    q<HTMLSelectElement>('#sbSkill').innerHTML = '<option value="">Add new skill</option>';
    q<HTMLSelectElement>('#sbSkill').value = '';
    q<HTMLTextAreaElement>('#sbRequest').value = '';
    q<HTMLTextAreaElement>('#sbPromptText').value = '';
    q<HTMLTextAreaElement>('#sbContent').value = '';
    invalidate();
    setMode();
    if (!id || drafts[id]) return;
    const catalog = await fetchSkillCatalog(id);
    if (q<HTMLSelectElement>('#sbStack').value !== id) return;
    q<HTMLSelectElement>('#sbSkill').innerHTML += catalog.skills.map(skill =>
      `<option value="${esc(skill.id)}">${esc(skill.title)}</option>`).join('');
    skills = catalog.skills;
    const selected = skills.find(skill => skill.id === selectedSkill);
    if (selected) {
      q<HTMLSelectElement>('#sbSkill').value = selected.id;
      q<HTMLTextAreaElement>('#sbContent').value = selected.content;
    }
    setMode();
  };
  let skills: Array<{ id: string; title: string; content: string; is_definition?: boolean }> = [];
  setMode();
  q('#sbCreate').addEventListener('click', () => { void run('Creating stack', async () => {
    const created = await createStackDraft(q<HTMLInputElement>('#sbName').value.trim(),
      q<HTMLTextAreaElement>('#sbDescription').value.trim());
    const latest = await fetchStackSchema();
    stacks = latest.stacks;
    drafts = latest.draft_stacks || {};
    q<HTMLSelectElement>('#sbStack').innerHTML = stackOptions();
    q<HTMLSelectElement>('#sbStack').value = created.stack_id;
    await refreshSkills();
    show(`<p>Stack ${esc(created.name)} saved as a draft. Define and validate its first skill to activate it.</p>`, 'success');
  }); });
  q('#sbStack').addEventListener('change', () => { void run('Loading skills', async () => {
    await refreshSkills();
    show(q<HTMLSelectElement>('#sbStack').value
      ? '<p>Stack skills loaded. Select a skill to edit or add a new one.</p>'
      : '<p>Ready to create a new stack.</p>', 'success');
  }); });
  q('#sbSkill').addEventListener('change', () => {
    q<HTMLTextAreaElement>('#sbContent').value = skills.find(s => s.id === q<HTMLSelectElement>('#sbSkill').value)?.content || '';
    invalidate();
    hideResult();
    setMode();
  });
  q('#sbDelete').addEventListener('click', () => {
    const stackId = q<HTMLSelectElement>('#sbStack').value;
    const skillId = q<HTMLSelectElement>('#sbSkill').value;
    if (!stackId || !skillId || !confirm(`Delete skill "${skillId}" from stack "${stackId}"? This cannot be undone.`)) return;
    void run('Deleting skill', async () => {
      await deleteSkill(stackId, skillId);
      await refreshSkills();
      show(`<p>Deleted ${esc(skillId)} from ${esc(stackId)}.</p>`, 'success');
    });
  });
  fields.forEach(selector => q(selector).addEventListener('input', () => {
    invalidate();
    hideResult();
    if (selector === '#sbName' || selector === '#sbDescription') updateCreate();
    if (selector !== '#sbContent') q('#sbPromptPanel').hidden = true;
    if (selector === '#sbRequest') {
      q('#sbGenerate').hidden = false;
    }
  }));
  q('#sbPrompt').addEventListener('click', () => { void run('Preparing prompt', async () => {
    const response = await skillPrompt(draft());
    q<HTMLTextAreaElement>('#sbPromptText').value = response.prompt;
    q('#sbPromptPanel').hidden = false;
    q('#sbGenerate').hidden = true;
    show('<p>Prompt ready. Copy or download the .md, generate the YAML externally and paste it below.</p>', 'success');
  }); });
  q('#sbCopy').addEventListener('click', () => { void navigator.clipboard.writeText(q<HTMLTextAreaElement>('#sbPromptText').value)
    .then(() => show('<p>Prompt copied.</p>', 'success')).catch(() => show('<p>Select and copy the prompt manually.</p>', 'error')); });
  q('#sbDownloadPrompt').addEventListener('click', () => {
    const prompt = q<HTMLTextAreaElement>('#sbPromptText').value;
    if (!prompt || q('#sbPromptPanel').hidden) return;
    const name = (draft().stack_id || draft().name).toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '') || 'stack';
    const url = URL.createObjectURL(new Blob([prompt + '\n'], { type: 'text/markdown;charset=utf-8' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `${name}-skill-prompt.md`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    show('<p>Prompt downloaded as Markdown.</p>', 'success');
  });
  q('#sbGenerate').addEventListener('click', () => { void run('Generating skill', async () => {
    const response = await generateSkill(draft());
    q<HTMLTextAreaElement>('#sbContent').value = response.content;
    invalidate();
    show('<p>Skill generated and pre-validated. Review it, then validate before saving.</p>', 'warning');
  }, true); });
  const report = (result: Awaited<ReturnType<typeof validateSkill>>): void => {
    const errors = result.validation.errors;
    const warnings = result.validation.warnings;
    const list = (items: typeof errors) => `<ul class="issue-list">${items.map(i =>
      `<li>${esc(i.code)}: ${esc(i.message)}</li>`).join('')}</ul>`;
    show(`<p>${result.validation.valid ? 'Structure and Skill Creator content review passed; runtime behavior is not certified.' : 'Validation failed.'}</p>` +
      (result.validation.semantic_summary ? `<p>${esc(result.validation.semantic_summary)}</p>` : '') +
      (errors.length ? list(errors) : '') +
      (warnings.length ? `<div class="sb-warning-items"><strong>Warnings</strong>${list(warnings)}</div>` : ''),
    !result.validation.valid ? 'error' : warnings.length ? 'warning' : 'success');
  };
  q('#sbValidate').addEventListener('click', () => { void run('Validating skill', async () => {
    const input = draft();
    const result = await validateSkill(input);
    report(result);
    validated = result.validation.valid ? JSON.stringify(input) : '';
  }, true); });
  q('#sbSave').addEventListener('click', () => { void run('Saving skill', async () => {
    if (!validated || validated !== JSON.stringify(draft())) throw new Error('Validate the current skill before saving.');
    const result = await validateSkill(draft(), true);
    invalidate();
    report(result);
    if (result.status === 'registered') {
      show(`<p>Saved ${esc(result.skill_id)} in the persistent stack catalog. Migration behavior may change.</p>`, 'success');
      const latest = await fetchStackSchema();
      stacks = latest.stacks;
      drafts = latest.draft_stacks || {};
      q<HTMLSelectElement>('#sbStack').innerHTML = stackOptions();
      q<HTMLSelectElement>('#sbStack').value = result.stack_id;
      await refreshSkills(result.skill_id);
    }
  }, true); });
}
