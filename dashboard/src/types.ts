export interface MgConfig {
  apiKey: string;
  authEnabled: boolean;
  authCooldownSec: number;
}

declare global {
  interface Window {
    __MG_CONFIG__: MgConfig;
  }
}

export interface PreMigrationUnit {
  unit: string;
  schema?: string;
  objects?: number;
  state: string;
  attempt?: number;
  max_attempts?: number;
  detail?: string;
  report?: string;
}

/** Stack pre-migration submodule progress (one row per generated library). */
export interface PreMigrationSnapshot {
  task: string;
  title?: string;
  state: string;
  current?: string;
  units: PreMigrationUnit[];
}

export interface RunData {
  status: string;
  run_id?: string;
  phase?: string;
  child_pid?: number;
  pid?: number;
  module?: string;
  next_module?: string;
  submodule?: string;
  submodule_title?: string;
  next_submodule?: string;
  started_at?: string;
  updated_at?: string;
  finished_at?: string;
  exit_code?: number | null;
  pre_migration?: PreMigrationSnapshot;
}

export interface StateRemote {
  ok: boolean;
  elapsed_seconds?: number;
  mode?: string;
}

export interface UsageTotals {
  total_tokens?: number;
  input_tokens?: number;
  cache_creation_input_tokens?: number;
  cache_read_input_tokens?: number;
  output_tokens?: number;
  usage_events?: number;
  reported_cost_usd?: number;
  estimated_cost_usd?: number;
}

export interface UsageData {
  total: UsageTotals;
  sonnet?: UsageTotals;
}

export interface ModuleItem {
  name: string;
  title?: string;
  code?: string;
  submodules: SubmoduleItem[];
}

export interface SubmoduleItem {
  name: string;
  title?: string;
  code?: string;
  status?: string;
}

export interface ModulesCompletion {
  ever_started?: number;
  completed?: number;
  pending?: number;
  total?: number;
  not_applicable?: number;
}

export interface OverviewResponse {
  config?: {
    mode?: string;
    target?: string;
    workspace?: string;
    poll_seconds?: number;
  };
  workspace_ok?: boolean;
  /** Changes whenever output/ is wiped by a clean; the page reloads on change. */
  workspace_epoch?: string | null;
  docs_ready?: boolean;
  project_setup?: ProjectSetup | null;
  error?: string;
  state?: {
    remote?: StateRemote;
    data?: RunData;
  };
  logs?: {
    remote?: StateRemote;
    lines?: string[];
  };
  usage?: {
    remote?: StateRemote;
    data?: UsageData;
  };
  modules?: {
    count?: number;
    submodule_count?: number;
    completion?: ModulesCompletion;
    items?: ModuleItem[];
  };
  actions?: ActionRecord[];
  updated_at?: string;
}

export interface ActionRecord {
  timestamp?: string;
  action?: string;
  ok?: boolean;
  error?: string;
  [key: string]: unknown;
}

export interface TargetStackOption {
  id: string;
  label: string;
}

export interface TargetStackConfig {
  active: string;
  active_label?: string;
  available: string[];
  options?: TargetStackOption[];
}

export interface AgentConfig {
  name: string;
  label?: string;
  runner?: string;
  /** AI provider serving the model; existing projects may retain legacy selections. */
  provider?: string;
  model?: string;
  available_runners?: string[];
  /** Providers the user has added (plus the current one, even if it was removed). */
  available_providers?: string[];
  /** Models returned by the agent's provider (no bundled defaults). */
  available_models?: string[];
  provider_ready?: boolean;
}

export interface ProviderInfo {
  label: string;
  ready: boolean;
  message?: string;
  /** Last model ids returned by the provider (empty when never listed). */
  models?: string[];
}

/** AI provider status returned by the API (including legacy providers). No secrets. */
export interface LlmProviderStatus {
  provider: string;
  label: string;
  configured: boolean;
  ready: boolean;
  needs_login: boolean;
  /** dashboard | env | '' */
  source?: string;
  url_source?: string;
  key_source?: string;
  base_url?: string;
  api_key_set?: boolean;
  account?: string;
  method?: string;
  message?: string;
}

export interface LlmProvidersResponse {
  ok: boolean;
  error?: string;
  providers: LlmProviderStatus[];
}

export interface LlmModel {
  id: string;
  label?: string;
  context_window?: number;
}

export interface LlmModelsResponse {
  ok: boolean;
  provider: string;
  models: LlmModel[];
  /** live | cache | none (provider not configured / unreachable) */
  source?: string;
  error?: string;
}

export interface CopilotLoginStart {
  ok: boolean;
  error?: string;
  flow_id?: string;
  user_code?: string;
  verification_uri?: string;
  interval?: number;
  expires_in?: number;
}

