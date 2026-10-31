const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const ts = require('typescript');

function element(value = '') {
  return {
    value, disabled: false, textContent: '', className: '', style: {}, dataset: {}, title: '', hidden: false,
    classList: { add() {}, remove() {}, toggle() {} },
    events: new Map(),
    addEventListener(name, listener) { this.events.set(name, listener); },
    click() { this.clicked = true; },
    options: [], focused: false, removed: false,
    attributes: {},
    setAttribute(name, value) { this.attributes[name] = value; },
    focus() { this.focused = true; },
    scrollIntoView(options) { this.scrolled = options; },
    remove() { this.removed = true; },
    insertAdjacentHTML(_where, html) { this.html = (this.html || '') + html; },
    set innerHTML(html) {
      this.html = html;
      this.options = [...html.matchAll(/<option value="([^"]*)"/g)].map(match => ({ value: match[1] }));
    },
    get innerHTML() { return this.html || ''; },
  };
}

function load(name, names, api = {}, elements = {}, dependencies = {}) {
  let source = readFileSync(join(__dirname, '../src', name + '.ts'), 'utf8');
  if (name === 'main') source = source.split('// ── Init ')[0];
  source += `\nexports.testHooks = {${names.join(',')}};`;
  const timers = new Map();
  const documentEvents = new Map();
  const downloads = [];
  let next = 0;
  const storage = new Map();
  const context = {
    exports: {}, console, Date, Promise, TextEncoder, btoa, Blob, downloads,
    CSS: { escape: value => value },
    URL: {
      createObjectURL(blob) { downloads.push(blob); return 'blob:skill-prompt'; },
      revokeObjectURL(url) { downloads.revoked = url; },
    },
    require: path => path === './api' ? api : path === './render'
      ? {
        esc: String, $: id => elements[id], cleanStatus: s => String(s || '').toLowerCase(),
        loaderHtml: label => `<div class="sem-loader"><svg class="dl-car"></svg>${label}</div>`,
        setOptions(select, items, value) {
          const previous = select.value || value || '';
          select.options = items;
          select.value = items.some(item => item.value === previous) ? previous : items[0]?.value || '';
        },
      } : dependencies[path] || {},
    document: {
      events: documentEvents,
      addEventListener(name, listener) { documentEvents.set(name, listener); },
      getElementById: id => elements[id] || null,
      createElement: () => element(),
      body: {
        classList: { add() {}, remove() {} },
        appendChild(child) { elements[child.id] = child; elements.lastDownloadLink = child; this.lastOverlay = child; },
      },
    },
    window: { dispatchEvent() {}, __MG_CONFIG__: { authCooldownSec: 90 } },
    CustomEvent: class {},
    confirm: () => true,
    localStorage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) },
    setTimeout: (fn, delay) => { fn.delay = delay; timers.set(++next, fn); return next; },
    clearTimeout: id => timers.delete(id),
    setInterval: fn => { timers.set(++next, fn); return next; },
    clearInterval: id => timers.delete(id),
  };
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText;
  vm.runInNewContext(code, context);
  return { ...context.exports.testHooks, context, timers, storage };
}

