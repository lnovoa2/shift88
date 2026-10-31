import {
  fetchPreflightStatus, fetchPreflightOpStatus, postPreflightCloneGit,
  postPreflightRunIntake, postPreflightSaveContext, fetchPreflightBranches,
  fetchRunSummary, fetchAgentModels, fetchAgentRunners, fetchProjectSetup, postProjectSetup, postSourceRepo, fetchConfig,
  fetchLlmProviders, fetchProviderModels, startCopilotLogin, pollCopilotLogin,
  postCopilotToken, logoutCopilot,
} from './api';
import { esc, viabilityDetailsHtml } from './render';
import type {
  ConfigResponse, RunSummaryResponse, PreflightOpStatus, AgentConfig, ProjectSetup,
  LlmProviderStatus, LlmModelsResponse, ProjectExisting,
} from './types';

// ── Preflight wizard state ────────────────────────────────────────────────────

const pf = { opTimer: null as ReturnType<typeof setTimeout> | null, locked: false, projectLocked: false, busy: false, listing: false, pollSeq: 0 };
let pfStackSave: Promise<boolean> | null = null;

// Page mode: when `host` is given the dialog is rendered inline in that element
// (route page) instead of as a body-level overlay.
function mountOverlay(overlay: HTMLElement, host?: HTMLElement): void {
  if (host) {
    overlay.classList.add('tm-inline');
    host.replaceChildren(overlay);
  } else {
    document.body.appendChild(overlay);
  }
}

export function pfStopOpPoll(): void {
  pf.pollSeq++;
  if (pf.opTimer) { clearTimeout(pf.opTimer); pf.opTimer = null; }
}

function pfSetBusy(busy: boolean): void {
  pf.busy = busy;
  for (const id of ['pfListBranchesBtn', 'pfCloneBtn', 'pfRunIntakeBtn', 'pfProjSaveBtn', 'pfSaveCtxBtn']) {
    const button = document.getElementById(id) as HTMLButtonElement | null;
    if (!button) continue;
    if (id === 'pfSaveCtxBtn') { if (pf.locked || busy) button.disabled = true; continue; }
    button.disabled = pf.locked || busy || pf.listing && id === 'pfListBranchesBtn';
  }
  if (!busy) void pfRefreshGate();
}

function pfRenderOpStatus(el: HTMLElement, op: PreflightOpStatus): void {
  const s = op.status || 'idle';
  if (s === 'idle') { el.className = 'pf-progress'; el.textContent = 'Idle'; return; }
  if (s === 'running') {
    el.className = 'pf-progress running';
    const pct = typeof op.percent === 'number' ? Math.max(0, Math.min(100, op.percent)) : 0;
    const label = op.label || op.operation || '...';
    const lines = (op.messages || [])
      .flatMap((m) => String(m).split('\n'))
      .filter((l) => l.trim().length > 0)
      .slice(-6);
    el.innerHTML =
      `<div class="pf-progress-label">⟳ ${esc(label)}</div>` +
      `<div class="pf-bar"><div class="pf-bar-fill" style="width:${pct}%"></div></div>` +
      `<div class="pf-progress-pct">${pct}%</div>` +
      (lines.length > 0 ? `<div class="pf-progress-msg">${lines.map((l) => esc(l)).join('<br>')}</div>` : '');
    return;
  }
  if (s === 'error') {
    el.className = 'pf-progress error';
    el.innerHTML = esc(`✗ ${op.operation || ''}: ${op.error || 'failed'}`).replace(/\n/g, '<br>');
    return;
  }
  if (s === 'done') {
    let detail = '';
    if (op.operation === 'run-intake') {
      detail = ` — ${op.can_migrate ? 'documentation can be migrated' : 'documentation cannot be migrated yet'}`
        + ` (viability: ${op.viability_level || '-'}${op.was_cached ? ', cached result' : ''})`;
    } else if (op.imports && op.imports.length) {
      detail = ' ' + op.imports.map(m => `${m.source} → ${m.destination}`).join(', ');
    } else if (op.destination) {
      detail = ` → ${op.destination}`;
    }
    el.className = 'pf-progress done';
    el.textContent = `✓ Done: ${op.operation || ''}${detail}`;
  }
}


async function pfLoadStatus(): Promise<void> {
  const box = document.getElementById('pfStatusBox');
  if (!box) return;
  try {
    const s = await fetchPreflightStatus();
    if (!s.ok) { box.className = 'pf-progress error'; box.textContent = 'Error: ' + (s.error || 'failed'); return; }
    const docPart = s.docs.intake_ready
      ? `✓ Docs validated (${s.docs.processable} processable)`
      : (s.docs.ready
        ? `⚠ ${s.docs.processable} docs found — run "Validate documentation" to index them`
        : `✗ No processable docs (${s.docs.count} total in ${s.docs.input_dir})`);
    const dbPart = s.db.no_database_declared
      ? '✓ No DB declared'
      : (s.db.has_evidence ? `✓ DB: ${s.db.file_count} file(s)` : '? No DB evidence');
    const ctxPart = s.context.exists
      ? `✓ Context: ${s.context.strategy || 'exists'} (${s.context.viability_level || '-'})${s.context.locked ? ' LOCKED' : ''}`
      : '✗ No context';
    const legacyPart = s.legacy_code.exists ? '✓ Legacy code present' : '○ No legacy code';
    box.className = 'pf-progress' + (s.docs.intake_ready ? ' done' : ' warn');
    box.innerHTML = `<b>Docs:</b> ${esc(docPart)}&nbsp; <b>DB:</b> ${esc(dbPart)}<br><b>Context:</b> ${esc(ctxPart)}&nbsp; <b>Legacy:</b> ${esc(legacyPart)}`
      + (!s.docs.ready && s.analysis?.state === 'code'
        ? '<br><b>No documentation:</b> the source code can be analysed to generate it. <a class="btn btn-primary" href="#/analysis" id="pfStartAnalysis">Comenzar análisis</a>'
        : !s.docs.ready && s.analysis?.state === 'none' ? '<br><b>No documentation and no source code:</b> there is nothing to analyse.' : '')
      + (s.docs.intake_ready ? '' : viabilityDetailsHtml(s.context.viability_details))
      + `<br><b>Documentation directory:</b> ${esc(s.docs.input_dir || 'unknown')} (in Docker, this is the mounted directory, not an arbitrary host folder).`;
    void pfRefreshGate();
    const opBox = document.getElementById('pfOpStatus');
    if (opBox && s.op) pfRenderOpStatus(opBox as HTMLElement, s.op);
  } catch (e) {
    if (box) { box.className = 'pf-progress error'; box.textContent = 'Error: ' + (e as Error).message; }
  }
}

function pfStartOpPoll(initialEl?: HTMLElement): void {
  pfStopOpPoll();
  const seq = pf.pollSeq;
  const modal = document.getElementById('preflightModal');
  let previousStatus: string | undefined;
  const _tick = async () => {
    if (seq !== pf.pollSeq || document.getElementById('preflightModal') !== modal) return;
    const opBox = document.getElementById('pfOpStatus') as HTMLElement | null;
    if (!opBox) { pfStopOpPoll(); return; }
    try {
      const op = await fetchPreflightOpStatus();
      if (seq !== pf.pollSeq) return;
      pfSetBusy(op.status === 'running');
      if (op.status === 'running' && ['run-intake', 'clone-git'].includes(op.operation || '')) {
        pfShowBlockingOverlay(op.operation);
      }
      pfRenderOpStatus(opBox, op);
      if (document.getElementById('pfBlockingOverlay')) pfUpdateBlockingOverlay(op);
      if (op.status !== 'running') {
        if (op.status === 'done' && previousStatus !== 'done') {
          pfRemoveBlockingOverlay();
          if (op.operation === 'run-intake') {
            window.dispatchEvent(new CustomEvent('mg:modules-changed'));
          }
        }
        await pfLoadStatus();
      }
      previousStatus = op.status;
    } catch (e) {
      if (seq !== pf.pollSeq) return;
      opBox.className = 'pf-progress error';
      opBox.textContent = 'Unable to refresh operation status: ' + (e as Error).message;
      if (document.getElementById('pfBlockingOverlay')) {
        pfUpdateBlockingOverlay({ status: 'error', error: opBox.textContent });
      }
    }
    if (seq === pf.pollSeq) pf.opTimer = setTimeout(_tick, 2000);
  };
  pf.opTimer = setTimeout(_tick, initialEl ? 0 : 300);
}

