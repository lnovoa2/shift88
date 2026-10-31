/** Desktop theme: the user picks one of the three Back to the Future films; it never changes by itself. */
export const THEMES = [
  { id: '1', film: 'Part I', date: 'OCT 26 1985', place: 'Hill Valley' },
  { id: '3', film: 'Part II', date: 'OCT 21 2015', place: 'Future' },
  { id: '4', film: 'Part III', date: 'SEP 02 1885', place: 'Old West' },
] as const;

const KEY = 'shift88.theme';
const DEFAULT_THEME = '3';

export function currentTheme(): string {
  const v = localStorage.getItem(KEY) || '';
  return THEMES.some(t => t.id === v) ? v : DEFAULT_THEME;
}

export function applyTheme(id: string = currentTheme()): void {
  const root = document.documentElement;
  root.setAttribute('data-era', id);
  document.body?.setAttribute('data-era', id);
  try { localStorage.setItem(KEY, id); } catch { /* storage unavailable */ }
}

const themeOf = (id: string) => THEMES.find(t => t.id === id) ?? THEMES[1];

/** 0 -> 88 mph, flash, and the theme changes at the exact moment of the jump. */
function timeTravel(id: string, done: () => void): void {
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) { applyTheme(id); done(); return; }
  const t = themeOf(id);
  const ov = document.createElement('div');
  ov.className = 'tt-overlay';
  ov.innerHTML = `<div class="tt-trails"></div><div class="tt-speed"><b>0</b><small>MPH</small></div><div class="tt-dest">${t.date}</div>`;
  document.body.appendChild(ov);
  const num = ov.querySelector('b') as HTMLElement;
  const start = performance.now();
  const DURATION = 1300;
  const tick = (now: number): void => {
    const k = Math.min(1, (now - start) / DURATION);
    num.textContent = String(Math.round(88 * k * k));
    if (k < 1) { requestAnimationFrame(tick); return; }
    ov.classList.add('tt-flash');
    setTimeout(() => applyTheme(id), 180);
    setTimeout(() => { ov.classList.add('tt-out'); done(); }, 520);
    setTimeout(() => ov.remove(), 1200);
  };
  requestAnimationFrame(tick);
}

/** "Time circuits" selector: shows the destination time; opening it lists the three films. */
export function initThemePicker(host: HTMLElement): void {
  let busy = false;
  const render = (open = false): void => {
    const cur = themeOf(currentTheme());
    host.innerHTML = `<button type="button" class="tc-btn" aria-haspopup="true" aria-expanded="${open}" title="Time circuits: choose the theme">
        <span class="tc-lbl">Destination time</span><span class="tc-led">${cur.date}</span></button>
      <div class="tc-panel" ${open ? '' : 'hidden'} role="menu">
        ${THEMES.map(t => `<button type="button" role="menuitemradio" aria-checked="${t.id === cur.id}" class="tc-row ${t.id === cur.id ? 'on' : ''}" data-id="${t.id}">
          <span class="tc-lbl">${t.film} · ${t.place}</span><span class="tc-led">${t.date}</span></button>`).join('')}
        <div class="tc-foot">Hit 88 mph to travel</div></div>`;
    host.querySelector('.tc-btn')?.addEventListener('click', e => { e.stopPropagation(); if (!busy) render(!open); });
    host.querySelectorAll<HTMLElement>('.tc-row').forEach(row => row.addEventListener('click', e => {
      e.stopPropagation();
      const id = row.dataset['id'] || DEFAULT_THEME;
      if (busy) return;
      if (id === currentTheme()) { render(false); return; }
      busy = true; render(false);
      timeTravel(id, () => { busy = false; render(false); });
    }));
  };
  applyTheme(currentTheme());
  render(false);
  document.addEventListener('click', () => { if (!host.querySelector('.tc-panel[hidden]')) render(false); });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') render(false); });
}

const JOURNEY: Array<[number, string]> = [
  [0, 'The journey begins.'],
  [1, 'Leaving 1998 behind, one submodule at a time.'],
  [25, 'The road ahead is already changing.'],
  [50, 'Halfway through time: the future is taking shape.'],
  [75, 'The destination is in sight.'],
  [100, 'The journey is over, but your evolution continues...'],
];

/** Header phrase for the current progress; empty until the migration starts. */
export function journeyPhrase(pct: number, started: boolean): string {
  if (!started && pct <= 0) return '';
  let out = JOURNEY[0][1];
  for (const [min, text] of JOURNEY) if (pct >= min) out = text;
  return out;
}
