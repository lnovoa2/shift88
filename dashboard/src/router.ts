// Hash router + lifecycle-aware sidebar. Hash routes keep deep links and F5 working
// without any backend change (the server only serves "/" and "/dashboard").
import { esc, loaderHtml } from './render';
import type { Lifecycle } from './lifecycle';
import { applyKindView } from './sse';
import type { OverviewResponse } from './types';

export type PanelView = 'progress' | 'details';
type Kind = 'panel' | 'overview' | 'wizard' | 'configuration' | 'agents' | 'history' | 'analysis' | 'stack-builder';

export interface PageActions {
  overview(host: HTMLElement, lc: Lifecycle, data: OverviewResponse): Promise<void> | void;
  wizard(host: HTMLElement, step: string, locked: boolean): Promise<void> | void;
  wizardLeave(): void;
  agents(host: HTMLElement): Promise<void> | void;
  configuration(host: HTMLElement): Promise<void> | void;
  history(host: HTMLElement): Promise<void> | void;
  analysis(host: HTMLElement): Promise<void> | void;
  stackBuilder(host: HTMLElement): Promise<void> | void;
}

interface Route { path: string; title: string; subtitle: string; kind: Kind; panel?: PanelView; requires?: 'started' | 'not-started' }

const ROUTES: Route[] = [
  { path: '/overview', title: 'Overview', subtitle: '', kind: 'overview' },
  { path: '/setup', title: 'New migration', subtitle: '', kind: 'wizard', requires: 'not-started' },
  { path: '/run', title: 'Logs', subtitle: '', kind: 'panel', panel: 'details' },
  { path: '/configuration', title: 'Configuration', subtitle: '', kind: 'configuration', requires: 'started' },
  { path: '/agents', title: 'Agents', subtitle: '', kind: 'agents' },
  { path: '/analysis', title: 'Code analysis', subtitle: 'Optional step before a migration: reads the source code and generates the documentation the migration needs.', kind: 'analysis' },
  { path: '/stack-builder', title: 'Create Skill', subtitle: '', kind: 'stack-builder' },
  { path: '/history', title: 'History', subtitle: '', kind: 'history' },
];

// Old routes keep working as redirects.
const ALIASES: Record<string, string> = {
  '/migration/progress': '/overview', '/migration/options': '/overview', '/migration/tasks': '/overview',
  '/migration/activity': '/run', '/migration/logs': '/run', '/migration/log': '/run',
  '/migration/run-summary': '/history', '/config/agents-stack': '/agents', '/settings': '/overview',
  '/setup/artefacts': '/setup/project',
  '/setup/target': '/setup/project',
};

const COLLAPSE_KEY = 'mg.sidebarCollapsed';
let actions: PageActions | null = null;
let current: Route = ROUTES[0]!;
let setupStep = '';
let life: Lifecycle | null = null;
let lastData: OverviewResponse | null = null;
let rendering = false;
let sidebarKey = '';
let hostKind: Kind | '' = '';
let rendered = '';
let routeSeq = 0;

const LOADING_LABEL: Partial<Record<Kind, string>> = {
  overview: 'Loading overview…', configuration: 'Loading configuration…', agents: 'Loading agents…', history: 'Loading history…', analysis: 'Loading analysis…', 'stack-builder': 'Loading stack builder…',
};

/** Token of the page render in progress. Slow pages compare it after each await so a late
 *  response never overwrites the page the user has already moved to. */
export function routeToken(): number { return routeSeq; }
export function isCurrentRoute(token: number): boolean { return token === routeSeq; }

// ── Navigation lock ──────────────────────────────────────────────────────────
// While a page shows the loader, links are disabled: a second click (e.g. History
// while Configuration is loading) cannot start another load. A safety timeout
// releases the lock if a request never answers.
const NAV_LOCK_MAX_MS = 30000;
let navLock: { id: number; hash: string; timer: ReturnType<typeof setTimeout> } | null = null;
let navLockSeq = 0;

function setNavLinksDisabled(disabled: boolean): void {
  document.body.classList.toggle('nav-locked', disabled);
  document.querySelectorAll<HTMLElement>('#sidebar .strat-nav-link').forEach(link => {
    if (disabled) link.setAttribute('aria-disabled', 'true'); else link.removeAttribute('aria-disabled');
  });
}

/** Blocks navigation until the returned function is called. A newer lock takes over: the old release does nothing. */
export function lockNavigation(): () => void {
  if (navLock) clearTimeout(navLock.timer);
  const id = ++navLockSeq;
  const release = (): void => {
    if (!navLock || navLock.id !== id) return;
    clearTimeout(navLock.timer);
    navLock = null;
    setNavLinksDisabled(false);
  };
  navLock = { id, hash: location.hash, timer: setTimeout(release, NAV_LOCK_MAX_MS) };
  setNavLinksDisabled(true);
  return release;
}

export function isNavigationLocked(): boolean { return navLock !== null; }

function releaseNavigation(): void {
  if (!navLock) return;
  clearTimeout(navLock.timer);
  navLock = null;
  setNavLinksDisabled(false);
}