async function pfListBranches(): Promise<void> {
  if (pf.locked || pf.busy || pf.listing) return;
  const urlEl = document.getElementById('pfGitUrl') as HTMLInputElement | null;
  const url = urlEl?.value?.trim();
  const opBox = document.getElementById('pfGitStatus') as HTMLElement | null;
  const button = document.getElementById('pfListBranchesBtn') as HTMLButtonElement | null;
  const sel = document.getElementById('pfGitBranchSelect') as HTMLSelectElement | null;
  if (!url) {
    if (opBox) { opBox.className = 'pf-progress error'; opBox.textContent = 'Enter a Git SSH URL before listing branches.'; }
    urlEl?.focus();
    return;
  }
  pf.listing = true;
  if (button) button.disabled = true;
  if (sel) {
    sel.disabled = true;
    sel.innerHTML = '<option value="">— fetching branches —</option>';
  }
  if (opBox) { opBox.className = 'pf-progress running'; opBox.textContent = '⟳ Connecting to the Git server and fetching branches (up to 30 seconds)...'; }
  try {
    const res = await fetchPreflightBranches(url);
    if (urlEl?.value.trim() !== url || document.getElementById('pfGitStatus') !== opBox) return;
    if (!res.ok) {
      throw new Error(res.error || 'Unable to retrieve branches.');
    }
    const branches = res.branches || [];
    if (sel) {
      sel.innerHTML = '<option value="">— select branch —</option>'
        + branches.map(b => `<option value="${esc(b)}">${esc(b)}</option>`).join('');
    }
    if (opBox) {
      opBox.className = branches.length ? 'pf-progress done' : 'pf-progress warn';
      opBox.textContent = branches.length
        ? `✓ ${branches.length} branch(es) fetched. Select a branch, then Clone & import.`
        : 'The repository is reachable but has no branches. Check that the URL points to a populated repository.';
    }
  } catch (e) {
    if (urlEl?.value.trim() !== url || document.getElementById('pfGitStatus') !== opBox) return;
    if (sel) sel.innerHTML = '<option value="">— branches unavailable —</option>';
    if (opBox) {
      opBox.className = 'pf-progress error';
      const message = (e as Error).message;
      opBox.textContent = `✗ ${message === 'Failed to fetch'
        ? 'Cannot reach the dashboard server. Check its address and that the container is running.'
        : message}`;
    }
  } finally {
    if (document.getElementById('pfGitStatus') === opBox) {
      pf.listing = false;
      if (button) button.disabled = pf.locked || pf.busy;
      if (sel) sel.disabled = pf.locked || !sel.options[1];
    }
  }
}

// ── Blocking clone/import overlay ─────────────────────────────────────────────

function pfShowBlockingOverlay(operation = 'clone-git'): void {
  if (document.getElementById('pfBlockingOverlay')) return;
  const el = document.createElement('div');
  el.id = 'pfBlockingOverlay';
  el.className = 'pf-blocking';
  el.setAttribute('role', 'dialog');
  el.setAttribute('aria-label', operation === 'run-intake' ? 'Validating and ordering documentation' : 'Importing source repository');
  el.setAttribute('aria-busy', 'true');
  el.innerHTML = `
<div class="pf-blocking-card">
  <div class="pf-blocking-title">${operation === 'run-intake' ? 'Validating documentation and ordering modules' : 'Importing source repository'}</div>
  <div class="pf-working">Working — please wait. Start is disabled until completion.</div>
  <div class="pf-bar"><div class="pf-bar-fill" id="pfBlockingFill"></div></div>
  <div class="pf-blocking-pct" id="pfBlockingPct">0%</div>
  <div class="pf-blocking-phase" id="pfBlockingPhase" role="status" aria-live="polite">${operation === 'run-intake' ? 'Validating documentation (1/2)...' : 'Connecting to Git; waiting for transfer progress...'}</div>
</div>`;
  document.body.appendChild(el);
}

function pfUpdateBlockingOverlay(op: PreflightOpStatus): void {
  const fill = document.getElementById('pfBlockingFill');
  const pct = document.getElementById('pfBlockingPct');
  const phase = document.getElementById('pfBlockingPhase');
  const percent = typeof op.percent === 'number' ? op.percent : 0;
  if (fill) fill.style.width = `${Math.max(0, Math.min(100, percent))}%`;
  if (pct) pct.textContent = `${percent}%`;
  if (phase) phase.textContent = op.label || (op.status === 'running' ? 'Working...' : '');
  if (op.status === 'error') {
    document.getElementById('pfBlockingOverlay')?.setAttribute('aria-busy', 'false');
    const working = document.querySelector('#pfBlockingOverlay .pf-working');
    if (working) working.textContent = 'Operation failed. Review the error below.';
    if (fill) fill.classList.add('error');
    if (phase) phase.textContent = `Error: ${op.error || 'failed'}`;
    if (pct) pct.textContent = 'Failed';
    const card = document.querySelector('#pfBlockingOverlay .pf-blocking-card');
    if (card && !document.getElementById('pfBlockingClose')) {
      const closeBtn = document.createElement('button');
      closeBtn.id = 'pfBlockingClose';
      closeBtn.className = 'btn btn-danger tm-close';
      closeBtn.textContent = 'Close';
     
      closeBtn.addEventListener('click', () => pfRemoveBlockingOverlay());
      card.appendChild(closeBtn);
    }
  }
}

function pfRemoveBlockingOverlay(): void {
  const el = document.getElementById('pfBlockingOverlay');
  if (el) el.remove();
}

function pfChooseDocumentation(): Promise<'keep' | 'replace' | null> {
  return new Promise(resolve => {
    const dialog = document.createElement('div');
    dialog.className = 'pf-blocking';
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-label', 'Documentation import conflict');
    dialog.innerHTML = `<div class="pf-blocking-card">
      <div class="pf-blocking-title">Local documentation already exists</div>
      <p>If Git also contains documentation, choose which source to use. The selected source must contain processable documents; invalid input cancels the import without changing existing inputs.</p>
      <button class="btn btn-secondary" data-choice="keep">Keep local documentation</button>
      <button class="btn btn-danger" data-choice="replace">Replace with Git documentation</button>
      <button class="btn btn-secondary" data-choice="cancel">Cancel import</button>
    </div>`;
    dialog.querySelectorAll<HTMLButtonElement>('[data-choice]').forEach(button => {
      button.addEventListener('click', () => {
        dialog.remove();
        resolve(button.dataset.choice === 'keep' ? 'keep' : button.dataset.choice === 'replace' ? 'replace' : null);
      });
    });
    document.body.appendChild(dialog);
    dialog.querySelector<HTMLButtonElement>('button')?.focus();
  });
}