async function stackBuilderPage(api = {}) {
  const ids = [
    'sbStack', 'sbNewStack', 'sbCreate', 'sbSkillStage', 'sbDraftNote', 'sbExisting', 'sbDelete', 'sbName', 'sbDescription', 'sbSkill', 'sbCreation', 'sbEditNote',
    'sbRequestLabel', 'sbContentLabel',
    'sbRequest', 'sbContent', 'sbPrompt', 'sbGenerate', 'sbPromptPanel', 'sbPromptText',
    'sbCopy', 'sbDownloadPrompt', 'sbValidate', 'sbSave', 'sbResult',
  ];
  const elements = Object.fromEntries(ids.map(id => [id, element()]));
  let html = '';
  const host = {
    isConnected: true,
    set innerHTML(value) { html = value; },
    querySelector: selector => elements[selector.replace(/^#/, '')] || null,
    querySelectorAll: selector => selector === 'button'
      ? ['sbCreate', 'sbDelete', 'sbPrompt', 'sbGenerate', 'sbCopy', 'sbDownloadPrompt', 'sbValidate', 'sbSave'].map(id => elements[id]) : [],
  };
  const hooks = load('product', ['renderStackBuilder'], {
    fetchStackSchema: async () => ({ stacks: { java_react: 'java-spring' }, draft_stacks: {} }),
    fetchSkillCatalog: async () => ({ skills: [{ id: 'existing-policy', title: 'Existing Policy', content: 'version: 1' }] }),
    ApiError: class ApiError extends Error {
      constructor(message, status, body) { super(message); this.status = status; this.body = body; }
    },
    ...api,
  }, elements, { './router': { routeToken: () => 1, isCurrentRoute: () => true } });
  await hooks.renderStackBuilder(host);
  return { elements, html, hooks };
}

const flush = () => new Promise(setImmediate);

test('Create Skill starts with stack selection and excludes ZIP', async () => {
  const { html, elements } = await stackBuilderPage();
  assert.ok(html.indexOf('id="sbResult"') < html.indexOf('id="sbStack"'));
  assert.match(html, /id="sbStack"/);
  assert.match(html, /id="sbName"/);
  assert.match(html, /migration behavior and quality/);
  assert.match(html, /id="sbContent"/);
  assert.match(html, /data-manual-loading/);
  assert.match(html, /id="sbCreation" class="sb-form sb-creation"/);
  assert.match(html, /id="sbRequest"[^]*?<div class="cta-row sb-request-actions">[^]*?id="sbPrompt"[^]*?id="sbGenerate"[^]*?<\/div><\/div>/);
  assert.ok(html.indexOf('id="sbPromptPanel"') < html.indexOf('id="sbEditNote"'));
  assert.match(html, /class="cta-row sb-form-actions" role="group" aria-label="Skill actions"/);
  const css = readFileSync(join(__dirname, '../src/dashboard.css'), 'utf8');
  assert.match(css, /\.sb-creation \{[^}]*border: 1px solid var\(--border2\)/);
  assert.match(css, /\.sb-form-actions \{[^}]*border-top: 1px solid var\(--border2\)/);
  assert.doesNotMatch(html, /dedicated Skill Creator agent, configured in <a href="#\/agents">Agents<\/a>/);
  assert.doesNotMatch(html, /ZIP|type="file"/);
  assert.equal(elements.sbSkillStage.hidden, true);
  assert.equal(elements.sbCreate.disabled, true);
});

test('A new stack must be saved as a draft before its skill editor becomes available', async () => {
  let created = false;
  const { elements } = await stackBuilderPage({
    fetchStackSchema: async () => ({ stacks: { java_react: 'java-spring' },
      draft_stacks: created ? { python_fastapi: { name: 'Python FastAPI', description: 'Python backend API with FastAPI' } } : {} }),
    createStackDraft: async (name, description) => {
      assert.equal(name, 'Python FastAPI');
      assert.equal(description, 'Python backend API with FastAPI');
      created = true;
      return { status: 'draft', stack_id: 'python_fastapi', name };
    },
    fetchSkillCatalog: async () => { throw new Error('Drafts have no skill catalog'); },
  });
  elements.sbName.value = 'Python FastAPI';
  elements.sbName.events.get('input')();
  assert.equal(elements.sbCreate.disabled, true);
  assert.equal(elements.sbSkillStage.hidden, true);
  elements.sbDescription.value = 'Python backend API with FastAPI';
  elements.sbDescription.events.get('input')();
  assert.equal(elements.sbCreate.disabled, false);
  elements.sbCreate.events.get('click')();
  await flush();
  assert.equal(elements.sbStack.value, 'python_fastapi');
  assert.match(elements.sbStack.innerHTML, /Python FastAPI \(draft\)/);
  assert.equal(elements.sbNewStack.hidden, true);
  assert.equal(elements.sbSkillStage.hidden, false);
  assert.equal(elements.sbDraftNote.hidden, false);
  assert.equal(elements.sbExisting.hidden, true);
  assert.equal(elements.sbRequestLabel.textContent, 'Describe the stack definition skill');
  assert.equal(elements.sbCreate.disabled, true);
});

test('A saved draft can be reselected without exposing an incomplete stack as active', async () => {
  const { elements } = await stackBuilderPage({
    fetchStackSchema: async () => ({ stacks: { java_react: 'java-spring' },
      draft_stacks: { python_fastapi: { name: 'Python FastAPI', description: 'Python backend API with FastAPI' } } }),
    fetchSkillCatalog: async () => { throw new Error('Drafts have no skill catalog'); },
  });
  elements.sbStack.value = 'python_fastapi';
  elements.sbStack.events.get('change')();
  await flush();
  assert.equal(elements.sbSkillStage.hidden, false);
  assert.equal(elements.sbDraftNote.hidden, false);
  assert.equal(elements.sbExisting.hidden, true);
  assert.equal(elements.sbRequestLabel.textContent, 'Describe the stack definition skill');
  assert.equal(elements.sbStack.disabled, false);
});

test('Selecting an existing stack loads skills for editing', async () => {
  const { elements, html } = await stackBuilderPage();
  elements.sbRequest.value = 'Description for another stack';
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  assert.equal(elements.sbRequest.value, '');
  assert.equal(elements.sbNewStack.hidden, true);
  assert.equal(elements.sbExisting.hidden, false);
  assert.equal(elements.sbSkillStage.hidden, false);
  assert.equal(elements.sbDraftNote.hidden, true);
  assert.match(readFileSync(join(__dirname, '../src/dashboard.css'), 'utf8'),
    /\.sb-form \[hidden\] \{ display: none; \}/);
  assert.match(elements.sbSkill.innerHTML, /Existing Policy/);
  assert.equal(elements.sbResult.className, 'sb-feedback sb-feedback--success');
  assert.doesNotMatch(elements.sbResult.innerHTML, /dl-car/);
  elements.sbSkill.value = 'existing-policy';
  elements.sbSkill.events.get('change')();
  assert.equal(elements.sbContent.value, 'version: 1');
  assert.equal(elements.sbCreation.hidden, true);
  assert.equal(elements.sbEditNote.hidden, true);
  assert.equal(elements.sbDelete.hidden, false);
  assert.doesNotMatch(html, /Every change must pass validation before it can be saved/);
  elements.sbSkill.value = '';
  elements.sbSkill.events.get('change')();
  assert.equal(elements.sbCreation.hidden, false);
  assert.equal(elements.sbEditNote.hidden, true);
  assert.equal(elements.sbDelete.hidden, true);
});

test('Deleting a selected skill confirms, refreshes the catalog and leaves the stack selected', async () => {
  let deleted = false;
  const { elements, hooks } = await stackBuilderPage({
    fetchSkillCatalog: async () => ({ skills: deleted ? [] : [{
      id: 'existing-policy', title: 'Existing Policy', content: 'version: 1',
    }] }),
    deleteSkill: async (stack, skill) => {
      assert.equal(stack, 'java_react');
      assert.equal(skill, 'existing-policy');
      deleted = true;
      return { status: 'deleted' };
    },
  });
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbSkill.value = 'existing-policy';
  elements.sbSkill.events.get('change')();
  hooks.context.confirm = () => false;
  elements.sbDelete.events.get('click')();
  assert.equal(deleted, false);
  hooks.context.confirm = () => true;
  elements.sbDelete.events.get('click')();
  assert.equal(elements.sbResult.hidden, true);
  assert.equal(hooks.context.document.body.lastOverlay.className, 'action-loading');
  assert.match(hooks.context.document.body.lastOverlay.innerHTML, /Deleting skill.*dl-car|dl-car.*Deleting skill/);
  await flush();
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);
  assert.equal(deleted, true);
  assert.equal(elements.sbStack.value, 'java_react');
  assert.equal(elements.sbSkill.value, '');
  assert.doesNotMatch(elements.sbSkill.innerHTML, /Existing Policy/);
  assert.equal(elements.sbDelete.hidden, true);
  assert.equal(elements.sbSave.disabled, true);
  assert.match(elements.sbResult.innerHTML, /Deleted existing-policy/);
});

test('The stack definition remains editable but offers no delete action', async () => {
  const { elements, html } = await stackBuilderPage({
    fetchSkillCatalog: async () => ({ skills: [{
      id: 'stack-definition', title: 'Stack Definition', content: 'version: 1', is_definition: true,
    }] }),
  });
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbSkill.value = 'stack-definition';
  elements.sbSkill.events.get('change')();
  assert.equal(elements.sbDelete.hidden, true);
  assert.equal(elements.sbEditNote.hidden, false);
  assert.match(html, /The stack definition cannot be deleted/);
});

test('External prompt uses the description and pasted YAML requires validation before saving', async () => {
  const calls = [];
  const { elements, hooks } = await stackBuilderPage({
    skillPrompt: async input => { calls.push(['prompt', input]); return { prompt: 'Generate English skill YAML' }; },
    validateSkill: async (input, publish) => {
      calls.push(['validate', publish, input]);
      return { status: publish ? 'registered' : 'validated', stack_id: 'java_react',
        skill_id: 'new-policy', validation: { valid: true, errors: [], warnings: [] } };
    },
  });
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbRequest.value = 'Define typed routes';
  elements.sbPrompt.events.get('click')();
  assert.equal(hooks.context.document.body.lastOverlay.className, 'action-loading');
  assert.match(hooks.context.document.body.lastOverlay.innerHTML, /Preparing prompt/);
  await flush();
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);
  assert.equal(elements.sbPromptText.value, 'Generate English skill YAML');
  assert.equal(elements.sbPromptPanel.hidden, false);
  assert.equal(elements.sbGenerate.hidden, true);
  elements.sbContent.value = 'version: 1';
  assert.equal(elements.sbSave.disabled, true);
  elements.sbValidate.events.get('click')();
  await flush();
  assert.equal(elements.sbSave.disabled, false);
  elements.sbContent.value = 'changed';
  elements.sbContent.events.get('input')();
  assert.equal(elements.sbSave.disabled, true);
  assert.equal(calls.filter(([kind]) => kind === 'validate').length, 1);
});

