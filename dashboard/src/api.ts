import type {
  OverviewResponse, ConfigResponse, PreflightStatus, PreflightOpStatus,
  StartTargetResponse, RunSummaryResponse, ProgressionStatus, ModuleItem, ProjectSetup,
  LlmProvidersResponse, LlmModelsResponse, CopilotLoginStart, CopilotLoginPoll,
  TraceabilityResponse, TraceSnapshot, AnalysisStatus, LogKind, LogKindInfo,
  StackSchema, StackBuilderStatus, StackMissing, ProjectExisting, StackEntry, StackBuildResult, StackIntake,
} from './types';

export function getApiKey(): string {
  return window.__MG_CONFIG__.apiKey;
}

export function isAuthEnabled(): boolean {
  return window.__MG_CONFIG__.authEnabled;
}

function getToken(): string | null {
  return localStorage.getItem('mg.jwt');
}

export function authHeaders(): Record<string, string> {
  // JWT Bearer in both modes. In AUTH=0 the token is minted from the API key
  // via bootstrapServiceToken(); in AUTH=1 it comes from the OTP login flow.
  const token = getToken();
  return token ? { 'Authorization': `Bearer ${token}` } : {};
}

// AUTH=0 only: exchange the static dashboard API key for a short-lived JWT.
export async function bootstrapServiceToken(): Promise<boolean> {
  try {
    const res = await fetch('/api/auth/service-token', {
      method: 'POST', cache: 'no-store',
      headers: { 'X-API-Key': getApiKey() },
    });
    if (!res.ok) return false;
    const body = await res.json().catch(() => ({})) as Record<string, unknown>;
    const token = body.token as string;
    if (!token) return false;
    localStorage.setItem('mg.jwt', token);
    if (body.expires_at_epoch) localStorage.setItem('mg.jwt_exp', String(body.expires_at_epoch));
    return true;
  } catch (_e) {
    return false;
  }
}

/** Non-2xx API answer: keeps the status and the JSON payload so callers can react to it. */
export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly body: Record<string, unknown> | null) {
    super(message);
  }
}

async function apiResponse(path: string, options: RequestInit = {}): Promise<Response> {
  // The API validates bodies with strict JSON content-type checking: every
  // request carrying a body must declare it as application/json.
  const jsonHeaders: Record<string, string> = options.body !== undefined && options.body !== null
    ? { 'Content-Type': 'application/json' }
    : {};
  const doFetch = () => {
    const merged = { ...options, headers: { ...jsonHeaders, ...authHeaders(), ...(options.headers as Record<string, string> | undefined ?? {}) } };
    return fetch(path, { cache: 'no-store', ...merged });
  };
  let res = await doFetch();
  if (res.status === 401) {
    if (isAuthEnabled()) {
      localStorage.removeItem('mg.jwt');
      window.dispatchEvent(new CustomEvent('mg:unauthorized'));
      throw new Error('Session expired. Please log in again.');
    }
    // AUTH=0: token missing or expired — mint a fresh one and retry once.
    // If bootstrap fails the page config (apiKey) is stale (server restarted);
    // reload so the fresh HTML carries the new key.
    if (await bootstrapServiceToken()) {
      res = await doFetch();
    } else {
      window.location.reload();
      throw new Error('Session expired. Reloading...');
    }
  }
  if (!res.ok) {
    const body = await res.json().catch(() => null) as { error?: unknown; detail?: unknown } & Record<string, unknown> | null;
    const error = body?.error || body?.detail;
    const message = typeof error === 'string' ? error
      : Array.isArray(error) ? error.map(item => `${item.loc?.join('.') || 'Request'}: ${item.msg || 'Invalid value'}`).join('; ') : '';
    const detail = message ? `: ${message}` : '';
    throw new ApiError(`${res.status} ${res.statusText}${detail}`, res.status, body);
  }
  return res;
}

export async function api<T = unknown>(path: string, options: RequestInit = {}): Promise<T> {
  return (await apiResponse(path, options)).json() as Promise<T>;
}

export async function fetchRunErrors(): Promise<Array<{ timestamp?: string; error?: string }>> {
  const overview = await api<{ actions?: Array<{ timestamp?: string; action?: string; error?: string }> }>('/api/overview');
  return (overview.actions || []).filter(a => a.action === 'run-error');
}

export async function fetchOverview(): Promise<OverviewResponse> {
  return api<OverviewResponse>('/api/overview');
}

export async function fetchModules(): Promise<{ items: ModuleItem[] }> {
  return api<{ items: ModuleItem[] }>('/api/modules');
}

export async function fetchConfig(): Promise<ConfigResponse> {
  return api<ConfigResponse>('/api/config');
}

export async function fetchAgentModels(): Promise<{ ok: boolean; models: Record<string, string> }> {
  return api<{ ok: boolean; models: Record<string, string> }>('/api/config/agent-models');
}