async function pfCloneGit(): Promise<void> {
  const url = (document.getElementById('pfGitUrl') as HTMLInputElement | null)?.value?.trim();
  const branch = (document.getElementById('pfGitBranchSelect') as HTMLSelectElement | null)?.value?.trim();
  const gitStatus = document.getElementById('pfGitStatus');
  if (pf.locked || pf.busy) return;
  if (!url || !branch) {
    if (gitStatus) {
      gitStatus.className = 'pf-progress error';
      gitStatus.textContent = !url ? 'Enter a Git SSH URL.' : 'List branches and select one before importing.';
    }
    return;
  }

  const opBox = document.getElementById('pfOpStatus') as HTMLElement | null;
  pfStopOpPoll();
  pfSetBusy(true);
  let queued = false;
  try {
    const status = await fetchPreflightStatus();
    if (!status.ok) throw new Error(status.error || 'Unable to check existing documentation.');
    const policy = status.docs.count ? await pfChooseDocumentation() : undefined;
    if (policy === null) return;
    pfShowBlockingOverlay();
    if (opBox) { opBox.className = 'pf-progress running'; opBox.textContent = `⟳ Cloning ${url} (${branch})...`; }
    const res = await postPreflightCloneGit({ url, branch, documentation_policy: policy });
    queued = !!res.queued;
    if (opBox) pfRenderOpStatus(opBox, res.queued ? { status: 'running', operation: 'clone-git' } : { status: res.ok ? 'done' : 'error', operation: 'clone-git', ...res });
    if (res.queued) {
      pfStartOpPoll();
    } else {
      pfUpdateBlockingOverlay({ ...res, status: res.ok ? 'done' : 'error' });
      if (res.ok) { pfRemoveBlockingOverlay(); await pfLoadStatus(); }
    }
  } catch (e) {
    pfUpdateBlockingOverlay({ status: 'error', error: (e as Error).message });
    if (opBox) { opBox.className = 'pf-progress error'; opBox.textContent = `✗ ${esc((e as Error).message)}`; }
  } finally {
    if (!queued) { pfSetBusy(false); void pfRefreshGate(); pfStartOpPoll(); }
  }
}

export async function pfRunIntake(force: boolean): Promise<void> {
  if (pf.locked || pf.busy) return;
  const opBox = document.getElementById('pfOpStatus') as HTMLElement | null;
  pfStopOpPoll();
  pfSetBusy(true);
  let queued = false;
  pfShowBlockingOverlay('run-intake');
  if (opBox) { opBox.className = 'pf-progress running'; opBox.textContent = '⟳ Starting intake...'; }
  try {
    const res = await postPreflightRunIntake(force);
    queued = !!res.queued;
    if (opBox) pfRenderOpStatus(opBox, res.queued ? { status: 'running', operation: 'run-intake' } : { status: res.ok ? 'done' : 'error', operation: 'run-intake', ...res });
    if (res.queued) {
      pfStartOpPoll();
    } else if (res.ok) {
      pfRemoveBlockingOverlay();
      await pfLoadStatus();
    }
    if (!res.ok) pfUpdateBlockingOverlay({ status: 'error', error: res.error || 'failed' });
    if (!res.ok && opBox) { opBox.className = 'pf-progress error'; opBox.textContent = '✗ ' + (res.error || 'failed'); }
  } catch (e) {
    pfUpdateBlockingOverlay({ status: 'error', error: (e as Error).message });
    if (opBox) { opBox.className = 'pf-progress error'; opBox.textContent = `✗ ${esc((e as Error).message)}`; }
  } finally {
    if (!queued) { pfSetBusy(false); void pfRefreshGate(); pfStartOpPoll(); }
  }
}

export async function pfSaveContext(postActionFn: (path: string) => Promise<boolean>): Promise<void> {
  const btn = document.getElementById('pfSaveCtxBtn') as HTMLButtonElement | null;
  const opBox = document.getElementById('pfOpStatus') as HTMLElement | null;
  if (btn) btn.disabled = true;
  try {
    const saveRes = await postPreflightSaveContext();
    if (!saveRes.ok) {
      if (opBox) { opBox.className = 'pf-progress error'; opBox.textContent = `✗ Save failed: ${saveRes.error || 'unknown error'}`; }
      return;
    }
    if (opBox) { opBox.className = 'pf-progress running'; opBox.textContent = '⟳ Context saved — starting migration...'; }
    if (await postActionFn('/api/start')) {
      document.getElementById('preflightModal')?.remove();
      pfStopOpPoll();
    } else if (opBox) {
      opBox.className = 'pf-progress error';
      opBox.textContent = 'Migration could not start. Check the dashboard error message and retry.';
    }
  } catch (e) {
    if (opBox) { opBox.className = 'pf-progress error'; opBox.textContent = `✗ ${esc((e as Error).message)}`; }
  } finally {
    if (btn) btn.disabled = true;
    void pfRefreshGate();
  }
}

function pfProjectInput(id: string): HTMLInputElement | null {
  return document.getElementById(id) as HTMLInputElement | null;
}

function pfProjectStatus(cls: string, text: string): void {
  const box = document.getElementById('pfProjStatus');
  if (box) { box.className = 'pf-progress' + (cls ? ` ${cls}` : ''); box.textContent = text; }
}

function pfApplyStartGate(setup: ProjectSetup): void {
  const btn = document.getElementById('pfSaveCtxBtn') as HTMLButtonElement | null;
  if (!btn) return;
  if (pf.locked || pf.busy) { btn.disabled = true; btn.title = pf.busy ? 'Setup operation in progress' : 'Migration already started'; return; }
  btn.disabled = !setup.start_allowed;
  const pending = (setup.missing || []).join('; ');
  btn.title = setup.start_allowed ? '' : 'Pending: ' + pending;
  const gateEl = document.getElementById('pfStartGateMsg');
  if (gateEl) {
    gateEl.textContent = setup.start_allowed ? '' : 'Start is disabled — pending: ' + pending;
    gateEl.style.display = setup.start_allowed ? 'none' : '';
  }
}

function pfApplyLock(locked: boolean): void {
  pf.projectLocked = locked;
  const eff = pf.projectLocked || pf.locked;
  for (const id of ['pfProjName', 'pfProjSlug', 'pfProjRepo']) {
    const el = pfProjectInput(id);
    if (el) el.disabled = eff;
  }
  const btn = document.getElementById('pfProjSaveBtn') as HTMLButtonElement | null;
  if (btn) btn.style.display = eff ? 'none' : '';
  const stack = document.getElementById('pfProjStack') as HTMLSelectElement | null;
  if (stack) stack.disabled = eff || !stack.options.length;
}

/** Re-evaluate Start (dialog + main page) without touching the edited fields. */
async function pfRefreshGate(): Promise<void> {
  try {
    pfApplyStartGate(await fetchProjectSetup());
  } catch (e) {
    const button = document.getElementById('pfSaveCtxBtn') as HTMLButtonElement | null;
    if (button) { button.disabled = true; button.title = 'Cannot verify readiness: ' + (e as Error).message; }
  }
  window.dispatchEvent(new CustomEvent('mg:project-setup-changed'));
}

export async function pfReloadProjectIdentity(): Promise<void> {
  const button = document.getElementById('pfProjReloadBtn') as HTMLButtonElement | null;
  if (!button || button.disabled || pf.busy) return;
  button.disabled = true;
  try {
    const res = await fetchProjectSetup();
    if (!res.ok) throw new Error(res.error || 'Unable to load project.');
    const name = pfProjectInput('pfProjName'), slug = pfProjectInput('pfProjSlug');
    if (name) name.value = res.name || '';
    if (slug) slug.value = res.slug || '';
    pfProjectStatus('done', 'Name and slug reloaded from the saved project.');
  } catch (e) {
    pfProjectStatus('error', `✗ ${(e as Error).message}`);
  } finally {
    button.disabled = false;
  }
}