test('Skill actions show the car while generating and remove it after completion', async () => {
  let resolve;
  const { elements, hooks } = await stackBuilderPage({
    generateSkill: () => new Promise(done => { resolve = done; }),
  });
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbGenerate.events.get('click')();
  assert.equal(elements.sbResult.hidden, true);
  assert.match(hooks.context.document.body.lastOverlay.innerHTML, /dl-car/);
  assert.equal(hooks.context.document.body.lastOverlay.className, 'action-loading');
  assert.equal(elements.sbGenerate.disabled, true);
  resolve({ content: 'version: 1\nid: spring-policy' });
  await flush();
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);
  assert.doesNotMatch(elements.sbResult.innerHTML, /dl-car/);
  assert.equal(elements.sbGenerate.disabled, false);
});

test('Prepared prompt downloads as Markdown for the chosen stack', async () => {
  const { elements, hooks, html } = await stackBuilderPage({
    skillPrompt: async () => ({ prompt: '# English skill prompt\nUse the existing stack.' }),
  });
  assert.match(html, /id="sbCopy"[^>]*>⧉<\/button><\/div>\s*<textarea id="sbPromptText"/);
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbRequest.value = 'Describe a Spring policy';
  elements.sbPrompt.events.get('click')();
  await flush();
  elements.sbDownloadPrompt.events.get('click')();
  assert.equal(elements.lastDownloadLink.download, 'java_react-skill-prompt.md');
  assert.equal(elements.lastDownloadLink.clicked, true);
  assert.equal(elements.lastDownloadLink.removed, true);
  assert.equal(hooks.context.downloads.revoked, 'blob:skill-prompt');
  assert.equal(await hooks.context.downloads[0].text(), '# English skill prompt\nUse the existing stack.\n');
});

test('A slow button request shows the car loader, but a quick request does not', async () => {
  const hooks = load('actionLoading', ['initActionLoading']);
  let resolve;
  hooks.context.window.fetch = () => new Promise(done => { resolve = done; });
  hooks.initActionLoading();
  const button = { disabled: false, textContent: 'Generate skill', getAttribute: () => null, closest: () => null };
  hooks.context.document.events.get('click')({ target: { closest: () => button } });
  const pending = hooks.context.window.fetch('/api/stack-builder/skill/generate');
  assert.equal(hooks.context.document.body.lastOverlay, undefined);
  const [timerId, tick] = [...hooks.timers.entries()][0];
  hooks.timers.delete(timerId);
  tick();
  assert.match(hooks.context.document.body.lastOverlay.innerHTML, /dl-car/);
  resolve({ ok: true });
  await pending;
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);

  hooks.context.document.events.get('click')({ target: { closest: () => button } });
  const quick = hooks.context.window.fetch('/api/stack-builder/skill/prompt');
  resolve({ ok: true });
  await quick;
  assert.equal(hooks.timers.size, 0);

  const manual = { ...button, closest: () => ({}) };
  hooks.context.document.events.get('click')({ target: { closest: () => manual } });
  const manualRequest = hooks.context.window.fetch('/api/stack-builder/skill/validate');
  resolve({ ok: true });
  await manualRequest;
  assert.equal(hooks.timers.size, 0);
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);
});

test('Validating a skill uses one blocking overlay without inline loading', async () => {
  let resolve;
  const { elements, hooks } = await stackBuilderPage({
    validateSkill: () => new Promise(done => { resolve = done; }),
  });
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbValidate.events.get('click')();
  assert.equal(elements.sbResult.hidden, true);
  assert.equal(hooks.context.document.body.lastOverlay.className, 'action-loading');
  assert.match(hooks.context.document.body.lastOverlay.innerHTML, /Validating skill/);
  assert.doesNotMatch(elements.sbResult.innerHTML, /sem-loader/);
  resolve({ status: 'validated', validation: { valid: true, errors: [], warnings: [] } });
  await flush();
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);
  assert.equal(elements.sbResult.hidden, false);
});

test('Generated skill is editable and passes through the same validation gate', async () => {
  const { elements } = await stackBuilderPage({
    generateSkill: async () => ({ content: 'version: 1\nid: new-policy' }),
    validateSkill: async () => ({ status: 'invalid', validation: { valid: false,
      errors: [{ code: 'core.duplicate', message: 'Overlaps common policy' }], warnings: [] } }),
  });
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbGenerate.events.get('click')();
  await flush();
  assert.match(elements.sbContent.value, /new-policy/);
  elements.sbValidate.events.get('click')();
  await flush();
  assert.match(elements.sbResult.innerHTML, /Overlaps common policy/);
  assert.equal(elements.sbSave.disabled, true);
});

test('Skill feedback at the top distinguishes warnings, success and errors', async () => {
  let validation = { valid: true, errors: [], warnings: [{ code: 'quality', message: 'Review the context.' }],
    semantic_summary: 'The candidate adds a distinct stack-specific requirement.' };
  const { elements } = await stackBuilderPage({
    validateSkill: async () => ({ status: 'validated', validation }),
  });
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbValidate.events.get('click')();
  await flush();
  assert.equal(elements.sbResult.className, 'sb-feedback sb-feedback--warning');
  assert.match(elements.sbResult.innerHTML, /Review the context/);
  assert.match(elements.sbResult.innerHTML, /distinct stack-specific requirement/);
  assert.equal(elements.sbResult.scrolled.block, 'start');
  validation = { valid: true, errors: [], warnings: [] };
  elements.sbValidate.events.get('click')();
  await flush();
  assert.equal(elements.sbResult.className, 'sb-feedback sb-feedback--success');
  validation = { valid: false, errors: [{ code: 'format', message: 'Invalid YAML.' }],
    warnings: [{ code: 'quality', message: 'Review the context.' }] };
  elements.sbValidate.events.get('click')();
  await flush();
  assert.equal(elements.sbResult.className, 'sb-feedback sb-feedback--error');
  assert.equal(elements.sbResult.attributes.role, 'alert');
  assert.match(elements.sbResult.innerHTML, /class="sb-warning-items"/);
  const css = readFileSync(join(__dirname, '../src/dashboard.css'), 'utf8');
  assert.match(css, /\.sb-feedback--warning[^}]*--sev-warn/);
  assert.match(css, /\.sb-feedback--success[^}]*--sev-ok/);
  assert.match(css, /\.sb-feedback--error[^}]*--sev-danger/);
});

