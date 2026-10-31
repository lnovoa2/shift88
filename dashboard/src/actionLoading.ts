import { loaderHtml } from './render';

const DELAY_MS = 1200;
const CLICK_WINDOW_MS = 500;

interface Action {
  clickedAt: number;
  label: string;
  pending: number;
  timer: ReturnType<typeof setTimeout> | null;
  overlay: HTMLElement | null;
}

let initialized = false;
let current: Action | null = null;

function clear(action: Action): void {
  if (action.timer) clearTimeout(action.timer);
  action.overlay?.remove();
  action.timer = null;
  action.overlay = null;
}

export function initActionLoading(): void {
  if (initialized) return;
  initialized = true;
  document.addEventListener('click', event => {
    const button = (event.target as Element | null)?.closest?.('button');
    if (!button || (button as HTMLButtonElement).disabled) return;
    if (button.closest('[data-manual-loading]')) return;
    if (current) clear(current);
    current = {
      clickedAt: Date.now(),
      label: button.getAttribute('aria-label') || button.textContent?.trim() || 'Working',
      pending: 0, timer: null, overlay: null,
    };
  }, true);

  const originalFetch = window.fetch.bind(window);
  window.fetch = (...args) => {
    const action = current;
    if (!action || Date.now() - action.clickedAt > CLICK_WINDOW_MS) return originalFetch(...args);
    action.pending++;
    if (!action.timer) {
      action.timer = setTimeout(() => {
        action.timer = null;
        if (current !== action || !action.pending) return;
        const overlay = document.createElement('div');
        overlay.className = 'action-loading';
        overlay.innerHTML = loaderHtml(action.label, 'inline');
        document.body.appendChild(overlay);
        action.overlay = overlay;
      }, DELAY_MS);
    }
    return originalFetch(...args).finally(() => {
      action.pending--;
      if (!action.pending) {
        clear(action);
        if (current === action) current = null;
      }
    });
  };
}