export interface CopilotLoginPoll {
  ok: boolean;
  /** pending | authorized | denied | expired | error | unknown */
  status: string;
  message?: string;
  interval?: number;
}

export interface FrontendStyleOption {
  label: string;
  profile: string;
}

export interface ProjectSetup {
  ok?: boolean;
  error?: string;
  name: string;
  slug: string;
  repository: string;
  source_repository?: string;
  source_branch?: string;
  changed?: string[];
  locked?: boolean;
  docs_ready?: boolean;
  missing?: string[];
  start_allowed?: boolean;
  preflight_running?: boolean;
  preflight_blocker?: string;
  /** Start blockers about AI providers/models (not logged in, no model…). */
  ai_errors?: string[];
  active_app?: string;
  profiles_catalog?: Array<{ id: string; display_name: string; slug?: string; architecture: string; role: string; description?: string }>;
  active_app_warning?: string;
}

export interface ConfigResponse {
  ok: boolean;
  target_stack?: TargetStackConfig;
  frontend_style?: {
    enabled?: boolean;
    selected?: string;
    options?: FrontendStyleOption[];
  };
  input_mode?: string;
  agents?: AgentConfig[];
  runners?: Record<string, { available_models?: string[]; default_model?: string }>;
  providers?: Record<string, ProviderInfo>;
  workflow_agents?: Record<string, string | string[]>;
  error?: string;
}

export interface PreflightStatusDocs {
  intake_ready?: boolean;
  ready?: boolean;
  processable?: number;
  count?: number;
  input_dir?: string;
}

export interface PreflightStatusDb {
  no_database_declared?: boolean;
  has_evidence?: boolean;
  file_count?: number;
}

export interface ViabilityDetails {
  level?: string;
  summary?: string;
  reasons?: string[];
  recommendations?: string[];
  requires_human_review?: string[];
}

export interface PreflightStatusContext {
  exists?: boolean;
  strategy?: string;
  viability_level?: string;
  viability_details?: ViabilityDetails;
  locked?: boolean;
}

export interface PreflightStatusLegacy {
  exists?: boolean;
}

export interface PreflightStatusOp {
  status?: string;
  operation?: string;
  message?: string;
  error?: string;
  can_migrate?: boolean;
  viability_level?: string;
  was_cached?: boolean;
  imports?: Array<{ source: string; destination: string }>;
  destination?: string;
  queued?: boolean;
  started_at?: number;
  updated_at?: number;
  finished_at?: number;
  [key: string]: unknown;
}

export interface PreflightStatus {
  ok?: boolean;
  error?: string;
  docs: PreflightStatusDocs;
  db: PreflightStatusDb;
  context: PreflightStatusContext;
  legacy_code: PreflightStatusLegacy;
  analysis?: AnalysisAvailability;
  op?: PreflightStatusOp;
}

export interface PreflightOpStatus {
  status?: string;
  operation?: string;
  message?: string;
  error?: string;
  label?: string;
  percent?: number;
  messages?: string[];
  can_migrate?: boolean;
  viability_level?: string;
  was_cached?: boolean;
  imports?: Array<{ source: string; destination: string }>;
  destination?: string;
  queued?: boolean;
  started_at?: number;
  updated_at?: number;
  finished_at?: number;
  [key: string]: unknown;
}

export interface StartTargetResponse {
  is_running?: boolean;
  has_target?: boolean;
  mode?: string;
  module_title?: string;
  submodule_title?: string;
}

export interface RunSummaryResponse {
  available?: boolean;
  manual_stop?: boolean;
  terminal_status?: string;
  module?: string;
  submodule?: string;
  run_id?: string;
  log_path?: string;
  elapsed_seconds?: number;
  failure?: {
    phase?: string;
    agent?: string;
    /** `output_git` when the run failed on an output preflight (fixable in Configuration). */
    kind?: string;
    message?: string;
    log_path?: string;
    cause?: {
      category?: string;
      side?: string;
      title?: string;
      hint?: string;
      detail?: string;
      http_status?: number | null;
      model?: string;
      evidence_file?: string;
    };
  };
  steps?: Array<{ name?: string; status?: string }>;
  [key: string]: unknown;
}

export interface ProgressionStatus {
  in_decision_point?: boolean;
  is_auto?: boolean;
  is_running?: boolean;
  run_id?: string;
  module?: string;
  submodule?: string;
  current_run_id?: string;
  completed_submodule?: string;
  completed_module?: string;
  next_pending?: string;
  [key: string]: unknown;
}

export interface AbortRecord {
  module?: string;
  submodule?: string;
  scope?: string;
  [key: string]: unknown;
}