test('Skill notices expire after ten seconds without hiding an in-progress action', async () => {
  let finishGeneration;
  const { elements, hooks, html } = await stackBuilderPage({
    validateSkill: async () => ({ status: 'validated', validation: { valid: true, errors: [], warnings: [] } }),
    generateSkill: () => new Promise(resolve => { finishGeneration = resolve; }),
  });
  elements.sbStack.value = 'java_react';
  elements.sbStack.events.get('change')();
  await flush();
  elements.sbValidate.events.get('click')();
  await flush();
  const [[oldTimer, oldExpiry]] = [...hooks.timers.entries()];
  assert.equal(oldExpiry.delay, 10_000);
  assert.equal(elements.sbResult.hidden, false);
  elements.sbGenerate.events.get('click')();
  assert.equal(hooks.timers.has(oldTimer), false);
  assert.equal([...hooks.timers.values()].filter(fn => fn.delay).length, 0);
  assert.equal(elements.sbResult.hidden, true);
  assert.match(hooks.context.document.body.lastOverlay.innerHTML, /dl-car/);
  finishGeneration({ content: 'version: 1' });
  await flush();
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);
  const [[timerId, expire]] = [...hooks.timers.entries()];
  assert.equal(expire.delay, 10_000);
  hooks.timers.delete(timerId);
  expire();
  assert.equal(elements.sbResult.hidden, true);
  assert.match(html, /Skills affect migration behavior and quality/);
});

test('Saving a stack and skill refreshes both selectors and keeps the saved skill selected', async () => {
  let savedContent = '';
  let draftCreated = false;
  let registered = false;
  const { elements, hooks } = await stackBuilderPage({
    fetchStackSchema: async () => ({ stacks: registered
      ? { java_react: 'java-spring', python_fastapi: 'python-fastapi' }
      : { java_react: 'java-spring' },
      draft_stacks: draftCreated && !registered
        ? { python_fastapi: { name: 'Python FastAPI', description: 'Python backend API with FastAPI' } } : {} }),
    createStackDraft: async () => {
      draftCreated = true;
      return { status: 'draft', stack_id: 'python_fastapi', name: 'Python FastAPI' };
    },
    fetchSkillCatalog: async () => ({ skills: [{ id: 'python-stack-definition',
      title: 'Python Stack Definition', content: savedContent }] }),
    validateSkill: async (draft, publish) => {
      if (publish) { registered = true; savedContent = draft.content; }
      return { status: publish ? 'registered' : 'validated', stack_id: 'python_fastapi',
        skill_id: 'python-stack-definition', validation: { valid: true, errors: [], warnings: [] } };
    },
  });
  elements.sbName.value = 'Python FastAPI';
  elements.sbDescription.value = 'Python backend API with FastAPI';
  elements.sbCreate.events.get('click')();
  assert.equal(hooks.context.document.body.lastOverlay.className, 'action-loading');
  assert.match(hooks.context.document.body.lastOverlay.innerHTML, /Creating stack/);
  await flush();
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);
  assert.equal(elements.sbSkillStage.hidden, false);
  elements.sbContent.value = 'version: 1\nid: python-stack-definition';
  elements.sbValidate.events.get('click')();
  await flush();
  elements.sbSave.events.get('click')();
  assert.equal(hooks.context.document.body.lastOverlay.className, 'action-loading');
  assert.match(hooks.context.document.body.lastOverlay.innerHTML, /Saving skill/);
  await flush();
  assert.equal(hooks.context.document.body.lastOverlay.removed, true);
  assert.match(elements.sbStack.innerHTML, /python_fastapi/);
  assert.equal(elements.sbStack.value, 'python_fastapi');
  assert.equal(elements.sbDraftNote.hidden, true);
  assert.match(elements.sbSkill.innerHTML, /Python Stack Definition/);
  assert.equal(elements.sbSkill.value, 'python-stack-definition');
  assert.equal(elements.sbContent.value, savedContent);
  assert.equal(elements.sbCreation.hidden, true);
  assert.equal(elements.sbSave.disabled, true);

  elements.sbContent.value = 'version: 2\nid: python-stack-definition';
  elements.sbContent.events.get('input')();
  elements.sbValidate.events.get('click')();
  await flush();
  elements.sbSave.events.get('click')();
  await flush();
  assert.equal(elements.sbSkill.value, 'python-stack-definition');
  assert.equal(elements.sbContent.value, 'version: 2\nid: python-stack-definition');
});

test('Create Skill cannot describe a static validation as runtime certification', () => {
  const hooks = load('product', ['stackResultHtml']);
  const html = hooks.stackResultHtml({
    status: 'registered', validation: { valid: true, errors: [], warnings: [] },
  });
  assert.match(html, /Static checks passed/);
  assert.match(html, /Build, tests and runtime are not verified/);
  assert.doesNotMatch(html, /fully validated/);
});

test('History distinguishes partial steps from an actively running migration', () => {
  const { stateBadge } = load('pages', ['stateBadge']);
  assert.match(stateBadge('in_progress'), /Partially completed/);
  assert.doesNotMatch(stateBadge('in_progress'), /In progress/);
  assert.match(stateBadge('running'), /Running/);
  assert.match(stateBadge('stopped'), /Stopped/);
});

test('Page subtitles do not leave empty space when the copy is redundant', () => {
  const elements = { pageTitle: element(), pageSubtitle: element() };
  const { setHeader } = load('router', ['setHeader'], {}, elements);
  setHeader({ title: 'History', subtitle: '' });
  assert.equal(elements.pageSubtitle.hidden, true);
  setHeader({ title: 'Code analysis', subtitle: 'Explains the source analysis.' });
  assert.equal(elements.pageSubtitle.hidden, false);
  assert.equal(elements.pageSubtitle.textContent, 'Explains the source analysis.');
});

test('Overview omits repetitive caption but retains instructions for a paused migration', async () => {
  const { renderOverview } = load('pages', ['renderOverview'], {
    fetchRunSummary: async () => ({ available: false }),
    fetchTraceability: async () => ({ archives: [] }),
  }, {}, { './lifecycle': { PHASES: {
    none: { headline: 'No active migration', hint: 'Start a new migration to begin configuring your project.' },
    paused: { headline: 'Migration paused', hint: 'Resume to continue with the next submodule.' },
  } } });
  const host = { innerHTML: '' };
  await renderOverview(host, { phase: 'none', run: {}, started: false }, { actions: [] });
  assert.doesNotMatch(host.innerHTML, /hero-hint/);
  await renderOverview(host, { phase: 'paused', run: {}, started: true }, { actions: [] });
  assert.match(host.innerHTML, /hero-hint.*Resume to continue/);
});