/** Capture-phase click guard: links do nothing while a page is loading. */
function onNavClick(event: MouseEvent): void {
  if (!navLock) return;
  const target = event.target as Element | null;
  const link = typeof target?.closest === 'function' ? target.closest('a[href^="#"]') : null;
  if (!link) return;
  event.preventDefault();
  event.stopPropagation();
}

function onHashChange(): void {
  // Back/forward or a typed URL while a page loads: stay on the page being loaded.
  if (navLock && location.hash !== navLock.hash) { history.replaceState(null, '', navLock.hash); return; }
  void applyRoute();
}

function isStarted(): boolean { return !!life?.started; }

export function parseHash(hash: string): { route: Route | null; step: string } {
  let path = (hash.replace(/^#/, '').split('?')[0] || '').replace(/\/+$/, '') || '/overview';
  path = ALIASES[path] || path;
  const wiz = path.match(/^\/setup(?:\/([a-z-]+))?$/);
  if (wiz) return { route: ROUTES.find(r => r.kind === 'wizard') || null, step: wiz[1] || 'source' };
  return { route: ROUTES.find(r => r.path === path) || null, step: '' };
}

export function navigate(path: string): void {
  releaseNavigation(); // programmatic navigation (redirects, wizard steps) is never blocked
  if (location.hash === '#' + path) void applyRoute();
  else location.hash = path;
}

interface NavItem { title: string; icon: string; href: string; match: (r: Route) => boolean; group?: string }

// Three tools, one sidebar: the migration, the code analysis that can feed it and the stack builder that extends it.
function navItems(): NavItem[] {
  const items: NavItem[] = [
    { title: 'Migration', icon: '◆', href: '#/overview', match: r => r.path === '/overview', group: 'Tools' },
    { title: 'Code analysis', icon: '⌕', href: '#/analysis', match: r => r.path === '/analysis' },
    { title: 'Create Skill', icon: '⚒', href: '#/stack-builder', match: r => r.path === '/stack-builder' },
  ];
  if (isStarted()) {
    items.push({ title: 'Configuration', icon: '▣', href: '#/configuration', match: r => r.path === '/configuration', group: 'Migration' });
  } else {
    const resume = life && life.phase !== 'none';
    items.push({ title: resume ? 'Continue setup' : 'New migration', icon: '＋', href: '#/setup', match: r => r.kind === 'wizard', group: 'Migration' });
  }
  items.push({ title: 'Agents', icon: '✦', href: '#/agents', match: r => r.path === '/agents' });
  items.push({ title: 'History', icon: '◷', href: '#/history', match: r => r.path === '/history' });
  items.push({ title: 'Logs', icon: '≡', href: '#/run', match: r => r.path === '/run', group: 'Logs' });
  return items;
}

function renderSidebar(): void {
  const sb = document.getElementById('sidebar');
  if (!sb) return;
  const collapsed = localStorage.getItem(COLLAPSE_KEY) === '1';
  sb.classList.toggle('collapsed', collapsed);
  const html = navItems().map(it => {
    const active = it.match(current);
    const heading = it.group ? `<div class="strat-nav-group" role="presentation">${esc(it.group)}</div>` : '';
    return `${heading}<div class="strat-nav-item"><a class="strat-nav-link${active ? ' active' : ''}" href="${it.href}"${active ? ' aria-current="page"' : ''}${navLock ? ' aria-disabled="true"' : ''} title="${esc(it.title)}"><span class="strat-nav-icon" aria-hidden="true">${it.icon}</span><span class="strat-nav-text"><span class="strat-nav-title">${esc(it.title)}</span></span></a></div>`;
  }).join('');
  // Brand and status already live in the top bar; the sidebar only navigates.
  sb.innerHTML = `<div class="strat-nav">${html}</div><div class="strat-sidebar-footer"><button class="sidebar-toggle-btn" id="sidebarToggle" aria-expanded="${!collapsed}" aria-controls="sidebar" title="${collapsed ? 'Expand' : 'Collapse'} sidebar">${collapsed ? '»' : '«'}<span>Collapse</span></button></div>`;
  document.getElementById('sidebarToggle')?.addEventListener('click', () => {
    localStorage.setItem(COLLAPSE_KEY, sb.classList.contains('collapsed') ? '0' : '1');
    renderSidebar();
  });
}

function setHeader(route: Route): void {
  const t = document.getElementById('pageTitle');
  if (t) t.textContent = route.title;
  const sub = document.getElementById('pageSubtitle');
  if (sub) { sub.textContent = route.subtitle; sub.hidden = !route.subtitle; }
  document.title = `${route.title} · shift88`;
}

export function pageMessage(host: HTMLElement, title: string, text: string): void {
  host.replaceChildren();
  const box = document.createElement('div');
  box.className = 'empty-state';
  box.innerHTML = `<h2>${esc(title)}</h2><p>${esc(text)}</p><a class="btn btn-secondary" href="#/overview">Back to overview</a>`;
  host.appendChild(box);
}

function guard(route: Route): string | null {
  if (route.requires === 'started' && !isStarted()) return '/overview';
  if (route.requires === 'not-started' && isStarted()) return '/overview';
  return null;
}

async function applyRoute(): Promise<void> {
  const { route, step } = parseHash(location.hash);
  if (!route) { navigate('/overview'); return; }
  const consoleView = document.getElementById('consoleView');
  const host = document.getElementById('pageHost');
  if (!consoleView || !host || !actions) return;
  const seq = ++routeSeq;
  // Only the app itself re-applies a route while locked (user navigation is blocked): the new render owns the page.
  releaseNavigation();
  if (!life) {
    host.hidden = false; consoleView.hidden = true;
    host.innerHTML = loaderHtml('Reading the migration state…');
    hostKind = '';
    return;
  }
  const redirect = guard(route);
  if (redirect) { navigate(redirect); return; }
  current = route;
  if (route.kind === 'wizard') {
    setupStep = step;
    const wanted = `/setup/${step}`;
    if (location.hash !== '#' + wanted) { history.replaceState(null, '', '#' + wanted); }
  }
  renderSidebar();
  setMobileNav(false);
  setHeader(route);
  document.body.dataset['route'] = route.kind === 'panel' ? route.panel! : route.kind;
  rendered = `${route.path}|${isStarted()}`;
  rendering = true;
  const panel = route.kind === 'panel' ? route.panel! : route.kind === 'overview' && isStarted() ? 'progress' : null;
  let release: (() => void) | null = null;
  try {
    if (panel) {
      if (hostKind === 'wizard') actions.wizardLeave();
      host.replaceChildren(); hostKind = '';
      consoleView.hidden = false;
      consoleView.dataset['view'] = panel;
      if (panel === 'details') applyKindView();
      host.hidden = true;
      return;
    }
    consoleView.hidden = true;
    host.hidden = false;
    if (route.kind === 'wizard') {
      if (hostKind !== 'wizard') host.replaceChildren();
      hostKind = 'wizard';
      await actions.wizard(host, setupStep, isStarted());
      return;
    }
    if (hostKind === 'wizard') actions.wizardLeave();
    // Pages that fetch data (History can take several seconds) show the loader until they render.
    host.innerHTML = loaderHtml(LOADING_LABEL[route.kind] || 'Loading…');
    host.setAttribute('aria-busy', 'true');
    release = lockNavigation();
    hostKind = route.kind;
    if (route.kind === 'overview') await actions.overview(host, life, lastData!);
    else if (route.kind === 'agents') await actions.agents(host);
    else if (route.kind === 'configuration') await actions.configuration(host);
    else if (route.kind === 'history') await actions.history(host);
    else if (route.kind === 'analysis') await actions.analysis(host);
    else if (route.kind === 'stack-builder') await actions.stackBuilder(host);
  } catch (e) {
    if (isCurrentRoute(seq)) pageMessage(host, 'Unable to load this page', (e as Error).message);
  } finally {
    release?.();
    if (isCurrentRoute(seq)) { rendering = false; host.removeAttribute('aria-busy'); }
  }
}

/** Called on every poll with the derived lifecycle. Re-renders only what changed. */
export function setLifecycle(lc: Lifecycle, data: OverviewResponse): void {
  const first = !life;
  const key = `${lc.started}|${lc.phase}`;
  life = lc;
  lastData = data;
  if (first) { sidebarKey = key; void applyRoute(); return; }
  if (key !== sidebarKey) {
    sidebarKey = key;
    const { route } = parseHash(location.hash);
    // Overview switches between the start page and the progress panel when a migration starts or is cleaned.
    if (!route || guard(route) || rendered !== `${route.path}|${lc.started}`) { void applyRoute(); return; }
    renderSidebar();
    setHeader(current);
  }
  const host = document.getElementById('pageHost');
  if (current.kind === 'overview' && !lc.started && host && !rendering && actions) void actions.overview(host, lc, data);
}

function setMobileNav(open: boolean): void {
  document.getElementById('sidebar')?.classList.toggle('mobile-open', open);
  document.getElementById('mobileNavBtn')?.setAttribute('aria-expanded', String(open));
}

export function initRouter(a: PageActions): void {
  actions = a;
  // Below 900px the design system turns the sidebar into an off-canvas panel.
  document.getElementById('mobileNavBtn')?.addEventListener('click', () => setMobileNav(!document.getElementById('sidebar')?.classList.contains('mobile-open')));
  document.addEventListener('keydown', e => { if (e.key === 'Escape') setMobileNav(false); });
  window.addEventListener('hashchange', onHashChange);
  document.addEventListener('click', onNavClick, true);
  // Closing the agents dialog (Close/Save) empties the host: go back to the overview.
  const host = document.getElementById('pageHost');
  if (host) {
    new MutationObserver(() => {
      if (rendering || host.hidden || host.childElementCount > 0 || current.kind !== 'agents') return;
      navigate('/overview');
    }).observe(host, { childList: true });
  }
  if (!location.hash) history.replaceState(null, '', '#/overview');
  void applyRoute();
}