async function pfLoadProjectStack(): Promise<void> {
  const select = document.getElementById('pfProjStack') as HTMLSelectElement | null;
  const status = document.getElementById('pfStackStatus');
  if (!select) return;
  try {
    const cfg = await fetchConfig();
    if (!cfg.ok) throw new Error(cfg.error || 'Unable to load target stacks.');
    const stack = cfg.target_stack;
    const options = stack?.options || stack?.available?.map(id => ({ id, label: id })) || [];
    select.innerHTML = options.map(o => `<option value="${esc(o.id)}"${o.id === stack?.active ? ' selected' : ''}>${esc(o.label)}</option>`).join('');
    select.value = stack?.active || '';
    select.dataset['saved'] = select.value;
    select.disabled = pf.locked || pf.projectLocked || !options.length;
    if (status) { status.className = 'pf-progress'; status.textContent = ''; }
  } catch (e) {
    select.disabled = true;
    if (status) { status.className = 'pf-progress error'; status.textContent = `✗ ${(e as Error).message}`; }
  }
}

function pfChangeStack(saveStack: (value: string) => Promise<boolean>): void {
  const select = document.getElementById('pfProjStack') as HTMLSelectElement | null;
  const status = document.getElementById('pfStackStatus');
  if (!select || pf.locked || pf.projectLocked || pf.busy || pfStackSave) return;
  const previous = select.dataset['saved'] || '';
  const value = select.value;
  select.disabled = true;
  if (status) { status.className = 'pf-progress running'; status.textContent = 'Saving stack...'; }
  const saving = (async (): Promise<boolean> => {
    try {
      if (!await saveStack(value)) throw new Error('The server rejected the stack.');
      select.dataset['saved'] = value;
      if (status) { status.className = 'pf-progress done'; status.textContent = 'Stack saved.'; }
      await pfRefreshGate();
      return true;
    } catch (e) {
      select.value = previous;
      if (status) { status.className = 'pf-progress error'; status.textContent = `✗ ${(e as Error).message}`; }
      return false;
    } finally {
      select.disabled = pf.locked || pf.projectLocked;
    }
  })();
  pfStackSave = saving;
  void saving.finally(() => { if (pfStackSave === saving) pfStackSave = null; });
}

async function pfLoadProjectSetup(): Promise<void> {
  try {
    const res = await fetchProjectSetup();
    const name = pfProjectInput('pfProjName'), slug = pfProjectInput('pfProjSlug'), repo = pfProjectInput('pfProjRepo');
    if (name) name.value = res.name || '';
    if (slug) slug.value = res.slug || '';
    if (repo) repo.value = res.repository || '';
    const gitUrl = document.getElementById('pfGitUrl') as HTMLInputElement | null;
    if (gitUrl && !gitUrl.value) gitUrl.value = res.source_repository || '';
    const savedBranch = res.source_branch || '';
    if (savedBranch) {
      const branchSel = document.getElementById('pfGitBranchSelect') as HTMLSelectElement | null;
      if (branchSel) {
        const exists = [...branchSel.options].some(o => o.value === savedBranch);
        if (!exists) {
          const opt = document.createElement('option');
          opt.value = savedBranch;
          opt.textContent = savedBranch;
          branchSel.appendChild(opt);
        }
        branchSel.value = savedBranch;
      }
    }
    pfApplyLock(!!res.locked);
    pfApplyStartGate(res);
    if (res.locked) {
      pfProjectStatus('warn', '🔒 Locked: output already generated. Run "mg clean --generated-only" in the CLI to change name, slug or repository.');
    } else {
      pfProjectStatus('', 'Loaded from the saved configuration');
    }
  } catch (e) {
    pfProjectStatus('error', `✗ ${(e as Error).message}`);
  }
}

/** Remember the source repository URL/branch so they survive closing Setup. */
export async function pfPersistSourceRepo(): Promise<void> {
  const repository = (document.getElementById('pfGitUrl') as HTMLInputElement | null)?.value.trim() ?? '';
  const branch = (document.getElementById('pfGitBranchSelect') as HTMLSelectElement | null)?.value.trim() ?? '';
  try {
    const res = await postSourceRepo({ repository, branch });
    if (!res.ok) throw new Error(res.error || 'Unable to save source repository.');
  } catch (e) {
    const box = document.getElementById('pfGitStatus');
    if (box) { box.className = 'pf-progress error'; box.textContent = 'Source repository was not saved: ' + (e as Error).message; }
  }
}

export async function pfSaveProjectSetup(): Promise<boolean> {
  if (pf.busy || pf.locked || pf.projectLocked) return false;
  if (pfStackSave && !await pfStackSave) return false;
  const stack = document.getElementById('pfProjStack') as HTMLSelectElement | null;
  if (stack && (!stack.options.length || !stack.value)) {
    pfProjectStatus('error', '✗ Select a stack before saving the project.');
    return false;
  }
  const buttons = ['pfProjSaveBtn'].map(id => document.getElementById(id) as HTMLButtonElement | null);
  const body = {
    name: pfProjectInput('pfProjName')?.value.trim() || '',
    slug: pfProjectInput('pfProjSlug')?.value.trim() || '',
    repository: pfProjectInput('pfProjRepo')?.value.trim() || '',
  };
  buttons.forEach(button => { if (button) button.disabled = true; });
  pfProjectStatus('running', '⟳ Saving...');
  try {
    const res = await postProjectSetup(body);
    if (!res.ok) { pfProjectStatus('error', `✗ ${res.error || 'save failed'}`); return false; }
    const changed = (res.changed || []).join(', ') || 'no changes';
    pfProjectStatus('done', `✓ Saved (${changed})`);
    pfApplyStartGate(res);
    window.dispatchEvent(new CustomEvent('mg:project-setup-changed'));
    return true;
  } catch (e) {
    pfProjectStatus('error', `✗ ${(e as Error).message}`);
    return false;
  } finally {
    buttons.forEach(button => { if (button) button.disabled = pf.locked || pf.busy; });
  }
}

// Roles are categories, not states: keep them neutral so colour stays reserved for status.
const ROLE_BADGE: Record<string, string> = { prepare: 'badge-muted', implement: 'badge-muted', qa: 'badge-muted', fix: 'badge-muted' };