test('Setup only shows required steps', async () => {
  const { STEPS, isStep, classifyStartError } = load('wizard', ['STEPS', 'isStep', 'classifyStartError']);
  assert.deepEqual(Array.from(STEPS, step => step.id), ['source', 'project', 'agents', 'review', 'validate', 'start']);
  assert.equal(isStep('artefacts'), false);
  assert.equal(isStep('target'), false);
  assert.equal(classifyStartError('target stack is invalid').step, 'project');
  const { summaryGroups } = load('pages', ['summaryGroups']);
  const groups = summaryGroups({ active_app: 'saved-profile' },
    { target_stack: { active: 'java_react', available: ['java_react'] } });
  assert.equal(groups.some(group => group.title === 'Artefacts storage'), false);
  assert.equal(groups.some(group => group.title === 'Target'), false);
  assert.deepEqual(Array.from(groups.find(group => group.title === 'Project').rows, row => row[0]),
    ['Name', 'Slug', 'Stack', 'Output repository']);

  const ids = ['pfProjName', 'pfProjSlug', 'pfProjRepo', 'pfProjSaveBtn', 'pfProjStatus', 'pfSaveCtxBtn'];
  const elements = Object.fromEntries(ids.map(id => [id, element()]));
  elements.pfProjName.value = 'Demo';
  elements.pfProjSlug.value = 'demo';
  elements.pfProjRepo.value = 'git@example.org:org/demo.git';
  let saved;
  const { pfSaveProjectSetup } = load('modals', ['pfSaveProjectSetup'], {
    postProjectSetup: async body => {
      saved = body;
      return { ok: true, changed: ['name'], start_allowed: true };
    },
  }, elements);
  assert.equal(await pfSaveProjectSetup(), true);
  assert.equal(Object.hasOwn(saved, 's3_bucket'), false);
  assert.equal(Object.hasOwn(saved, 's3_region'), false);
  assert.equal(Object.hasOwn(saved, 'active_app'), false);
});

test('Project reloads only name and slug when requested', async () => {
  const ids = ['pfProjName', 'pfProjSlug', 'pfProjRepo', 'pfProjReloadBtn', 'pfProjStatus'];
  const elements = Object.fromEntries(ids.map(id => [id, element()]));
  elements.pfProjName.value = 'Draft name';
  elements.pfProjSlug.value = 'draft-slug';
  elements.pfProjRepo.value = 'git@example.org:org/draft.git';
  let resolveLoad;
  const { pfReloadProjectIdentity } = load('modals', ['pfReloadProjectIdentity'], {
    fetchProjectSetup: () => new Promise(resolve => { resolveLoad = resolve; }),
  }, elements);
  const pending = pfReloadProjectIdentity();
  assert.equal(elements.pfProjName.value, 'Draft name');
  assert.equal(elements.pfProjReloadBtn.disabled, true);
  resolveLoad({ ok: true, name: 'Saved name', slug: 'saved-slug' });
  await pending;
  assert.equal(elements.pfProjName.value, 'Saved name');
  assert.equal(elements.pfProjSlug.value, 'saved-slug');
  assert.equal(elements.pfProjRepo.value, 'git@example.org:org/draft.git');
  assert.equal(elements.pfProjReloadBtn.disabled, false);
});

test('Project stack loads saved selection and rolls back a rejected change', async () => {
  const ids = ['pfProjStack', 'pfProjSaveBtn', 'pfStackStatus'];
  const elements = Object.fromEntries(ids.map(id => [id, element()]));
  const { pfLoadProjectStack, pfChangeStack } = load('modals', ['pfLoadProjectStack', 'pfChangeStack'], {
    fetchConfig: async () => ({ ok: true, target_stack: {
      active: 'java_react', options: [{ id: 'java_react', label: 'Java React' }, { id: 'python', label: 'Python' }],
    } }),
  }, elements);
  await pfLoadProjectStack();
  assert.equal(elements.pfProjStack.value, 'java_react');
  assert.equal(elements.pfProjStack.disabled, false);
  elements.pfProjStack.value = 'python';
  pfChangeStack(async () => false);
  await flush();
  assert.equal(elements.pfProjStack.value, 'java_react');
  assert.match(elements.pfStackStatus.textContent, /rejected/);
});

test('Project waits for the selected stack to save and keeps locked projects read-only', async () => {
  const ids = ['pfProjName', 'pfProjSlug', 'pfProjRepo', 'pfProjStack', 'pfProjSaveBtn', 'pfProjStatus', 'pfStackStatus'];
  const elements = Object.fromEntries(ids.map(id => [id, element()]));
  elements.pfProjName.value = 'Demo';
  elements.pfProjSlug.value = 'demo';
  const saves = [];
  const hooks = load('modals', ['pfLoadProjectStack', 'pfChangeStack', 'pfSaveProjectSetup', 'pfApplyLock'], {
    fetchConfig: async () => ({ ok: true, target_stack: { active: 'java', options: [
      { id: 'java', label: 'Java' }, { id: 'python', label: 'Python' },
    ] } }),
    postProjectSetup: async body => { saves.push(body); return { ok: true, changed: [], start_allowed: true }; },
  }, elements);
  await hooks.pfLoadProjectStack();
  elements.pfProjStack.value = 'python';
  let resolveSave;
  hooks.pfChangeStack(() => new Promise(resolve => { resolveSave = resolve; }));
  const pending = hooks.pfSaveProjectSetup();
  assert.equal(saves.length, 0);
  resolveSave(true);
  await pending;
  assert.equal(saves.length, 1);
  assert.equal(elements.pfProjStack.dataset.saved, 'python');
  hooks.pfApplyLock(true);
  await hooks.pfLoadProjectStack();
  assert.equal(elements.pfProjStack.disabled, true);
});

test('Project shows stack and manual reload without application profile or frontend style', () => {
  const ids = ['pfClose', 'pfListBranchesBtn', 'pfCloneBtn', 'pfRunIntakeBtn', 'pfSaveCtxBtn',
    'pfProjSaveBtn', 'pfProjReloadBtn', 'pfProjStack', 'pfAgentsStackBtn', 'pfGitUrl', 'pfGitBranchSelect'];
  const elements = Object.fromEntries(ids.map(id => [id, element()]));
  const { openPreflightModal } = load('modals', ['openPreflightModal'], {
    fetchProjectSetup: async () => ({ ok: true, name: '', slug: '', repository: '' }),
    fetchPreflightStatus: async () => ({ ok: false, error: 'unavailable' }),
    fetchConfig: async () => ({ ok: true, target_stack: { active: '', available: [] } }),
  }, elements);
  const host = { replaceChildren(overlay) { this.overlay = overlay; } };
  openPreflightModal('', async () => true, false, undefined, host, async () => true);
  assert.match(host.overlay.innerHTML, /id="pfProjStack"/);
  assert.match(host.overlay.innerHTML, /id="pfProjReloadBtn"/);
  assert.doesNotMatch(host.overlay.innerHTML, /App profile|id="pfActiveApp"|Frontend Style/);
  assert.equal(typeof elements.pfProjStack.events.get('change'), 'function');
});

