import { logLine, updateLogHealth, $ } from './render';
import { fetchStreamToken, isAuthEnabled, makeLogStreamUrl } from './api';
import type { LogKind } from './types';

const RETRY_MS = 4000;

let logSource: EventSource | null = null;
let sseLogLines: string[] = [];
let retryTimer: ReturnType<typeof setTimeout> | null = null;
let lastSseMessageAt = 0;
// Incremented on every connect/disconnect so a stale async connect is dropped.
let connectSeq = 0;
let logKind: LogKind = 'migration';

/** Migration-only cards (run, usage) are hidden for the other tools' logs. */
export function applyKindView(): void {
  const page = document.querySelector<HTMLElement>('[data-page="details"]');
  if (page) page.dataset['kind'] = logKind;
  const sel = document.getElementById('logKind') as HTMLSelectElement | null;
  if (sel) sel.value = logKind;
  const title = document.getElementById('logTitle');
  if (title) title.textContent = { migration: 'Migration log', analysis: 'Code analysis log', 'stack-builder': 'Stack builder log' }[logKind];
}

export function getLogKind(): LogKind { return logKind; }

/** Switches the log shown in the Technical log panel and reopens the stream for that kind. */
export function setLogKind(kind: LogKind): void {
  if (kind === logKind) return;
  logKind = kind;
  sseLogLines = [];
  lastSseMessageAt = 0;
  applyKindView();
  $('logs').innerHTML = '<span class="muted">Loading…</span>';
  void connectLogStream();
}

export function getSseLogLines(): string[] {
  return sseLogLines;
}

export function isConnected(): boolean {
  return logSource !== null;
}

export function getLastSseMessageAt(): number {
  return lastSseMessageAt;
}

export function replaceSseLogLines(lines: string[]): void {
  sseLogLines = lines.slice(-500);
  if (sseLogLines.length) lastSseMessageAt = Date.now();
}

export function setSeedLines(lines: string[]): void {
  if (sseLogLines.length === 0 && lines.length) {
    replaceSseLogLines(lines);
  }
}

function setPollBadge(): void {
  $('sseBadge').textContent = 'poll';
  $('sseBadge').className = 'sse-badge badge-warn poll';
}

function scheduleReconnect(): void {
  if (retryTimer) clearTimeout(retryTimer);
  // AUTH=1 and logged out (the JWT is cleared on 401): stop retrying until the
  // next login calls connectLogStream() again. AUTH=0 keeps retrying because
  // api() re-mints the service token by itself.
  if (isAuthEnabled() && !localStorage.getItem('mg.jwt')) return;
  retryTimer = setTimeout(() => { retryTimer = null; void connectLogStream(); }, RETRY_MS);
}

export async function connectLogStream(): Promise<void> {
  if (logSource) { logSource.close(); logSource = null; }
  if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
  const seq = ++connectSeq;

  $('sseBadge').textContent = 'connecting';
  $('sseBadge').className = 'sse-badge badge-warn poll';

  // Every (re)connection needs a fresh single-use token: EventSource's own
  // auto-reconnect would replay the consumed one, so errors are handled here.
  let streamToken = '';
  try { streamToken = await fetchStreamToken(); } catch (_e) { streamToken = ''; }
  if (seq !== connectSeq) return; // superseded by disconnect/another connect
  if (!streamToken) { setPollBadge(); scheduleReconnect(); return; }

  try { logSource = new EventSource(makeLogStreamUrl(streamToken, logKind)); } catch (_e) { setPollBadge(); scheduleReconnect(); return; }

  logSource.addEventListener('open', () => {
    $('sseBadge').textContent = 'live';
    $('sseBadge').className = 'sse-badge badge-info live';
  });

  logSource.onmessage = function (e: MessageEvent) {
    try {
      const d = JSON.parse(String(e.data)) as { line?: string };
      if (!d.line) return;
      const logsEl = $('logs');
      const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 80;
      lastSseMessageAt = Date.now();
      if (!sseLogLines.length) logsEl.textContent = '';
      sseLogLines.push(d.line);
      if (sseLogLines.length > 500) sseLogLines = sseLogLines.slice(-500);
      logsEl.innerHTML = sseLogLines.map(logLine).join('\n');
      if (atBottom) logsEl.scrollTop = logsEl.scrollHeight;
      updateLogHealth(sseLogLines);
    } catch (_ex) { /* ignore parse errors */ }
  };

  logSource.onerror = function () {
    setPollBadge();
    if (logSource) { logSource.close(); logSource = null; }
    scheduleReconnect();
  };
}

export function disconnectLogStream(): void {
  connectSeq++;
  if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
  if (logSource) { logSource.close(); logSource = null; }
  sseLogLines = [];
  lastSseMessageAt = 0;
}