export function openPreflightModal(reason = '', postActionFn: (path: string) => Promise<boolean>, isActive = false, openAgentsStackFn?: () => void, host?: HTMLElement, saveStack?: (value: string) => Promise<boolean>): void {
  pfStopOpPoll();
  pfStackSave = null;
  pf.projectLocked = false;
  pf.locked = isActive;
  pf.busy = false;
  pf.listing = false;
  const id = 'preflightModal';
  const existing = document.getElementById(id);
  if (existing) existing.remove();

  const overlay = document.createElement('div');
  overlay.id = id;
  overlay.className = 'tm-overlay';
  overlay.innerHTML = `
<div class="tm-dialog setup-dialog" role="dialog" aria-modal="true" aria-label="Setup">
  <div class="tm-title">Setup</div>
  <div class="tm-body pt-0">
    <div class="pf-section" data-pf-section="workspace-status">
      <div class="pf-h3">Workspace status</div>
      <div class="pf-progress" id="pfStatusBox">Loading...</div>
    </div>
    <div class="pf-section" data-pf-section="source">
      <div class="pf-h3">Source repository (Git SSH)</div>
      <div class="pf-help">Git must contain <b>code</b> and <b>db</b>. Documentation can be supplied separately; local documentation is never overwritten without confirmation.</div>
      <div class="pf-input-row mb-6">
        <input class="flex-3" type="text" id="pfGitUrl" placeholder="git@github.com:org/repo.git">
        <button class="btn btn-secondary" id="pfListBranchesBtn">List branches</button>
      </div>
      <div class="pf-progress mb-8 pre-wrap" id="pfGitStatus" role="status" aria-live="polite">Enter a repository SSH URL and click List branches. SSH authentication runs on the server/container, not in your browser.</div>
      <div class="pf-input-row mb-12">
        <select class="flex-1" id="pfGitBranchSelect">
          <option value="">— select branch —</option>
        </select>
      </div>
      <div class="pf-input-row mt-10">
        <button class="btn btn-secondary btn-warn" id="pfCloneBtn">Clone &amp; import</button>
      </div>
    </div>

    <div class="pf-section" data-pf-section="project">
      <div class="pf-h3">Project</div>
      <div class="pf-map-grid">
        <span class="pf-map-label">Name</span>
        <input type="text" id="pfProjName" class="pf-map-input" placeholder="e.g. vista-movimiento">
        <span class="pf-map-label">Slug</span>
        <input type="text" id="pfProjSlug" class="pf-map-input" placeholder="e.g. vista-movimiento">
        <span class="pf-map-label">Stack</span>
        <select id="pfProjStack" class="pf-map-input" disabled></select>
        <span class="pf-map-label">Output repository (Git SSH)</span>
        <input type="text" id="pfProjRepo" class="pf-map-input" placeholder="git@gitlab.com:org/migrated-app.git">
      </div>
      <div class="pf-progress mt-8" id="pfStackStatus" role="status" aria-live="polite"></div>
      <div class="pf-input-row mt-10">
        <button class="btn btn-secondary" id="pfProjReloadBtn">Reload name &amp; slug</button>
        <button class="btn btn-secondary btn-warn" id="pfProjSaveBtn">Save project</button>
      </div>
      <div class="pf-progress mt-8" id="pfProjStatus">Loading...</div>
    </div>

    <div class="pf-section" data-pf-section="agents-link">
      <div class="pf-h3">Agents</div>
      <div class="pf-input-row">
        <button class="btn btn-secondary btn-warn" id="pfAgentsStackBtn">Agents</button>
      </div>
    </div>

    <div class="pf-section no-border" data-pf-section="operation">
      <div class="pf-h3">Status</div>
      <div class="pf-progress mb-16" id="pfOpStatus" role="status" aria-live="polite">Idle</div>
    </div>
  </div>
  <div class="tm-btns">
    <div class="pf-progress warn" id="pfStartGateMsg" style="display:none;margin-right:auto"></div>
    <button class="btn btn-secondary" id="pfRunIntakeBtn">Validate documentation</button>
    <button class="btn btn-primary" id="pfSaveCtxBtn" disabled>Start</button>
    <button class="btn btn-danger" id="pfClose">Close</button>
  </div>
</div>`;
  mountOverlay(overlay, host);

  (document.getElementById('pfClose') as HTMLButtonElement).addEventListener('click', () => { overlay.remove(); pfStopOpPoll(); });
  overlay.addEventListener('click', e => { if (e.target === overlay) { overlay.remove(); pfStopOpPoll(); } });
  (document.getElementById('pfListBranchesBtn') as HTMLButtonElement).addEventListener('click', () => void pfListBranches());
  (document.getElementById('pfCloneBtn') as HTMLButtonElement).addEventListener('click', () => void pfCloneGit());
  (document.getElementById('pfRunIntakeBtn') as HTMLButtonElement).addEventListener('click', () => void pfRunIntake(true));
  (document.getElementById('pfSaveCtxBtn') as HTMLButtonElement).addEventListener('click', () => void pfSaveContext(postActionFn));
  (document.getElementById('pfProjSaveBtn') as HTMLButtonElement).addEventListener('click', () => void pfSaveProjectSetup());
  (document.getElementById('pfProjReloadBtn') as HTMLButtonElement).addEventListener('click', () => void pfReloadProjectIdentity());
  if (saveStack) document.getElementById('pfProjStack')?.addEventListener('change', () => pfChangeStack(saveStack));
  (document.getElementById('pfAgentsStackBtn') as HTMLButtonElement).addEventListener('click', () => openAgentsStackFn?.());

  const branchSelect = document.getElementById('pfGitBranchSelect') as HTMLSelectElement | null;
  if (branchSelect) {
    branchSelect.addEventListener('change', () => void pfPersistSourceRepo());
  }
  document.getElementById('pfGitUrl')?.addEventListener('input', () => {
    if (branchSelect) {
      branchSelect.innerHTML = '<option value="">— list branches for this repository —</option>';
      branchSelect.disabled = true;
    }
    const box = document.getElementById('pfGitStatus');
    if (box) { box.className = 'pf-progress'; box.textContent = 'Repository changed. Click List branches to check SSH access.'; }
  });
  document.getElementById('pfGitUrl')?.addEventListener('change', () => void pfPersistSourceRepo());

  void pfLoadStatus();
  void pfLoadProjectSetup();
  void pfLoadProjectStack();

  // `isActive` = migration already started (running or output generated): Setup is
  // view-only, except Agents which stays editable.
  pf.locked = isActive;
  if (isActive) {
    ['pfListBranchesBtn', 'pfCloneBtn', 'pfRunIntakeBtn', 'pfSaveCtxBtn', 'pfProjSaveBtn', 'pfProjStack'].forEach(bid => {
      const b = document.getElementById(bid) as HTMLButtonElement | null;
      if (b) { b.disabled = true; b.title = 'Migration already started'; }
    });
    overlay.querySelectorAll('input, select, textarea').forEach(el => {
      (el as HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement).disabled = true;
    });
  }

  if (reason === 'missing-scope') {
    const opBox = document.getElementById('pfOpStatus') as HTMLElement | null;
    if (opBox) {
      opBox.className = 'pf-progress warn';
      opBox.textContent = 'No modules/submodules detected. Import or change the source directories, then validate documentation.';
    }
  }
  pfStartOpPoll();
}

// ── Agents modal ──────────────────────────────────────────────────────────────