test('Agents offer only GitHub Copilot models, preserving legacy selections until switched', async () => {
  const elements = { asClose: element(), asSaveStatus: element() };
  const providerSelect = element();
  providerSelect.dataset = { agentProvider: 'analyst' };
  const modelSelect = element();
  modelSelect.dataset = { agent: 'analyst' };
  const status = element();
  const overlay = element();
  overlay.querySelector = selector => {
    if (selector === 'select[data-agent-provider="analyst"]') return providerSelect;
    if (selector === 'select[data-agent="analyst"]') return modelSelect;
    if (selector === '[data-provider-status="copilot"]') return status;
    if (selector === '#asSaveStatus') return elements.asSaveStatus;
    return null;
  };
  overlay.querySelectorAll = selector => {
    if (selector === 'select[data-agent]') return [modelSelect];
    if (selector === 'select[data-agent-provider]') return [providerSelect];
    if (selector === 'select') return [providerSelect, modelSelect];
    return [];
  };
  const modelsRequested = [];
  const saves = [];
  const hooks = load('modals', ['openAgentsStackModal'], {
    fetchAgentModels: async () => ({ ok: true, models: {} }),
    fetchAgentRunners: async () => ({ ok: true, runners: {} }),
    fetchLlmProviders: async () => ({ providers: [{ provider: 'retired', ready: true },
      { provider: 'copilot', ready: true, label: 'GitHub Copilot' }] }),
    fetchProviderModels: async provider => {
      modelsRequested.push(provider);
      return { models: [{ id: 'copilot-model' }] };
    },
  }, elements);
  hooks.context.document.createElement = () => overlay;
  const config = { agents: [{ name: 'analyst', label: 'Analyst', runner: 'copilot',
    provider: 'retired', model: 'legacy-model' }], providers: { retired: { ready: true, models: ['legacy-model'] },
      copilot: { ready: true, models: ['copilot-model'] } }, target_stack: { active: '', available: [] } };
  await hooks.openAgentsStackModal(config, async () => {}, async (name, runner) => saves.push([name, runner]),
    async (name, provider, model) => saves.push([name, provider, model]));
  await flush();
  assert.match(overlay.innerHTML, /GitHub Copilot/);
  assert.doesNotMatch(overlay.innerHTML, /data-provider-refresh="retired"/);
  assert.match(providerSelect.innerHTML, /value="retired" selected disabled/);
  assert.match(providerSelect.innerHTML, /value="copilot"/);
  assert.deepEqual(modelsRequested, []);
  providerSelect.value = 'copilot';
  providerSelect.events.get('change')();
  await flush();
  assert.deepEqual(saves, [['analyst', 'copilot', 'copilot-model']]);
});

test('stack ZIP upload and download use authenticated binary API requests', async () => {
  const hooks = load('api', ['uploadStackPackage', 'downloadStackPackage']);
  hooks.context.window.__MG_CONFIG__.authEnabled = true;
  hooks.storage.set('mg.jwt', 'test-token');
  const requests = [];
  const blob = { size: 42 };
  hooks.context.fetch = async (path, options) => {
    requests.push({ path, options });
    return { ok: true, status: 200, json: async () => ({ status: 'validated' }), blob: async () => blob };
  };
  const file = { name: 'stack.zip', size: 42 };
  await hooks.uploadStackPackage(file, false);
  assert.equal(requests[0].options.body, file);
  assert.equal(requests[0].options.headers['Content-Type'], 'application/zip');
  assert.match(requests[0].options.headers.Authorization, /Bearer test-token/);
  const link = element();
  hooks.context.document.createElement = () => link;
  let revoked;
  hooks.context.URL = { createObjectURL: value => { assert.equal(value, blob); return 'blob:stack'; }, revokeObjectURL: value => { revoked = value; } };
  await hooks.downloadStackPackage('python_fastapi');
  assert.match(requests[1].path, /python_fastapi\/download/);
  assert.equal(link.download, 'python_fastapi.zip');
  assert.equal(link.clicked, true);
  assert.equal(link.removed, true);
  [...hooks.timers.values()].forEach(callback => callback());
  assert.equal(revoked, 'blob:stack');
});

function setupElements() {
  return Object.fromEntries([
    'preflightModal', 'pfGitUrl', 'pfGitStatus', 'pfOpStatus', 'pfListBranchesBtn',
    'pfGitBranchSelect', 'pfSaveCtxBtn', 'pfCloneBtn', 'pfRunIntakeBtn',
  ].map(id => [id, element(id === 'pfGitUrl' ? 'git@example.org:team/repo.git' : '')]));
}

test('SSH listing shows progress beside the URL and does not duplicate requests', async () => {
  const elements = setupElements();
  let complete;
  let calls = 0;
  const hooks = load('modals', ['pfListBranches', 'pfSetBusy'], {
    fetchPreflightBranches: () => { calls++; return new Promise(resolve => { complete = resolve; }); },
  }, elements);
  const request = hooks.pfListBranches();
  assert.match(elements.pfGitStatus.textContent, /Connecting/);
  assert.equal(elements.pfListBranchesBtn.disabled, true);
  hooks.pfSetBusy(false);
  assert.equal(elements.pfListBranchesBtn.disabled, true);
  await hooks.pfListBranches();
  assert.equal(calls, 1);
  complete({ ok: true, branches: ['develop', 'feature/example'] });
  await request;
  assert.match(elements.pfGitStatus.textContent, /2 branch/);
  assert.equal(elements.pfGitBranchSelect.options.length, 3);
  assert.equal(elements.pfGitBranchSelect.disabled, false);
});

test('SSH errors remain visible even when operation polling renders idle', async () => {
  const elements = setupElements();
  const hooks = load('modals', ['pfListBranches', 'pfRenderOpStatus'], {
    fetchPreflightBranches: async () => { throw new Error('SSH authentication failed'); },
  }, elements);
  await hooks.pfListBranches();
  hooks.pfRenderOpStatus(elements.pfOpStatus, { status: 'idle' });
  assert.match(elements.pfGitStatus.textContent, /SSH authentication failed/);
  assert.doesNotMatch(elements.pfGitStatus.textContent, /host keys/);
  assert.equal(elements.pfGitBranchSelect.disabled, true);
  assert.equal(elements.pfListBranchesBtn.disabled, false);
});