export async function fetchAgentRunners(): Promise<{ ok: boolean; runners: Record<string, string> }> {
  return api<{ ok: boolean; runners: Record<string, string> }>('/api/config/agent-runners');
}

export async function postStart(body: Record<string, unknown>): Promise<{ ok?: boolean; error?: string }> {
  return api<{ ok?: boolean; error?: string }>('/api/start', {
    method: 'POST', body: JSON.stringify(body),
  });
}

export async function postStop(): Promise<unknown> {
  return api('/api/stop', { method: 'POST' });
}

export async function fetchStartTarget(mod: string, sub: string): Promise<StartTargetResponse> {
  const q = mod ? `?module=${encodeURIComponent(mod)}&submodule=${encodeURIComponent(sub || '')}` : '';
  return api<StartTargetResponse>('/api/start-target' + q);
}

export async function fetchTraceability(): Promise<TraceabilityResponse> {
  return api<TraceabilityResponse>('/api/traceability');
}

export async function fetchTraceArchive(archiveId: string): Promise<TraceSnapshot> {
  return api<TraceSnapshot>('/api/traceability/archive?archive_id=' + encodeURIComponent(archiveId));
}

export async function fetchSubmoduleLog(module: string, submodule: string, archiveId = ''): Promise<{ lines: string[] }> {
  const q = new URLSearchParams({ module, submodule, tail: '400' });
  if (archiveId) q.set('archive_id', archiveId);
  return api<{ lines: string[] }>('/api/traceability/log?' + q.toString());
}

export async function fetchRunSummary(runId: string | undefined): Promise<RunSummaryResponse> {
  const q = runId ? `?run_id=${encodeURIComponent(runId)}` : '';
  return api<RunSummaryResponse>('/api/run-summary' + q);
}

export async function fetchPreflightStatus(): Promise<PreflightStatus> {
  return api<PreflightStatus>('/api/preflight/status');
}

export async function fetchPreflightOpStatus(): Promise<PreflightOpStatus> {
  return api<PreflightOpStatus>('/api/preflight/op-status');
}

export async function postPreflightCloneGit(body: Record<string, unknown>): Promise<PreflightOpStatus & { queued?: boolean }> {
  return api('/api/preflight/clone-git', { method: 'POST', body: JSON.stringify(body) });
}

export async function postPreflightRunIntake(force: boolean): Promise<PreflightOpStatus & { queued?: boolean }> {
  return api('/api/preflight/run-intake', { method: 'POST', body: JSON.stringify({ force: !!force }) });
}

export async function postPreflightSaveContext(): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/preflight/save-context', { method: 'POST', body: JSON.stringify({}) });
}

export async function fetchPreflightBranches(url: string): Promise<{ ok?: boolean; error?: string; branches?: string[] }> {
  return api(`/api/preflight/branches?url=${encodeURIComponent(url)}`);
}

export async function postConfigTargetStack(value: string): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/config/target-stack', { method: 'POST', body: JSON.stringify({ value }) });
}

export async function postConfigFrontendStyle(value: string): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/config/frontend-style', { method: 'POST', body: JSON.stringify({ value }) });
}

export async function postConfigAgentModels(models: Record<string, string>): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/config/agent-models', { method: 'POST', body: JSON.stringify({ models }) });
}

export async function postConfigAgentRunners(runners: Record<string, string>): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/config/agent-runners', { method: 'POST', body: JSON.stringify({ runners }) });
}

export async function fetchAgentProviders(): Promise<{ ok: boolean; providers: Record<string, string> }> {
  return api<{ ok: boolean; providers: Record<string, string> }>('/api/config/agent-providers');
}

export async function postConfigAgentProviders(providers: Record<string, string>): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/config/agent-providers', { method: 'POST', body: JSON.stringify({ providers }) });
}

// ── GitHub Copilot connection ────────────────────────────────────────────────
// Credentials are write-only: the server never returns an API key or token.

export async function fetchLlmProviders(): Promise<LlmProvidersResponse> {
  return api<LlmProvidersResponse>('/api/llm/providers');
}

export async function fetchProviderModels(provider: string, refresh = false): Promise<LlmModelsResponse> {
  const q = refresh ? '?refresh=true' : '';
  return api<LlmModelsResponse>(`/api/llm/providers/${encodeURIComponent(provider)}/models${q}`);
}

export async function startCopilotLogin(): Promise<CopilotLoginStart> {
  return api<CopilotLoginStart>('/api/llm/copilot/login', { method: 'POST', body: JSON.stringify({}) });
}

export async function pollCopilotLogin(flowId: string): Promise<CopilotLoginPoll> {
  return api<CopilotLoginPoll>('/api/llm/copilot/login/poll', { method: 'POST', body: JSON.stringify({ flow_id: flowId }) });
}