export async function openAgentsStackModal(
  cfg: ConfigResponse,
  saveAgentModelFn: (agentName: string, model: string) => Promise<void>,
  saveAgentRunnerFn: (agentName: string, runner: string) => Promise<void>,
  saveAgentProviderFn: (agentName: string, provider: string, model: string) => Promise<void>,
  host?: HTMLElement,
): Promise<void> {
  const id = 'agentsStackModal';
  const existing = document.getElementById(id);
  if (existing) existing.remove();

  // Freshen agent runner/model overrides before opening.
  try {
    const [agentModelsRes, agentRunnersRes] = await Promise.all([fetchAgentModels(), fetchAgentRunners()]);
    (cfg.agents || []).forEach((agent: AgentConfig) => {
      if (agentRunnersRes.ok && agentRunnersRes.runners?.[agent.name]) agent.runner = agentRunnersRes.runners[agent.name];
      if (agentModelsRes.ok && agentModelsRes.models?.[agent.name]) agent.model = agentModelsRes.models[agent.name];
    });
  } catch (e) {
    const box = document.getElementById('errorBanner');
    if (box) { box.textContent = 'Unable to load agent settings: ' + (e as Error).message; box.style.display = ''; }
    return;
  }

  const agents = cfg.agents || [];
  const wf = cfg.workflow_agents || {};
  const wfRoles: Record<string, string> = {};
  for (const [role, val] of Object.entries(wf)) {
    if (Array.isArray(val)) val.forEach(n => { wfRoles[n] = role; });
    else if (val) wfRoles[val as string] = role;
  }
  const roleBadge: Record<string, string> = { prepare: 'Prepare', implement: 'Implement', qa: 'QA', fix: 'Fix' };

  // Provider state shared by the agent rows and the AI providers section.
  const providers: ProvidersState = {
    labels: { copilot: 'GitHub Copilot' },
    ready: {},
    models: {},
  };
  const copilot = cfg.providers?.copilot;
  if (copilot) {
    providers.ready.copilot = !!copilot.ready;
    if (copilot.models?.length) providers.models.copilot = copilot.models;
  }

  const agentRows = agents.length ? agents.map(a => {
    const role = wfRoles[a.name] || '';
    const rb = roleBadge[role] || '';
    return `<div class="pf-agent-row">
      <div>
        <span class="pf-strong">${esc(a.label ?? a.name)}</span>
        ${rb ? `<span class="pf-badge ${ROLE_BADGE[role] || 'badge-muted'}">${rb}</span>` : ''}
        ${a.name === 'skill_creator' ? '<div class="pf-help sm">Only creates skills; does not participate in migrations.</div>' : ''}
      </div>
      <select class="pf-select-sm" data-agent-provider="${esc(a.name)}" title="Provider"></select>
      <select class="pf-select-sm pf-model-select" data-agent="${esc(a.name)}" title="Model"></select>
    </div>`;
  }).join('') : '<p class="muted">No agents configured.</p>';

  const overlay = document.createElement('div');
  overlay.id = id;
  overlay.className = 'tm-overlay';
  overlay.innerHTML = `  <div class="tm-dialog as-dialog" role="dialog" aria-modal="true" aria-label="Agents">
    <div class="tm-title">Agents</div>
    <div class="tm-body pt-4">
      <div class="pf-section" data-pf-section="providers">
        <div class="pf-h3">AI providers</div>
        <div class="pf-help sm">Credentials are stored on the server and never shown again.</div>
        <details class="disclosure pf-provider">
          <summary>GitHub Copilot <span class="pf-provider-status" data-provider-status="copilot">Checking…</span></summary>
          <div class="options-grid">
            <div class="field"><label for="asCopilotToken">Access token</label><input type="password" id="asCopilotToken" placeholder="Fine-grained token (github_pat_…), or use Connect with GitHub" autocomplete="off"></div>
          </div>
          <div class="pf-provider-actions">
            <button class="btn btn-primary" id="asCopilotTokenSave">Save token</button>
            <button class="btn btn-secondary" id="asCopilotConnect">Connect with GitHub</button>
            <button class="btn btn-secondary" data-provider-refresh="copilot">Refresh models</button>
            <button class="btn btn-warn" id="asCopilotLogout">Disconnect</button>
          </div>
          <div class="pf-provider-msg" data-provider-msg="copilot" role="status" aria-live="polite"></div>
        </details>
      </div>
      <div class="pf-section no-border" data-pf-section="agents">
        <div class="pf-h3">Agent configuration</div>
        ${agentRows}
      </div>
      <div id="asSaveStatus" class="pf-help sm" role="status" aria-live="polite">Changes save automatically for the next execution.</div>
    </div>
    <div class="tm-btns">
      <button class="btn btn-danger" id="asClose">Close</button>
    </div>
  </div>`;
  mountOverlay(overlay, host);

  (document.getElementById('asClose') as HTMLButtonElement).addEventListener('click', () => overlay.remove());
  overlay.addEventListener('click', e => { if (e.target === overlay) overlay.remove(); });

  const gateChanged = (): void => { window.dispatchEvent(new CustomEvent('mg:project-setup-changed')); };

  let saving = false;
  const save = async (label: string, action: () => Promise<void>, rollback: () => void): Promise<void> => {
    if (saving) { rollback(); return; }
    saving = true;
    const controls = [...overlay.querySelectorAll<HTMLSelectElement>('select')].map(el => ({ el, disabled: el.disabled }));
    controls.forEach(({ el }) => { el.disabled = true; });
    const status = overlay.querySelector<HTMLElement>('#asSaveStatus');
    if (status) { status.className = 'pf-progress running'; status.textContent = `Saving ${label}...`; }
    try {
      await action();
      if (status) { status.className = 'pf-progress done'; status.textContent = `${label} saved.`; }
      gateChanged();
    } catch (e) {
      rollback();
      if (status) { status.className = 'pf-progress error'; status.textContent = `${label} was not saved: ${(e as Error).message}`; }
    } finally {
      saving = false;
      controls.forEach(({ el, disabled }) => { el.disabled = disabled; });
    }
  };

  // ── agent rows: provider + model selects ──
  const providerSelect = (name: string): HTMLSelectElement | null =>
    overlay.querySelector<HTMLSelectElement>(`select[data-agent-provider="${CSS.escape(name)}"]`);
  const modelSelect = (name: string): HTMLSelectElement | null =>
    overlay.querySelector<HTMLSelectElement>(`select[data-agent="${CSS.escape(name)}"]`);

  const renderAgent = (a: AgentConfig): void => {
    const psel = providerSelect(a.name);
    if (psel) {
      const legacy = a.provider && a.provider !== 'copilot';
      psel.innerHTML = (legacy
        ? `<option value="${esc(a.provider!)}" selected disabled>Existing provider (switch to GitHub Copilot)</option>` : '')
        + `<option value="copilot"${a.provider === 'copilot' ? ' selected' : ''}${providers.ready.copilot ? '' : ' disabled'}>GitHub Copilot${providers.ready.copilot ? '' : ' (not connected)'}</option>`;
      psel.classList.toggle('pf-invalid', !!legacy || !providers.ready.copilot);
    }
    const msel = modelSelect(a.name);
    if (msel) {
      const ids = providers.ready[a.provider || ''] ? (providers.models[a.provider || ''] || []) : [];
      const current = a.model && ids.includes(a.model) ? a.model : '';
      msel.innerHTML = ids.length
        ? (current ? '' : '<option value="" selected>— choose a model —</option>')
          + ids.map(m => `<option value="${esc(m)}"${m === current ? ' selected' : ''}>${esc(m)}</option>`).join('')
        : '<option value="">(no models)</option>';
      msel.classList.toggle('pf-invalid', !current);
    }
  };
  const renderAgents = (): void => agents.forEach(renderAgent);
  renderAgents();

  overlay.querySelectorAll<HTMLSelectElement>('select[data-agent]').forEach(sel => {
    sel.addEventListener('change', () => {
      const agentName = sel.dataset['agent'] || '';
      const agent = agents.find(a => a.name === agentName);
      const previous = agent?.model || '';
      const value = sel.value;
      if (!value) return;
      void save('Agent model', async () => {
        await saveAgentModelFn(agentName, value);
        if (agent) { agent.model = value; renderAgent(agent); }
      }, () => { if (agent) { agent.model = previous; renderAgent(agent); } });
    });
  });

  const ai = initAiProviders(overlay, providers, () => renderAgents(), gateChanged);

  overlay.querySelectorAll<HTMLSelectElement>('select[data-agent-provider]').forEach(sel => {
    sel.addEventListener('change', () => {
      const agentName = sel.dataset['agentProvider'] || '';
      const agent = agents.find(x => x.name === agentName);
      if (!agent || sel.value !== 'copilot' || !providers.ready.copilot) return;
      const previous = { provider: agent.provider || '', model: agent.model || '' };
      const provider = 'copilot';
      void save('Agent provider', async () => {
        if (!providers.models[provider]) await ai.loadModels(provider, false);
        // The previous provider's model is not valid here: take the first one this provider returns.
        const model = (providers.models[provider] || [])[0] || '';
        const runner = 'copilot';
        if (runner && runner !== agent.runner) { await saveAgentRunnerFn(agentName, runner); agent.runner = runner; }
        await saveAgentProviderFn(agentName, provider, model);
        agent.provider = provider;
        agent.model = model;
        renderAgent(agent);
      }, () => { agent.provider = previous.provider; agent.model = previous.model; renderAgent(agent); });
    });
  });

  if (providers.ready.copilot && !providers.models.copilot) void ai.loadModels('copilot', false);
}

// ── GitHub Copilot connection ─────────────────────────────────────────────────