// ── Submodule traceability (/api/traceability) ──
export type SubmoduleState = 'completed' | 'running' | 'blocked' | 'failed' | 'stopped' | 'in_progress' | 'pending' | 'not_applicable';
export interface TraceRun {
  run_id: string; status: string; started_at?: string; finished_at?: string; elapsed_seconds?: number;
  module: string; submodule: string; failure_step: string; failure_message: string;
}
export interface TraceSubmodule {
  title: string; stem: string; state: SubmoduleState; steps: Record<string, boolean>;
  runs: number; last_run: TraceRun | null; has_log: boolean; note: string;
}
export interface TraceSnapshot {
  generated_at?: string; archive_id?: string; archived_at?: string; reason?: string; error?: string;
  steps: string[]; totals: Partial<Record<SubmoduleState, number>>;
  modules: Array<{ title: string; directory: string; submodules: TraceSubmodule[] }>;
  runs: TraceRun[];
}
export interface TraceArchive { archive_id: string; archived_at?: string; reason: string; totals: Partial<Record<SubmoduleState, number>>; runs: number }
export interface TraceabilityResponse { current: TraceSnapshot; archives: TraceArchive[] }

// ── Code analysis (Code2Doc) ─────────────────────────────────────────────────
export interface AnalysisAvailability {
  state: 'docs' | 'code' | 'none';
  docs: boolean;
  code: boolean;
  code_path: string;
  can_start: boolean;
  reason: string;
}

export interface AnalysisStep {
  id: string;
  title: string;
  goal: string;
  status: 'pending' | 'running' | 'passed' | 'failed' | 'stopped';
  done: number;
  total: number;
  current: string;
  error: string;
}

export interface AnalysisState {
  status: string;
  run_id: string;
  steps: AnalysisStep[];
  published: boolean;
  resumed?: boolean;
  language: string;
  errors: string[];
  started_at: string;
  finished_at: string;
}

export interface AgentInfo { name?: string; runner: string; provider: string; model: string; errors: string[] }

export interface AnalysisStatus {
  ok: boolean;
  availability: AnalysisAvailability;
  state: AnalysisState;
  running: boolean;
  can_resume?: boolean;
  agent: AgentInfo;
}

// ── Log kinds ────────────────────────────────────────────────────────────────
export type LogKind = 'migration' | 'analysis' | 'stack-builder';
export interface LogKindInfo { id: LogKind; label: string; latest: { run_id?: string; status?: string } }

// ── Stack Builder ────────────────────────────────────────────────────────────
export interface StackField { key: string; label: string; required: boolean; kind: 'text' | 'textarea' | 'select'; help: string; options?: string[] }
export interface StackStorage {
  catalog_path: string; configuration_path: string; import_roots: string[];
  last_directory: string; persistence_note: string;
}
export interface StackSchema {
  ok: boolean;
  fields: StackField[];
  validator_fields: string[];
  stacks: Record<string, string>;
  draft_stacks: Record<string, { name: string; description: string }>;
  agent: AgentInfo;
  storage: StackStorage;
  protocol_version: number;
  intake: {
    guide: string; formats: string[]; max_information_bytes: number; max_upload_bytes: number;
    max_files: number; security_policy_version: number; security_reference: string; security_note: string;
  };
}
export interface StackIntake { name: string; text: string; files: Array<{ name: string; content_base64: string }> }
export interface StackMissing { field: string; why?: string; question?: string; message?: string }
export interface StackIssue { code: string; message: string }
export interface StackValidation {
  valid: boolean; stack_id: string; errors: StackIssue[]; warnings: StackIssue[];
  checks?: string[]; validation_level: 'static'; runtime_verified: false;
}
export interface StackBuildResult {
  run_id?: string;
  status: 'idle' | 'ready' | 'running' | 'needs_input' | 'invalid' | 'registered' | 'validated' | 'failed' | 'stopped';
  stack_id?: string;
  missing?: StackMissing[];
  inferred?: Array<Record<string, unknown> | string>;
  validation?: StackValidation | null;
  errors?: string[];
  started_at?: string;
  finished_at?: string;
  phase?: string;
  ok?: boolean;
  error?: string;
  message?: string;
  queued?: boolean;
}
export interface StackBuilderStatus { ok: boolean; result: StackBuildResult; running: boolean }

/** Report of a previous project's data (GET /api/project/existing and the 409 `existing` payload). */
export interface ProjectExisting {
  has_data: boolean;
  migration_output: boolean;
  analysis_output: boolean;
  slug: string;
  name: string;
  configured: { name: string; slug: string };
  items: string[];
  conflict?: boolean;
  running?: boolean;
}

/** One entry of the stack catalog (GET /api/stack-builder/stacks). */
export interface StackEntry {
  id: string; name: string; dir: string; builtin: boolean; generated: boolean;
  active: boolean; deletable: boolean; valid: boolean; errors: string[];
  origin: string; validation_level: string; runtime_verified: false; warnings: StackIssue[];
}
