const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const srcDir = path.join(__dirname, '..', 'src');
const src = f => fs.readFileSync(path.join(srcDir, f), 'utf8');
const sources = () => fs.readdirSync(srcDir).filter(f => f.endsWith('.ts')).map(f => [f, src(f)]);

test('the frontend talks to the server only through /api (no static files, no server paths)', () => {
  for (const [file, text] of sources()) {
    for (const m of text.matchAll(/\bfetch\(\s*([`'"])([^`'"]+)\1/g)) {
      assert.ok(m[2].startsWith('/api/'), `${file}: fetch to ${m[2]}`);
    }
    assert.doesNotMatch(text, /fetch\(\s*['"`][^/]/, `${file}: relative fetch`);
    assert.doesNotMatch(text, /\.json['"`]\s*[,)]/, `${file}: static json read`);
    assert.doesNotMatch(text, /file:\/\//, `${file}: file url`);
  }
});

test('api errors keep the status and payload so the UI can react to a 409', () => {
  const api = src('api.ts');
  assert.match(api, /class ApiError extends Error/);
  assert.match(api, /throw new ApiError\(/);
  assert.match(api, /'\/api\/project\/existing'/);
  assert.match(api, /'\/api\/project\/reset'/);
});

test('project_exists 409 opens the confirmation modal, resets keeping the config and retries', () => {
  const modals = src('modals.ts') + src('api.ts');
  assert.match(modals, /Existing project data will be deleted/);
  assert.match(modals, /id="prConfirm">Confirm</);
  assert.match(modals, /id="prCancel">Cancel</);
  assert.match(modals, /body\.code !== 'project_exists'/);
  assert.match(modals, /resetProject\(\{ confirm: true, slug: existing\.slug, keep_config: true \}\)/);
  assert.match(modals, /if \(!\(await confirmReset\(existing\)\)\) return null;/);
});

test('migration and analysis starts go through the reset guard; the stack builder does not', () => {
  assert.match(src('main.ts'), /runWithProjectReset\(\(\) => api<.*>\(path.*confirmProjectReset/);
  assert.match(src('product.ts'), /runWithProjectReset\(\(\) => startAnalysis\([^)]*\)+, confirmProjectReset\)/);
  assert.doesNotMatch(src('product.ts'), /runWithProjectReset\(\(\) => buildStack/);
});