test('network failures do not suggest changing SSH keys', async () => {
  const elements = setupElements();
  const hooks = load('modals', ['pfListBranches'], {
    fetchPreflightBranches: async () => { throw new TypeError('Failed to fetch'); },
  }, elements);
  await hooks.pfListBranches();
  assert.match(elements.pfGitStatus.textContent, /Cannot reach the dashboard server/);
  assert.doesNotMatch(elements.pfGitStatus.textContent, /SSH|host keys/);
});

test('empty repository has explicit feedback instead of a success-shaped selector', async () => {
  const elements = setupElements();
  const hooks = load('modals', ['pfListBranches'], {
    fetchPreflightBranches: async () => ({ ok: true, branches: [] }),
  }, elements);
  await hooks.pfListBranches();
  assert.match(elements.pfGitStatus.textContent, /no branches/);
  assert.equal(elements.pfGitBranchSelect.disabled, true);
});

test('changing the URL discards an old branch-list response', async () => {
  const elements = setupElements();
  let complete;
  const hooks = load('modals', ['pfListBranches'], {
    fetchPreflightBranches: () => new Promise(resolve => { complete = resolve; }),
  }, elements);
  const pending = hooks.pfListBranches();
  elements.pfGitUrl.value = 'git@example.org:other/repo.git';
  complete({ ok: true, branches: ['wrong-repository'] });
  await pending;
  assert.doesNotMatch(elements.pfGitBranchSelect.innerHTML, /wrong-repository/);
});

test('clone requires a branch instead of silently falling back to main', async () => {
  const elements = setupElements();
  const hooks = load('modals', ['pfCloneGit'], {
    postPreflightCloneGit: () => assert.fail('must not clone'),
  }, elements);
  await hooks.pfCloneGit();
  assert.match(elements.pfGitStatus.textContent, /select one/);
});

test('source persistence failure is reported next to the source fields', async () => {
  const elements = setupElements();
  const hooks = load('modals', ['pfPersistSourceRepo'], {
    postSourceRepo: async () => ({ ok: false, error: 'Workspace read-only' }),
  }, elements);
  await hooks.pfPersistSourceRepo();
  assert.match(elements.pfGitStatus.textContent, /not saved.*Workspace read-only/);
});

test('operation polling runs one request at a time and cancellation ignores stale results', async () => {
  const elements = setupElements();
  let complete;
  const hooks = load('modals', ['pfStartOpPoll', 'pfStopOpPoll'], {
    fetchPreflightOpStatus: () => new Promise(resolve => { complete = resolve; }),
  }, elements);
  hooks.pfStartOpPoll();
  assert.equal(hooks.timers.size, 1);
  const [id, tick] = [...hooks.timers][0];
  hooks.timers.delete(id);
  const pending = tick();
  assert.equal(hooks.timers.size, 0);
  hooks.pfStopOpPoll();
  complete({ status: 'error', error: 'stale response' });
  await pending;
  assert.equal(hooks.timers.size, 0);
  assert.doesNotMatch(elements.pfOpStatus.textContent, /stale response/);
});

test('idle Setup keeps refreshing documentation without overlapping requests', async () => {
  const elements = setupElements();
  elements.pfStatusBox = element();
  let calls = 0;
  const hooks = load('modals', ['pfStartOpPoll', 'pfStopOpPoll'], {
    fetchPreflightOpStatus: async () => ({ status: 'idle' }),
    fetchPreflightStatus: async () => {
      calls++;
      return { ok: false, error: `inventory ${calls}` };
    },
  }, elements);
  hooks.pfStartOpPoll();
  for (let count = 1; count <= 2; count++) {
    const [id, tick] = [...hooks.timers][0];
    hooks.timers.delete(id);
    await tick();
    assert.equal(calls, count);
    assert.equal(hooks.timers.size, 1);
  }
  hooks.pfStopOpPoll();
});

test('documentation validation immediately shows blocking activity through ordering', async () => {
  const elements = setupElements();
  const hooks = load('modals', ['pfRunIntake', 'pf'], {
    postPreflightRunIntake: async () => ({ ok: true, queued: true }),
  }, elements);
  await hooks.pfRunIntake(true);
  assert.equal(hooks.pf.busy, true);
  assert.equal(elements.pfSaveCtxBtn.disabled, true);
  assert.match(elements.pfBlockingOverlay.innerHTML, /Validating documentation and ordering modules/);
  assert.match(elements.pfBlockingOverlay.innerHTML, /Start is disabled until completion/);
  assert.equal(elements.pfBlockingOverlay.attributes['aria-busy'], 'true');
});

test('module refresh detects changed scope while preserving existing selections', async () => {
  const elements = {
    moduleSelect: element(), submoduleSelect: element(),
  };
  let items = [{ title: 'Billing', submodules: [{ title: 'Invoices' }] }];
  const hooks = load('main', ['loadModules', 'state'], {
    fetchModules: async () => ({ items }),
    fetchStartTarget: async () => ({ ok: true }),
  }, elements);
  await hooks.loadModules();
  elements.moduleSelect.value = 'Billing';
  elements.submoduleSelect.value = 'Invoices';
  items = [...items, { title: 'Customers', submodules: [{ title: 'Accounts' }] }];
  await hooks.loadModules();
  assert.equal(hooks.state.modules.length, 2);
  assert.equal(elements.moduleSelect.value, 'Billing');
  assert.equal(elements.submoduleSelect.value, 'Invoices');
  items = [];
  await hooks.loadModules();
  assert.equal(hooks.state.modules.length, 0);
  assert.equal(elements.moduleSelect.value, '');
});

test('failed Start keeps Setup open and reports the failure', async () => {
  const elements = setupElements();
  const hooks = load('modals', ['pfSaveContext'], {
    postPreflightSaveContext: async () => ({ ok: true }),
    fetchProjectSetup: async () => ({ start_allowed: false }),
  }, elements);
  await hooks.pfSaveContext(async () => false);
  assert.equal(elements.preflightModal.removed, false);
  assert.match(elements.pfOpStatus.textContent, /could not start/);
  assert.equal(elements.pfSaveCtxBtn.disabled, true);
});

for (const [status, error, message] of [
  [401, 'expired_code', /expired/], [429, '', /Too many attempts/], [404, '', /No pending code/],
]) {
  test(`OTP ${status} feedback is shown in the visible email step`, async () => {
    const elements = Object.fromEntries([
      'authVerifyBtn', 'authCodeError', 'authStep1', 'authStep2', 'authEmail', 'authEmailError', 'authSendBtn',
    ].map(id => [id, element()]));
    const hooks = load('auth', ['_doVerifyCode'], {}, elements);
    hooks.context.fetch = async () => ({ status, json: async () => ({ error }) });
    await hooks._doVerifyCode('user@example.org', '123456');
    assert.equal(elements.authStep1.style.display, '');
    assert.equal(elements.authStep2.style.display, 'none');
    assert.match(elements.authEmailError.textContent, message);
  });
}