interface ProvidersState {
  labels: Record<string, string>;
  ready: Record<string, boolean>;
  /** Model ids returned by each provider (absent = not listed yet). */
  models: Record<string, string[]>;
}

const MODEL_SOURCE_NOTE: Record<string, string> = { live: '', cache: ' (cached)', none: '' };

function initAiProviders(
  overlay: HTMLElement,
  providers: ProvidersState,
  onChange: () => void,
  gateChanged: () => void,
): { loadModels: (pid: string, refresh: boolean) => Promise<void> } {
  const statuses: Record<string, LlmProviderStatus> = {};
  const catalogs: Record<string, LlmModelsResponse> = {};
  const q = <T extends HTMLElement>(selector: string): T | null => overlay.querySelector<T>(selector);
  // Messages about one provider go under its buttons; the rest use the dialog footer.
  const say = (cls: string, text: string, pid?: string): void => {
    const own = pid ? q<HTMLElement>(`[data-provider-msg="${pid}"]`) : null;
    if (own) { own.className = `pf-provider-msg ${cls}`.trim(); own.textContent = text; return; }
    const el = q<HTMLElement>('#asSaveStatus');
    if (el) { el.className = `pf-progress ${cls}`.trim(); el.textContent = text; }
  };
  const label = (pid: string): string => statuses[pid]?.label || 'GitHub Copilot';

  const renderProvider = (pid: string): void => {
    const st = statuses[pid];
    const el = q<HTMLElement>(`[data-provider-status="${pid}"]`);
    if (!st || !el) return;
    const cat = catalogs[pid];
    const models = cat && st.ready ? ` · ${cat.models.length} model(s)${MODEL_SOURCE_NOTE[cat.source || ''] ?? ''}` : '';
    const origin = st.source === 'env' ? ' · from .env' : (st.source === 'dashboard' ? ' · saved here' : '');
    el.textContent = `${st.ready ? '✔' : '⚠'} ${st.message || (st.ready ? 'Ready' : 'Not configured')}${origin}${models}`;
    el.className = `pf-provider-status ${st.ready ? 'ok' : 'warn'}`;
    if (pid === 'copilot') {
      const logout = q<HTMLButtonElement>('#asCopilotLogout');
      if (logout) logout.disabled = !st.configured;
      const connect = q<HTMLButtonElement>('#asCopilotConnect');
      if (connect) connect.textContent = st.configured ? 'Reconnect with GitHub' : 'Connect with GitHub';
    }
    const refresh = q<HTMLButtonElement>(`button[data-provider-refresh="${pid}"]`);
    if (refresh) refresh.disabled = !st.ready;
  };
  const applyStatuses = (list: LlmProviderStatus[] | undefined): void => {
    (list || []).filter(st => st.provider === 'copilot').forEach(st => {
      statuses[st.provider] = st;
      providers.ready[st.provider] = st.ready;
      if (st.label) providers.labels[st.provider] = st.label;
      if (!st.ready) delete providers.models[st.provider];
      renderProvider(st.provider);
    });
    onChange();
    gateChanged();
  };
  const loadStatuses = async (): Promise<void> => {
    try { applyStatuses((await fetchLlmProviders()).providers); }
    catch (e) { say('error', `Unable to read the AI providers: ${(e as Error).message}`); }
  };

  const loadModels = async (pid: string, refresh: boolean): Promise<void> => {
    say('running', `Listing ${label(pid)} models…`, pid);
    try {
      const cat = await fetchProviderModels(pid, refresh);
      catalogs[pid] = cat;
      providers.models[pid] = (cat.models || []).map(m => m.id);
      renderProvider(pid);
      onChange();
      gateChanged();
      say(cat.error ? 'warn' : 'done', cat.error
        ? `${label(pid)}: ${cat.error}`
        : `${label(pid)}: ${cat.models.length} model(s) available.`, pid);
    } catch (e) {
      say('error', `${label(pid)} models could not be listed: ${(e as Error).message}`, pid);
    }
  };

  const busy = (btn: HTMLButtonElement | null, pid: string, action: () => Promise<void>): void => {
    if (btn) btn.disabled = true;
    void action().finally(() => { if (btn) btn.disabled = false; renderProvider(pid); });
  };

  overlay.querySelectorAll<HTMLButtonElement>('button[data-provider-refresh]').forEach(btn => {
    const pid = btn.dataset['providerRefresh'] || '';
    btn.addEventListener('click', () => busy(btn, pid, () => loadModels(pid, true)));
  });

  q<HTMLButtonElement>('#asCopilotConnect')?.addEventListener('click', () => {
    openCopilotLoginModal(() => { void loadStatuses().then(() => loadModels('copilot', true)); });
  });

  q<HTMLButtonElement>('#asCopilotLogout')?.addEventListener('click', ev => {
    if (!confirm('Disconnect GitHub Copilot (also ignores any token from .env)?\n\nAgents that use GitHub Copilot will not start until you connect again.')) return;
    busy(ev.currentTarget as HTMLButtonElement, 'copilot', async () => {
      try {
        delete providers.models['copilot'];
        applyStatuses((await logoutCopilot()).providers);
        say('done', 'GitHub Copilot disconnected.', 'copilot');
      } catch (e) { say('error', `Could not disconnect GitHub Copilot: ${(e as Error).message}`, 'copilot'); }
    });
  });

  q<HTMLButtonElement>('#asCopilotTokenSave')?.addEventListener('click', ev => busy(ev.currentTarget as HTMLButtonElement, 'copilot', async () => {
    const input = q<HTMLInputElement>('#asCopilotToken');
    const token = input?.value.trim() || '';
    if (!token) { say('warn', 'Paste a GitHub token first.', 'copilot'); return; }
    say('running', 'Saving the GitHub Copilot token…', 'copilot');
    try {
      applyStatuses((await postCopilotToken(token)).providers);
      if (input) input.value = '';
    } catch (e) {
      say('error', `The token was not saved: ${(e as Error).message}`, 'copilot');
      return;
    }
    await loadModels('copilot', true);
  }));

  void loadStatuses();
  return { loadModels };
}

// ── GitHub Copilot sign-in (device flow) ──────────────────────────────────────
// GitHub shows a URL and a code; the user authorises on github.com and the
// dashboard polls. The device code itself never reaches the browser.

