const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const src = f => fs.readFileSync(path.join(__dirname, '..', 'src', f), 'utf8');

test('analysis and stack builder are routed pages in the shared navigation', () => {
  const router = src('router.ts');
  assert.match(router, /path: '\/analysis'/);
  assert.match(router, /path: '\/stack-builder'/);
  assert.match(router, /href: '#\/analysis'/);
  assert.match(router, /href: '#\/stack-builder'/);
  assert.match(router, /path: '\/agents'[^}]*kind: 'agents' \}/);
  assert.match(router, /items\.push\(\{ title: 'Agents'/);
});

test('missing documentation with code offers "Comenzar análisis" and never starts without code', () => {
  const wizard = src('wizard.ts');
  assert.match(wizard, /Comenzar análisis/);
  assert.match(wizard, /analysis!?\.state === 'code'/);
  assert.match(wizard, /nothing to analyse/);
});

test('log viewer selects the run kind for polling and the stream', () => {
  assert.match(src('sse.ts'), /makeLogStreamUrl\(streamToken, logKind\)/);
  assert.match(src('api.ts'), /kind=\$\{encodeURIComponent\(kind\)\}/);
  assert.match(fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8'), /id="logKind"/);
});