export async function postCopilotToken(token: string): Promise<LlmProvidersResponse> {
  return api<LlmProvidersResponse>('/api/llm/copilot/token', { method: 'POST', body: JSON.stringify({ token }) });
}

export async function logoutCopilot(): Promise<LlmProvidersResponse & { removed?: boolean }> {
  return api<LlmProvidersResponse & { removed?: boolean }>('/api/llm/copilot/logout', { method: 'POST', body: JSON.stringify({}) });
}

export async function fetchProjectSetup(): Promise<ProjectSetup> {
  return api<ProjectSetup>('/api/project-setup');
}

export async function postProjectSetup(body: Pick<ProjectSetup, 'name' | 'slug' | 'repository'>): Promise<ProjectSetup> {
  return api<ProjectSetup>('/api/project-setup', { method: 'POST', body: JSON.stringify(body) });
}

export async function postOutputConfig(body: { repository?: string }): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/output-config', { method: 'POST', body: JSON.stringify(body) });
}

export async function postSourceRepo(body: { repository?: string; branch?: string }): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/source-repo', { method: 'POST', body: JSON.stringify(body) });
}

export async function fetchProgressionStatus(): Promise<ProgressionStatus> {
  return api<ProgressionStatus>('/api/progression/status');
}

export async function fetchProgressionPendingPath(): Promise<{ if_auto_chosen?: string[] }> {
  return api('/api/progression/pending-path');
}

export async function postProgressionDecide(decision: string, module: string, submodule: string): Promise<{ ok?: boolean; error?: string }> {
  return api('/api/progression/decide', {
    method: 'POST', body: JSON.stringify({ decision, module: module || '', submodule: submodule || '' }),
  });
}

// Single-use, 30 s token to open the SSE log stream. EventSource cannot send
// headers, so the session JWT must never be placed in the stream URL.
export async function fetchStreamToken(): Promise<string> {
  const res = await api<{ token?: string }>('/api/auth/stream-token', { method: 'POST' });
  return res.token || '';
}

export function makeLogStreamUrl(streamToken: string, kind: LogKind = 'migration'): string {
  return `/api/logs/stream?token=${encodeURIComponent(streamToken)}&kind=${encodeURIComponent(kind)}`;
}

// ── Log kinds ────────────────────────────────────────────────────────────────
export async function fetchLogKinds(): Promise<LogKindInfo[]> {
  return (await api<{ kinds: LogKindInfo[] }>('/api/logs/kinds')).kinds;
}

export async function fetchKindLogs(kind: LogKind): Promise<string[]> {
  const body = await api<{ lines?: string[]; logs?: { lines?: string[] } }>(`/api/logs?kind=${encodeURIComponent(kind)}&tail=300`);
  return body.lines || body.logs?.lines || [];
}

// ── Code analysis ────────────────────────────────────────────────────────────
export const fetchAnalysisStatus = (): Promise<AnalysisStatus> => api<AnalysisStatus>('/api/analysis/status');
export const startAnalysis = (resume = false): Promise<{ ok: boolean; error?: string }> =>
  api('/api/analysis/start', { method: 'POST', body: JSON.stringify({ resume }) });
export const cleanAnalysis = (): Promise<{ ok: boolean; error?: string }> => api('/api/analysis/clean', { method: 'POST', body: '{}' });
export const stopAnalysis = (): Promise<{ ok: boolean }> => api('/api/analysis/stop', { method: 'POST', body: '{}' });
export const publishAnalysis = (replace = false): Promise<{ ok: boolean; error?: string; message?: string; replaced?: string[] }> =>
  api('/api/analysis/publish', { method: 'POST', body: JSON.stringify({ replace }) });

// ── Single-project guard ─────────────────────────────────────────────────────
export const fetchProjectExisting = (): Promise<ProjectExisting> => api<ProjectExisting>('/api/project/existing');
export const resetProject = (body: { confirm: boolean; slug: string; keep_config?: boolean }): Promise<{ ok: boolean; error?: string }> =>
  api('/api/project/reset', { method: 'POST', body: JSON.stringify(body) });

/**
 * Runs a start request. If the API answers 409 `project_exists`, asks for confirmation,
 * resets the previous project's data (keeping the current configuration) and retries once.
 * Resolves null when the user cancels.
 */
export async function runWithProjectReset<T>(
  call: () => Promise<T>, confirmReset: (existing: ProjectExisting) => Promise<boolean>,
): Promise<T | null> {
  try {
    return await call();
  } catch (err) {
    const body = err instanceof ApiError && err.status === 409 ? err.body : null;
    if (!body || body.code !== 'project_exists') throw err;
    const existing = body.existing as ProjectExisting;
    if (!(await confirmReset(existing))) return null;
    const res = await resetProject({ confirm: true, slug: existing.slug, keep_config: true });
    if (res.ok === false) throw new Error(res.error || 'The previous project could not be deleted.');
    return call();
  }
}