export function openCopilotLoginModal(onConnected: () => void): void {
  const id = 'copilotLoginModal';
  document.getElementById(id)?.remove();
  const overlay = document.createElement('div');
  overlay.id = id;
  overlay.className = 'tm-overlay';
  overlay.innerHTML = `<div class="tm-dialog cl-dialog" role="dialog" aria-modal="true" aria-label="Connect GitHub Copilot">
    <div class="tm-title">Connect GitHub Copilot</div>
    <div class="tm-body">
      <ol class="cl-steps">
        <li>Open the GitHub page below.</li>
        <li>Enter the code.</li>
        <li>Authorise the access. This window continues on its own.</li>
      </ol>
      <a id="clUri" class="cl-link" href="https://github.com/login/device" target="_blank" rel="noopener noreferrer">Requesting a code from GitHub…</a>
      <div class="pf-input-row">
        <input id="clCode" class="cl-code" type="text" readonly value="" aria-label="Code for GitHub">
        <button class="btn btn-secondary" id="clCopy" disabled>Copy</button>
      </div>
      <div class="pf-progress mt-8" id="clStatus" role="status" aria-live="polite">Starting…</div>
    </div>
    <div class="tm-btns">
      <button class="btn btn-danger" id="clClose">Cancel</button>
    </div>
  </div>`;
  document.body.appendChild(overlay);

  let closed = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  const statusEl = overlay.querySelector('#clStatus') as HTMLElement;
  const closeBtn = overlay.querySelector('#clClose') as HTMLButtonElement;
  const close = (): void => {
    closed = true;
    if (timer) clearTimeout(timer);
    overlay.remove();
  };
  closeBtn.addEventListener('click', close);
  overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
  (overlay.querySelector('#clCopy') as HTMLButtonElement).addEventListener('click', () => {
    const code = (overlay.querySelector('#clCode') as HTMLInputElement).value;
    if (code) void navigator.clipboard?.writeText(code).then(() => { statusEl.textContent = 'Code copied to the clipboard.'; });
  });
  const fail = (message: string): void => {
    statusEl.className = 'pf-progress mt-8 error';
    statusEl.textContent = message;
    closeBtn.textContent = 'Close';
  };

  void (async () => {
    let flow;
    try {
      flow = await startCopilotLogin();
    } catch (err) {
      fail(`Could not start the sign-in: ${(err as Error).message}`);
      return;
    }
    if (closed) return;
    if (!flow.ok || !flow.flow_id) { fail(`Could not start the sign-in: ${flow.error || 'unknown error'}`); return; }
    const flowId = flow.flow_id;
    const uri = flow.verification_uri || 'https://github.com/login/device';
    const link = overlay.querySelector('#clUri') as HTMLAnchorElement;
    link.href = uri;
    link.textContent = uri;
    (overlay.querySelector('#clCode') as HTMLInputElement).value = flow.user_code || '';
    (overlay.querySelector('#clCopy') as HTMLButtonElement).disabled = false;
    statusEl.className = 'pf-progress mt-8 running';
    statusEl.textContent = 'Waiting for the authorisation on GitHub…';
    const deadline = Date.now() + (flow.expires_in || 900) * 1000;
    let interval = Math.max(1, flow.interval || 5);

    const poll = async (): Promise<void> => {
      if (closed) return;
      if (Date.now() > deadline) { fail('The code expired. Close and start again.'); return; }
      try {
        const res = await pollCopilotLogin(flowId);
        if (closed) return;
        interval = Math.max(1, res.interval || interval);
        if (res.status === 'authorized') {
          statusEl.className = 'pf-progress mt-8 done';
          statusEl.textContent = `✔ ${res.message || 'GitHub Copilot connected.'}`;
          closeBtn.textContent = 'Close';
          onConnected();
          timer = setTimeout(close, 1500);
          return;
        }
        if (res.status !== 'pending') { fail(res.message || `Sign-in finished: ${res.status}`); return; }
        const left = Math.max(0, Math.floor((deadline - Date.now()) / 1000));
        statusEl.textContent = `Waiting for the authorisation on GitHub… (code valid ${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')})`;
      } catch (err) {
        statusEl.textContent = `Waiting… (${(err as Error).message})`;
      }
      timer = setTimeout(() => void poll(), interval * 1000);
    };
    timer = setTimeout(() => void poll(), interval * 1000);
  })();
}

// ── Terminal summary modal ────────────────────────────────────────────────────

export function showTerminalModal(summary: RunSummaryResponse, host?: HTMLElement): void {
  const manual = summary.manual_stop === true;
  const f = (summary.failure || {}) as Record<string, unknown>;
  const cause = (f.cause || null) as Record<string, unknown> | null;
  const title = manual ? 'Migration stopped' : cause ? 'Model / provider problem' : 'Migration interrupted';
  const body = manual
    ? 'The migration was stopped by the user.'
    : cause
      ? 'The migration was aborted by a problem with the AI model or its provider, not by the migration itself.'
      : 'The migration stopped because the process could not continue. Contact the application administrator to resolve the issue and resume the migration.';
  const elapsed = (summary.elapsed_seconds as number) || 0;
  const elapsedStr = elapsed >= 60 ? `${Math.floor(elapsed / 60)}m ${elapsed % 60}s` : `${elapsed}s`;

  function row(label: string, value: unknown): string {
    if (!value && value !== 0) return '';
    return `<div class="tm-row"><span class="tm-label">${esc(label)}</span><span class="tm-value">${esc(String(value))}</span></div>`;
  }

  let rows = '';
  if (!manual) {
    rows += row('Status', summary.terminal_status || 'failed');
    rows += row('Module', summary.module);
    rows += row('Submodule', summary.submodule);
    if (f.phase) rows += row('Phase', f.agent && f.agent !== f.phase ? `${f.phase} / ${f.agent}` : f.phase);
    if (cause) {
      rows += row('Cause', cause.title);
      rows += row('Detail', cause.detail);
      rows += row('Model', cause.model);
      if (cause.http_status) rows += row('HTTP status', cause.http_status);
      rows += row('What to do', cause.hint);
      rows += row('Evidence', cause.evidence_file);
    } else if (f.message) rows += row('Error', String(f.message).slice(0, 200));
    rows += row('Log', f.log_path || summary.log_path);
  } else {
    rows += row('Module', summary.module);
    rows += row('Submodule', summary.submodule);
    rows += row('Elapsed', elapsedStr);
    rows += row('Log', summary.log_path || summary.run_id || '-');
  }
  const steps = summary.steps as Array<{ name?: string; status?: string }> | undefined;
  if (Array.isArray(steps) && steps.length) {
    rows += row('Steps', steps.map(s => `${s.name || ''}: ${s.status || ''}`).join('\n'));
  }

  const id = 'terminalAlertModal';
  const existing = document.getElementById(id);
  if (existing) existing.remove();

  const overlay = document.createElement('div');
  overlay.id = id;
  overlay.className = 'tm-overlay';
  overlay.innerHTML = `<div class="tm-dialog" role="dialog" aria-modal="true"><div class="tm-title">${esc(title)}</div><div class="tm-body">${esc(body)}</div>${rows ? `<div class="tm-details">${rows}</div>` : ''}<div class="tm-btns"><button class="btn btn-danger" id="tmClose">Close</button></div></div>`;
  mountOverlay(overlay, host);

  function closeModal(): void { overlay.remove(); }
  (document.getElementById('tmClose') as HTMLButtonElement).addEventListener('click', closeModal);
  overlay.addEventListener('click', e => { if (e.target === overlay) closeModal(); });
}

export async function fetchAndShowTerminalModal(runId: string | undefined, host?: HTMLElement): Promise<boolean> {
  try {
    const summary = await fetchRunSummary(runId);
    if (summary && summary.available) { showTerminalModal(summary, host); return true; }
  } catch (_e) { /* non-critical */ }
  return false;
}

/** Confirmation dialog before deleting another project's data. Resolves true on Confirm. */
export function confirmProjectReset(existing: ProjectExisting, host?: HTMLElement): Promise<boolean> {
  return new Promise(resolve => {
    document.getElementById('projectResetModal')?.remove();
    const who = existing.name || existing.slug || 'the previous project';
    const list = existing.items.map(i => `<li>${esc(i)}</li>`).join('');
    const overlay = document.createElement('div');
    overlay.id = 'projectResetModal';
    overlay.className = 'tm-overlay';
    overlay.innerHTML = `<div class="tm-dialog" role="dialog" aria-modal="true">
      <div class="tm-title">Existing project data will be deleted</div>
      <div class="tm-body">The data of <b>${esc(who)}</b> must be deleted before starting another project. This cannot be undone. Stacks created with the Stack builder are kept.</div>
      ${list ? `<ul class="tm-details">${list}</ul>` : ''}
      <div class="tm-btns"><button class="btn" id="prCancel">Cancel</button><button class="btn btn-danger" id="prConfirm">Confirm</button></div></div>`;
    mountOverlay(overlay, host);
    const done = (value: boolean): void => { overlay.remove(); resolve(value); };
    overlay.querySelector('#prConfirm')?.addEventListener('click', () => done(true));
    overlay.querySelector('#prCancel')?.addEventListener('click', () => done(false));
    overlay.addEventListener('click', e => { if (e.target === overlay) done(false); });
  });
}