test('rejected agent model save does not alter the confirmed configuration', async () => {
  const elements = { errorBanner: element(), lastAction: element() };
  const hooks = load('main', ['state', 'saveAgentModel'], {
    postConfigAgentModels: async () => ({ ok: false, error: 'Not allowed' }),
  }, elements);
  hooks.state._cfg = { agents: [{ name: 'analyst', model: 'confirmed' }] };
  await assert.rejects(hooks.saveAgentModel('analyst', 'unsaved'), /Not allowed/);
  assert.equal(hooks.state._cfg.agents[0].model, 'confirmed');
});

test('failed action returns false and does not leave Stop enabled when idle', async () => {
  const elements = Object.fromEntries([
    'startBtn', 'stopBtn', 'moduleSelect', 'submoduleSelect', 'errorBanner',
  ].map(id => [id, element()]));
  const hooks = load('main', ['postAction'], {
    api: async () => ({ ok: false, error: 'Run Setup first' }),
    runWithProjectReset: call => call(),
  }, elements);
  assert.equal(await hooks.postAction('/api/start'), false);
  assert.match(elements.errorBanner.textContent, /Run Setup first/);
  assert.equal(elements.stopBtn.disabled, true);
});

test('an empty workspace is not reported as a completed migration', async () => {
  const elements = { startTarget: element(), moduleSelect: element(), submoduleSelect: element() };
  const hooks = load('main', ['refreshStartTarget'], {
    fetchStartTarget: async () => ({ has_target: false }),
  }, elements);
  await hooks.refreshStartTarget();
  assert.match(elements.startTarget.textContent, /Validate the documentation/);
  assert.doesNotMatch(elements.startTarget.textContent, /Migration complete/);
});

test('out-of-order target previews cannot overwrite the latest selection', async () => {
  const elements = { startTarget: element(), moduleSelect: element(), submoduleSelect: element() };
  const pending = [];
  const hooks = load('main', ['refreshStartTarget'], {
    fetchStartTarget: () => new Promise(resolve => pending.push(resolve)),
  }, elements);
  const first = hooks.refreshStartTarget();
  const second = hooks.refreshStartTarget();
  pending[1]({ has_target: true, mode: 'explicit', module_title: 'Latest', submodule_title: 'Selection' });
  await second;
  pending[0]({ has_target: true, mode: 'explicit', module_title: 'Stale', submodule_title: 'Selection' });
  await first;
  assert.match(elements.startTarget.textContent, /Latest/);
  assert.doesNotMatch(elements.startTarget.textContent, /Stale/);
});

test('continuation choices are recovered after reloading at a decision point', async () => {
  let calls = 0;
  const elements = { lastAction: element() };
  const ready = load('main', ['state', 'checkProgressionTransition'], {
    fetchProgressionStatus: async () => { calls++; return { in_decision_point: true, is_auto: false }; },
  }, elements);
  ready.state.afterSubmodule = 'stop';
  await ready.checkProgressionTransition('passed');
  assert.equal(calls, 1);
  assert.match(elements.lastAction.textContent, /holding/);
});

test('API preserves structured validation error details', async () => {
  const hooks = load('api', ['api']);
  hooks.context.fetch = async () => ({
    ok: false, status: 422, statusText: 'Unprocessable Entity',
    json: async () => ({ detail: [{ loc: ['body', 'url'], msg: 'Field required' }] }),
  });

  await assert.rejects(hooks.api('/test'), /body.url: Field required/);
});

test('polling does not erase a local error or resurrect a historical failure', () => {
  const elements = { lastAction: element(), errorBanner: element() };
  const hooks = load('render', ['renderActions'], {}, elements);
  const failed = { timestamp: '1', action: 'run-error', ok: false, error: 'Historical failure' };
  const saved = { timestamp: '2', action: 'config', ok: true };
  hooks.renderActions([failed, saved], '');
  assert.equal(elements.errorBanner.style.display, 'none');
  elements.errorBanner.textContent = 'Local SSH failure';
  elements.errorBanner.style.display = '';
  hooks.renderActions([failed, saved], 'config queued');
  assert.equal(elements.errorBanner.textContent, 'Local SSH failure');
  assert.equal(elements.errorBanner.style.display, '');
});

test('stack pre-migration submodule shows one row per library', () => {
  const tasks = element();
  tasks.querySelectorAll = () => [];
  const elements = { tasks, stepsTitle: element(), stepsMeta: element() };
  const hooks = load('render', ['renderTasks'], {}, elements);
  const snapshot = {
    task: 'schema-data-libraries', title: 'Schema data libraries', state: 'running',
    units: [
      { unit: 'app-data', schema: 'APP', objects: 11, state: 'promoted' },
      { unit: 'ref-data', schema: 'REF', objects: 3, state: 'generating', attempt: 2, max_attempts: 3, detail: 'previous attempt rejected: mvn failed' },
      { unit: 'aux-data', schema: 'AUX', objects: 1, state: 'pending' },
    ],
  };
  hooks.renderTasks({ status: 'running', pre_migration: snapshot });
  assert.equal(elements.stepsTitle.textContent, 'Schema data libraries');
  assert.equal((tasks.innerHTML.match(/<li /g) || []).length, 3);
  assert.match(tasks.innerHTML, /data-state="passed"><span class="task-no" aria-hidden="true">1<\/span><span class="taskname">app-data[\s\S]*?In input\/libs/);
  assert.match(tasks.innerHTML, /ref-data<\/span><span class="taskdetail">Schema REF · 3 objects · attempt 2\/3 · previous attempt rejected: mvn failed/);
  assert.match(tasks.innerHTML, /data-state="running"[\s\S]*Generating/);

  hooks.renderTasks({ status: 'failed', pre_migration: snapshot });
  assert.doesNotMatch(tasks.innerHTML, /data-state="running"/);
  assert.match(tasks.innerHTML, /data-state="failed"/);

  hooks.renderTasks({ status: 'running', phase: 'backend' });
  assert.equal(elements.stepsTitle.textContent, 'Agent steps');
  assert.match(tasks.innerHTML, /Analyst/);
});

test('A stopped run without output still counts as started so New migration stays available', () => {
  const { derivePhase } = load('lifecycle', ['derivePhase']);
  const data = status => ({ state: { data: { status } }, project_setup: { locked: false, start_allowed: true }, modules: { completion: {} } });
  const stopped = derivePhase(data('stopped'));
  assert.equal(stopped.phase, 'stopped');
  assert.equal(stopped.started, true);
  assert.equal(derivePhase(data('unknown')).started, false);
});