// ── Stack Builder ────────────────────────────────────────────────────────────
export const fetchStackSchema = (): Promise<StackSchema> => api<StackSchema>('/api/stack-builder/schema');
export const createStackDraft = (name: string, description: string): Promise<{ status: string; stack_id: string; name: string }> =>
  api('/api/stack-builder/stack/drafts', { method: 'POST', body: JSON.stringify({ name, description }) });
export interface SkillDraft { stack_id: string; skill_id: string; name: string; description: string; request: string; content: string }
export interface SkillValidation { ok: boolean; status: string; stack_id: string; skill_id: string; validation: { valid: boolean; errors: Array<{ code: string; message: string }>; warnings: Array<{ code: string; message: string }>; semantic_summary?: string } }
export const fetchSkillCatalog = (id: string): Promise<{ skills: Array<{ id: string; title: string; content: string; is_definition?: boolean }> }> =>
  api(`/api/stack-builder/skill/catalog?stack_id=${encodeURIComponent(id)}`);
export const skillPrompt = (draft: SkillDraft): Promise<{ prompt: string }> =>
  api('/api/stack-builder/skill/prompt', { method: 'POST', body: JSON.stringify(draft) });
export const generateSkill = (draft: SkillDraft): Promise<{ content: string }> =>
  api('/api/stack-builder/skill/generate', { method: 'POST', body: JSON.stringify(draft) });
export const validateSkill = (draft: SkillDraft, publish = false): Promise<SkillValidation> =>
  api(`/api/stack-builder/skill/validate?publish=${publish}`, { method: 'POST', body: JSON.stringify(draft) });
export const fetchSkillProgress = (): Promise<{ step: string; elapsed: number }> =>
  api('/api/stack-builder/skill/progress');
export const deleteSkill = (stackId: string, skillId: string): Promise<{ status: string }> =>
  api(`/api/stack-builder/skill?stack_id=${encodeURIComponent(stackId)}&skill_id=${encodeURIComponent(skillId)}&confirm=true`,
    { method: 'DELETE' });
export const checkStackIntake = (input: StackIntake): Promise<StackBuildResult> =>
  api('/api/stack-builder/intake/check', { method: 'POST', body: JSON.stringify(input) });
export const submitStackIntake = (input: StackIntake): Promise<StackBuildResult> =>
  api('/api/stack-builder/intake/build', { method: 'POST', body: JSON.stringify(input) });
export const fetchStackBuilderStatus = (): Promise<StackBuilderStatus> => api<StackBuilderStatus>('/api/stack-builder/status');
export const checkStackSpec = (spec: Record<string, unknown>): Promise<{ sufficient: boolean; eligible_for_assessment: boolean; semantic_assessment_required: boolean; missing: StackMissing[]; stack_id: string }> =>
  api('/api/stack-builder/check', { method: 'POST', body: JSON.stringify({ spec }) });
export const buildStack = (spec: Record<string, unknown>): Promise<{ ok: boolean; status?: string; error?: string; run_id?: string; missing?: StackMissing[] }> =>
  api('/api/stack-builder/build', { method: 'POST', body: JSON.stringify({ spec }) });
export const stopStackBuild = (): Promise<{ ok: boolean }> => api('/api/stack-builder/stop', { method: 'POST', body: '{}' });

export const fetchStacks = (): Promise<{ ok: boolean; stacks: StackEntry[]; dir: string }> => api('/api/stack-builder/stacks');
export const refreshStacks = (): Promise<{ ok: boolean; source_errors: Array<{ stack_id: string; error: string }> }> =>
  api('/api/stack-builder/refresh', { method: 'POST', body: '{}' });
export const deleteStack = (id: string): Promise<{ ok: boolean; error?: string }> =>
  api(`/api/stack-builder/stacks/${encodeURIComponent(id)}`, { method: 'DELETE' });
export const importStackDirectory = (directory: string, publish: boolean): Promise<StackBuildResult> =>
  api('/api/stack-builder/packages/directory', { method: 'POST', body: JSON.stringify({ directory, publish }) });
export const uploadStackPackage = (file: File, publish: boolean): Promise<StackBuildResult> =>
  api(`/api/stack-builder/packages/upload?publish=${publish}`, {
    method: 'POST', body: file, headers: { 'Content-Type': 'application/zip' },
  });
export const validateStackPackage = (id: string): Promise<StackBuildResult> =>
  api(`/api/stack-builder/stacks/${encodeURIComponent(id)}/validate`, { method: 'POST' });
export async function downloadStackPackage(id: string): Promise<void> {
  const response = await apiResponse(`/api/stack-builder/stacks/${encodeURIComponent(id)}/download`);
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = `${id}.zip`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}
