/**
 * Hand-written TypeScript types copied from OpenAPI schemas in docs/openapi.json,
 * runtime narrowing helpers, and control flow type guards.
 */

import { ApiError } from "./client";

// ============================================================================
// Runtime Narrowing Helpers
// ============================================================================

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function asString(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

export function asNumber(value: unknown, fallback = 0): number {
  return typeof value === "number" && !Number.isNaN(value) ? value : fallback;
}

export function parse<T>(value: unknown, guard: (v: unknown) => v is T, what: string): T {
  if (guard(value)) {
    return value;
  }
  throw new ApiError(`unexpected response shape: ${what}`);
}

// ============================================================================
// Core Schemas from docs/openapi.json
// ============================================================================

export type ProjectStageKey = "planning" | "coder" | "tester" | "reviewer";

export interface ProjectPermissionsConfig {
  workspace_scope: "repo_only" | "repo_and_docs" | "custom";
  allow_external_dirs: boolean;
  terminal_sandbox: "workspace_write" | "read_only" | "unrestricted";
  network_access: boolean;
  enforce_git_hooks: boolean;
}

export interface ProjectItem {
  id: string;
  name: string;
  repo_path: string;
  base_branch: string;
  created_at: string;
  onboarding_status?: string | undefined;
  is_existing_codebase?: boolean | undefined;
  is_prepared?: boolean | undefined;
  auto_pilot?: boolean | undefined;
  execution_policy?: "turbo" | "manual" | undefined;
  model_preference?: string | null | undefined;
  reviewer_preference?: string | null | undefined;
  stage_models?: Partial<Record<ProjectStageKey, string>> | Record<string, string> | undefined;
  permissions?: ProjectPermissionsConfig | undefined;
}

export type ProjectItemResponse = ProjectItem;

export interface CreateProjectRequest {
  name: string;
  repo_path: string;
  base_branch?: string;
}

export interface PatchProjectRequest {
  name?: string | undefined;
  auto_pilot?: boolean | undefined;
  execution_policy?: "turbo" | "manual" | undefined;
  model_preference?: string | null | undefined;
  reviewer_preference?: string | null | undefined;
  stage_models?: Record<string, string> | undefined;
  permissions?: ProjectPermissionsConfig | undefined;
  safety?: SafetyModesConfig | undefined;
}

export type ModuleKind = "CODE" | "TEST" | "DOCS" | "SPIKE" | "INFRA";
export type ModuleStatus =
  | "PENDING"
  | "RUNNING"
  | "PASSED"
  | "FAILED"
  | "BLOCKED"
  | "SKIPPED";

export interface ModuleSummary {
  id: string;
  order_index: number;
  title: string;
  status: string;
  code_attempts: number;
  kind: string;
}

export type ModuleRow = ModuleSummary;

export interface ProjectStateResponse {
  run_state: string;
  run_version: number;
  current_module_id: string | null;
  auto_pilot: boolean;
  pause: Record<string, unknown> | null;
  last_event_seq: number;
  modules: ModuleSummary[];
}

export type RunStateResponse = ProjectStateResponse;

export interface CommandResponse {
  ok: boolean;
  state: string;
  message: string;
}

export type CommandResult = CommandResponse;

export interface PlanProblemModel {
  code: string;
  message: string;
  module_index: number | null;
}

export interface PlanDependencySummary {
  module_id: string;
  depends_on_module_id: string;
}

export interface PlanModuleSummary {
  id: string;
  order_index: number;
  title: string;
  kind: ModuleKind;
  status: ModuleStatus;
  description: string;
  acceptance_criteria?: string[];
  allowed_paths?: string[];
  allowed_dependencies?: string[];
  risk_tags?: string[];
}

export interface PlanStatusResponse {
  state?: string | null;
  modules?: PlanModuleSummary[];
  dependencies?: PlanDependencySummary[];
  problems?: PlanProblemModel[];
}

export type PlanResponse = PlanStatusResponse;

export type ProposalKind = "RULE" | "TUNING" | "DEPENDENCY_UPDATE";
export type ProposalStatus = "PENDING" | "APPROVED" | "REJECTED";

export interface ProposalView {
  id: string;
  project_id: string;
  kind: ProposalKind;
  text: string;
  reason: string;
  scope: string;
  source_event: string;
  status: ProposalStatus;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface ProbeResult {
  name: string;
  ok: boolean;
  detail: string;
  version?: string | null;
}

export interface BudgetStatus {
  spent_today: number;
  budget: number | null;
  remaining: number | null;
  share_used: number;
  warn: boolean;
}

export interface FileDiff {
  path: string;
  old_content: string | null;
  new_content: string | null;
  truncated: boolean;
}

export interface ModuleDiffResponse {
  module_id: string;
  files: FileDiff[];
  truncated: boolean;
}

export interface HaltReportResponse {
  path: string;
  content: string;
}

export interface AttemptView {
  id: string;
  module_id: string;
  number: number;
  ladder_level: number;
  passed: boolean | null;
  failure_class: string | null;
  failure_fingerprint: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface GateResultView {
  id: string;
  attempt_id: string;
  gate: string;
  status: string;
  duration_ms: number;
  findings_json: Record<string, unknown>[];
  output_excerpt: string;
}

export interface BrainTreeResponse {
  files: string[];
}

export interface BrainFileResponse {
  path: string;
  content: string;
  truncated: boolean;
}

export type RuleSource = "user" | "approved-proposal";

export interface Rule {
  rule_id: string;
  text: string;
  source: RuleSource;
  scope?: string;
  reason?: string;
  added: string;
}

export interface RulesResponse {
  rules: Rule[];
  malformed: string[];
}

export interface CreateRuleRequest {
  text: string;
  scope?: string;
  reason?: string;
}

export type AdrStatus = "PROPOSED" | "ACCEPTED" | "SUPERSEDED" | "REJECTED";

export interface AdrDoc {
  key: string;
  title: string;
  date: string;
  status?: AdrStatus;
  supersedes?: string | null;
  body_markdown?: string;
  enforce?: Record<string, unknown>;
}

export interface AdrDetail {
  key: string;
  title: string;
  date: string;
  markdown: string;
  status?: AdrStatus;
  supersedes?: string | null;
  body_markdown?: string;
  enforce?: Record<string, unknown>;
}

export type ArrStatus = "OPEN" | "APPROVED" | "REJECTED";

export interface ArrView {
  id: string;
  project_id: string;
  kind: "contract" | "adr";
  title: string;
  target: string;
  justification: string;
  proposed_diff: string;
  module_id: string | null;
  status: ArrStatus;
  created_at: string;
  decided_at: string | null;
  decision_note: string | null;
}

export interface CreateArrRequest {
  title: string;
  kind: "contract" | "adr";
  target: string;
  justification: string;
  proposed_diff: string;
  module_id?: string | null;
}

export interface ArrActionRequest {
  note?: string;
}

export interface ContextResponse {
  text: string;
  tokens: number;
  sha256: string;
  sections: SectionReportModel[];
  over_budget: boolean;
}

export interface SectionReportModel {
  name: string;
  priority: number;
  tokens: number;
  truncated: boolean;
  dropped: boolean;
}

export interface QueryRequestBody {
  question: string;
}

export interface PathRequestBody {
  source: string;
  target: string;
}

export interface ExplainRequestBody {
  symbol: string;
}

export interface QueryResult {
  ok: boolean;
  text: string;
  truncated: boolean;
  exit_code?: number | null;
}

export interface PrivacyConfig {
  local_only?: boolean;
  acknowledged_providers?: string[];
}

export interface RouteEntry {
  provider: string;
  model: string;
  custom?: boolean;
  fallback_provider?: string | null;
  fallback_model?: string | null;
}

export interface PutRoutesRequest {
  routes: Record<string, RouteEntry>;
}

export interface PutSecretRequest {
  value: string;
}

export interface PutPriorityRequest {
  priority: string[];
}

export interface ProviderBrand {
  id: string;
  label: string;
  keyless: boolean;
  local: boolean;
  key_set: boolean;
  models: number;
  status: string;
  fetched_at: string | null;
}

export interface CatalogModel {
  id: string;
  provider: string;
  context_window: number | null;
  input_price_per_mtok: number | null;
  output_price_per_mtok: number | null;
  tags: string[];
}

export interface CatalogResponse {
  brands: ProviderBrand[];
  models: CatalogModel[];
}

export interface ModelUsageRow {
  provider: string;
  model: string;
  tokens_in: number;
  tokens_out: number;
  calls: number;
  cost_usd: number;
  last_used_at: string | null;
}

export interface UsageTotals {
  tokens_in: number;
  tokens_out: number;
  calls: number;
  cost_usd: number;
}

export interface ProjectUsageResponse {
  by_model: ModelUsageRow[];
  items: ModelUsageRow[];
  totals: UsageTotals;
  spent_today_usd: number;
  daily_budget_usd: number | null;
}

export interface FolderInspection {
  exists: boolean;
  is_empty: boolean;
  file_count: number;
  truncated: boolean;
  has_git: boolean;
  languages: Record<string, number>;
  manifests: string[];
  size_bytes: number;
  requires_approval: boolean;
}

export interface PickFolderResponse {
  cancelled: boolean;
  path: string | null;
}

export interface AddRootResponse {
  added: string;
  roots: string[];
}

export interface ApproveAnalysisRequest {
  init_git: boolean;
  initial_commit: boolean;
}

export interface ApproveAnalysisResponse {
  status: string;
}

export type AnalysisStatus =
  | "pending_approval"
  | "analyzing"
  | "ready"
  | "failed";

export interface AnalysisState {
  status: AnalysisStatus;
  inspection: FolderInspection;
  summary_markdown: string | null;
  error_code: string | null;
  tool_checks?: ToolCheckRecord[];
  brain_ready?: boolean;
  repomap_tokens?: number;
  codemap_nodes?: number;
  codemap_edges?: number;
  deepening_in_background?: boolean;
  retrieval_indexed_files?: number;
  co_change_edges?: number;
}

export interface ChatSession {
  id: string;
  title: string;
  provider: string | null;
  model: string | null;
  created_at: string;
  updated_at: string;
  active_job?: boolean;
  active_job_started_at?: string | null | undefined;
}

export type ChatRole = "user" | "assistant" | "system";

export interface ChatMessage {
  id: string;
  role: ChatRole;
  content: string;
  provider: string | null;
  model: string | null;
  used_fallback: boolean;
  tokens_in: number;
  tokens_out: number;
  tokens_cache_read?: number | undefined;
  tokens_cache_write?: number | undefined;
  cache_hit_ratio?: number | undefined;
  cache_savings_usd?: number | undefined;
  active_tier?: string | null | undefined;
  tiers_used?: string[] | undefined;
  runner_kind?: string | null | undefined;
  quota_5h_used_pct?: number | null | undefined;
  quota_7d_used_pct?: number | null | undefined;
  created_at: string;
}

export interface SendMessageResponse {
  user_message: ChatMessage;
  assistant_message: ChatMessage | null;
  system_message: ChatMessage | null;
  verification?: TaskLoopSummary | null;
}

export interface CreateChatRequest {
  title?: string;
}

export interface RenameChatRequest {
  title: string;
}

export interface DeleteChatResponse {
  deleted: boolean;
}

export type AutonomyMode =
  | "strict_architect"
  | "collaborative_partner"
  | "silent_autopilot";

export interface InceptionStartRequest {
  spec: string;
  mode?: AutonomyMode;
  deep?: boolean;
}

export interface InceptionResultResponse {
  status: string;
  notes?: string[];
  report?: Record<string, unknown> | null;
  lock_path?: string | null;
  adr_keys?: string[];
  footprint?: Record<string, unknown> | null;
  pending_forks?: Record<string, unknown>[];
}

export interface InceptionStatusResponse {
  forks?: Record<string, unknown>[];
  answers?: Record<string, unknown>[];
  report?: Record<string, unknown> | null;
}

export interface InceptionAnswerRequest {
  fork_id: string;
  option_id: string;
  note?: string;
}

export interface DecomposeResponse {
  plan: Record<string, unknown>;
  problems?: PlanProblemModel[];
}

export interface ContractTestFileModel {
  path: string;
  content: string;
}

export interface ContractTestGenRequest {
  stack?: "python-pytest" | "ts-vitest" | null;
}

export interface ContractTestsResponse {
  module_order: number;
  files?: ContractTestFileModel[];
}

export interface PreviewPromptResponse {
  text: string;
  tokens: number;
  sha256: string;
  truncated_sections?: string[];
}

export interface SliceProposeRequest {
  reason: string;
}

export interface SliceProposalResponse {
  parent_id: string;
  children: Record<string, unknown>[];
  reasons?: string[];
}

export interface SliceApplyRequest {
  parent_id?: string | null;
  children: Record<string, unknown>[];
  reasons?: string[];
}

export interface SliceApplyResponse {
  module_ids?: string[];
}

export interface ApproveProposalRequest {
  text?: string | null;
  scope?: string | null;
}

export interface RejectProposalRequest {
  note?: string;
}

export interface ProposeArchiveRequest {
  count: number;
}

export interface ProposeRequestBody {
  ecosystem: "pypi" | "npm";
  name: string;
  purpose: string;
  project_id?: string | null;
}

export interface MaintRequestBody {
  project_id: string;
  update_proposal_id: string;
}

export interface RefreshRequestBody {
  force?: boolean;
  project_id?: string | null;
}

export interface RefreshModelsRequest {
  provider?: string | null;
  force?: boolean;
}

export interface TestLLMRequest {
  provider: string;
  model: string;
}

export interface ModulePatchRequest {
  title?: string | null;
  description?: string | null;
  kind?: ModuleKind | null;
  complexity?: "S" | "M" | "L" | null;
  acceptance_criteria?: string[] | null;
  allowed_paths?: string[] | null;
  allowed_dependencies?: string[] | null;
  risk_tags?: string[] | null;
}

export interface ToggleAutoPilotRequest {
  enabled: boolean;
  confirm?: boolean;
}

export interface WhisperRequest {
  text: string;
}

export interface ForcePassRequest {
  reason: string;
}

export interface SkipModuleRequest {
  reason: string;
}

export interface RetryFromLevelRequest {
  level: number;
}

export interface TimeMachineRequest {
  level?: number | null;
  edited_spec?: Record<string, unknown> | null;
}

export interface EditModuleRequest {
  patch: Record<string, unknown>;
}

// ============================================================================
// M15 Schemas: Safety, Coding CLI Catalog, Custom Endpoints & Flight Recorder
// ============================================================================

export interface SafetyModesConfig {
  mutation_mode: "off" | "warn" | "block";
  red_team: "off" | "advisory" | "block_high";
  visual_gate: "off" | "auto" | "on";
  strict_mode: boolean;
}

export type DoctorStatus = "OK" | "WARN" | "FAIL";

export interface NormalizedDoctorCheck {
  check: string;
  status: DoctorStatus;
  cause?: string | undefined;
  fix_command?: string | undefined;
  id?: string | undefined;
  group?: string | undefined;
}

export interface DoctorFixOutcome {
  check_id: string;
  applied: boolean;
  message: string;
}

export interface DoctorReportNormalized {
  ok: boolean;
  overall?: DoctorStatus | undefined;
  counts?: Record<string, number> | undefined;
  checks: NormalizedDoctorCheck[];
  outcomes?: DoctorFixOutcome[] | undefined;
}

export interface CliSetupStep {
  step_number: number;
  title: string;
  description: string;
  command: string;
  verification_hint: string;
}

export interface CliToolModelOption {
  id: string;
  display_name: string;
  provider: string;
  brand: string;
  context_window: number;
  input_price_per_mtok: number;
  output_price_per_mtok: number;
  recommended?: boolean | undefined;
}

export interface CliToolEntry {
  tool_id: string;
  display_name: string;
  brand: string;
  binary_names: string[];
  installed: boolean;
  resolved_path: string | null;
  version: string | null;
  default_model: string;
  available_models: CliToolModelOption[];
  setup_steps: CliSetupStep[];
  docs_url: string;
  env_var_name: string;
  auth_mode?: string | undefined;
  requires_api_key?: boolean | undefined;
  is_custom?: boolean | undefined;
}

export type ExecutionMode = "cli" | "direct_api" | "hybrid";

export interface ExecutionModePreflight {
  mode: ExecutionMode;
  global_mode: ExecutionMode;
  source: "project" | "global";
  ready: boolean;
  status: "ready" | "action_required";
  summary: string;
  missing_requirements: string[];
  configured_api_providers: string[];
  available_cli_providers: string[];
  available_worker_adapters: string[];
  active_cli_provider: string | null;
  active_coder_tool: string | null;
  active_reviewer_tool: string | null;
}

export interface GlobalExecutionModeResponse {
  mode: ExecutionMode;
  available_modes: ExecutionMode[];
  configured_api_providers: string[];
  available_cli_providers: string[];
}

export interface ProjectExecutionModeResponse {
  project_id: string;
  mode: ExecutionMode;
  global_mode: ExecutionMode;
  source: "project" | "global";
  cli_provider: string | null;
  preflight: ExecutionModePreflight;
}

export interface UpdateProjectExecutionModeRequest {
  mode?: ExecutionMode | null | undefined;
  use_global?: boolean | undefined;
  cli_provider?: string | null | undefined;
}

export interface CustomCliItem {
  tool_id: string;
  name: string;
  display_name: string;
  command: string[];
  prompt_via: "arg" | "stdin" | "file";
  cwd_mode: "process_cwd";
  version_args: string[];
  quota_patterns: string[];
  auth_patterns: string[];
  timeout_s: number;
  default_model: string;
  compatible_providers: string[];
  docs_url: string;
  env_var_name: string;
  requires_api_key: boolean;
  raw_toml: string;
  installed?: boolean | undefined;
  resolved_path?: string | null | undefined;
  version?: string | null | undefined;
  registered_in_registry?: boolean | undefined;
}

export interface CustomCliListResponse {
  items: CustomCliItem[];
  errors: string[];
}

export interface CreateCustomCliRequest {
  name?: string | undefined;
  display_name?: string | null | undefined;
  command?: string[] | undefined;
  prompt_via?: "arg" | "stdin" | "file" | undefined;
  cwd_mode?: "process_cwd" | undefined;
  version_args?: string[] | undefined;
  quota_patterns?: string[] | undefined;
  auth_patterns?: string[] | undefined;
  timeout_s?: number | undefined;
  default_model?: string | undefined;
  compatible_providers?: string[] | undefined;
  docs_url?: string | undefined;
  env_var_name?: string | undefined;
  requires_api_key?: boolean | undefined;
  raw_toml?: string | null | undefined;
}

export interface CreateCustomCliResponse {
  created: boolean;
  manifest_path: string;
  item: CustomCliItem;
  tool: CliToolEntry;
}

export interface DeleteCustomCliResponse {
  deleted: boolean;
  tool_id: string;
}

export interface CustomCliTestResult {
  tool_id: string;
  ok: boolean;
  detail: string;
  version: string | null;
  resolved_path: string | null;
  probe_command: string[];
  dispatch_preview: string[];
  prompt_via: string;
}

export interface CliToolSyncModelsResponse {
  tool_id: string;
  sync_source: string;
  models: CliToolModelOption[];
  synced_at: string;
}

export interface CliToolCatalogResponse {
  tools: CliToolEntry[];
  synced_at: string;
}

export interface CliToolVerifyResponse {
  tool: CliToolEntry;
  ready: boolean;
  diagnostic: string;
}

export interface ProjectCliWorkerConfig {
  project_id: string;
  active_tool_id: string;
  active_model_id: string;
  auto_sync_models: boolean;
  reviewer_tool_id?: string | null | undefined;
  reviewer_model_id?: string | null | undefined;
  updated_at?: string | undefined;
}

export interface CustomEndpointRegisterPayload {
  provider: string;
  base_url: string;
  model_id: string;
  display_name?: string | undefined;
  context_window?: number | undefined;
  input_price_per_mtok?: number | undefined;
  output_price_per_mtok?: number | undefined;
}

export interface CustomEndpointRegisterResponse {
  registered: boolean;
  model: CatalogModel;
  base_url: string;
}

export interface FlightLogEntryDTO {
  seq: number;
  ts: string;
  source: "backend" | "frontend" | "worker" | "tauri" | "lifecycle";
  category: string;
  level: "DEBUG" | "INFO" | "WARN" | "ERROR";
  component: string;
  message: string;
  detail: Record<string, unknown>;
  duration_ms?: number | null | undefined;
}

export interface FlightLogListResponse {
  session_id: string;
  entries: FlightLogEntryDTO[];
  counts_by_level: Record<string, number>;
}

export interface FlightSessionReportDTO {
  session_id: string;
  started_at: string;
  ended_at: string;
  uptime_s: number;
  total_events: number;
  counts_by_level: Record<string, number>;
  counts_by_category: Record<string, number>;
  ui_clicks: number;
  http_requests: number;
  http_errors: number;
  unhandled_errors: Array<Record<string, unknown>>;
  report_json_path: string;
  report_md_path: string;
}

export interface ErrorEventRecordDTO {
  id: string;
  ts: string;
  source: string;
  level: string;
  category: string;
  component: string;
  message: string;
  error_code: string | null;
  http_status: number | null;
  detail: Record<string, unknown>;
  resolved: boolean;
}

export interface ErrorEventCreateRequest {
  source: string;
  level?: string;
  category: string;
  component: string;
  message: string;
  error_code?: string | null;
  http_status?: number | null;
  detail?: Record<string, unknown>;
}

export interface ErrorEventListResponse {
  events: ErrorEventRecordDTO[];
  unresolved_count: number;
  total_count: number;
}

export interface ErrorEventClearResponse {
  cleared: number;
  unresolved_count: number;
}

export interface PrepareProjectRequest {
  init_git?: boolean;
  initial_commit?: boolean;
  force?: boolean;
}

export interface PrepareProjectStatusResponse {
  project_id: string;
  status: string;
  is_prepared: boolean;
  stage: string;
  detail: string;
  error_code: string | null;
  summary_markdown: string | null;
  tool_checks?: ToolCheckRecord[];
  brain_ready?: boolean;
  repomap_tokens?: number;
  codemap_nodes?: number;
  codemap_edges?: number;
  deepening_in_background?: boolean;
  retrieval_indexed_files?: number;
  co_change_edges?: number;
}

export interface SelfUpdateTriggerRequest {
  auto_restart?: boolean;
  no_lock_wait?: boolean;
}

export interface SelfUpdateTriggerResponse {
  accepted: boolean;
  pid: number;
  log_path: string;
  script: string;
  message: string;
}

// ============================================================================
// Type Guards Driving Control Flow
// ============================================================================

export function isRunStateResponse(v: unknown): v is RunStateResponse {
  if (!isRecord(v)) return false;
  return (
    typeof v.run_state === "string" &&
    typeof v.run_version === "number" &&
    (v.current_module_id === null || typeof v.current_module_id === "string") &&
    typeof v.auto_pilot === "boolean" &&
    typeof v.last_event_seq === "number" &&
    Array.isArray(v.modules)
  );
}

export function isCommandResult(v: unknown): v is CommandResult {
  if (!isRecord(v)) return false;
  return (
    typeof v.ok === "boolean" &&
    typeof v.state === "string" &&
    typeof v.message === "string"
  );
}

export function isPlanResponse(v: unknown): v is PlanResponse {
  if (!isRecord(v)) return false;
  if ("modules" in v && v.modules !== undefined && !Array.isArray(v.modules)) {
    return false;
  }
  if ("dependencies" in v && v.dependencies !== undefined && !Array.isArray(v.dependencies)) {
    return false;
  }
  if ("problems" in v && v.problems !== undefined && !Array.isArray(v.problems)) {
    return false;
  }
  return true;
}

export function isProposalView(v: unknown): v is ProposalView {
  if (!isRecord(v)) return false;
  return (
    typeof v.id === "string" &&
    typeof v.project_id === "string" &&
    typeof v.kind === "string" &&
    typeof v.text === "string" &&
    typeof v.reason === "string" &&
    typeof v.status === "string"
  );
}

export function isModuleRow(v: unknown): v is ModuleRow {
  if (!isRecord(v)) return false;
  return (
    typeof v.id === "string" &&
    typeof v.order_index === "number" &&
    typeof v.title === "string" &&
    typeof v.status === "string" &&
    typeof v.code_attempts === "number" &&
    typeof v.kind === "string"
  );
}

export function isProbeResult(v: unknown): v is ProbeResult {
  if (!isRecord(v)) return false;
  return (
    typeof v.name === "string" &&
    typeof v.ok === "boolean" &&
    typeof v.detail === "string"
  );
}

export function isBudgetStatus(v: unknown): v is BudgetStatus {
  if (!isRecord(v)) return false;
  return (
    typeof v.spent_today === "number" &&
    (v.budget === null || typeof v.budget === "number") &&
    (v.remaining === null || typeof v.remaining === "number") &&
    typeof v.share_used === "number" &&
    typeof v.warn === "boolean"
  );
}

// ============================================================================
// V5 Harness (Verified UPDATE + Staged Apply / Rollback)
// ============================================================================

export interface HarnessReviewIssue {
  severity: "blocking" | "warning";
  file: string | null;
  line: number | null;
  description: string;
}

export interface HarnessReviewVerdict {
  approved: boolean;
  blocking_issues: HarnessReviewIssue[];
  non_blocking_notes: string[];
  reviewer_model: string;
  cross_family: boolean;
  risk_level?: "LOW" | "MEDIUM" | "HIGH";
}

export interface HarnessChangeResult {
  accepted: boolean;
  unified_diff: string;
  files_touched: string[];
  verification_summary: string;
  assistant_summary: string;
  attempts: number;
  review_verdict: HarnessReviewVerdict | null;
  halt_report: string | null;
}

export interface HarnessAskResponse {
  answer: string;
}

export interface HarnessUpdateRequest {
  prompt: string;
  session_key?: string;
  mode?: "auto" | "ask" | "update";
  target_files?: string[];
  acceptance_criteria?: string;
  max_attempts?: number;
  stage_in_worktree?: boolean;
  task_id?: string | null;
}

export interface HarnessUpdateResponse {
  resolved_mode: "ask" | "update";
  stage_id: string | null;
  change_result: HarnessChangeResult | null;
  ask_response: HarnessAskResponse | null;
}

export interface StagedActionRequest {
  stage_id: string;
}

export interface StagedActionResponse {
  stage_id: string;
  status: "staged" | "applied" | "rolled_back";
  files_touched: string[];
}

// ============================================================================
// V6 Autonomous Brain: Deep Analysis, Unified Profile, Task Loop & Auto-Build
// ============================================================================

export type ToolCheckStatus =
  | "passed"
  | "repaired"
  | "warnings"
  | "degraded"
  | "not_installed";

export interface ToolCheckRecord {
  tool_id: string;
  category: "codemap" | "lint" | "typecheck" | "security" | "brain";
  status: ToolCheckStatus;
  summary: string;
  findings_count: number;
  duration_ms: number;
  repair_attempted: boolean;
  repair_note: string | null;
  command_preview: string | null;
}

export interface DiscoveredVerifySuite {
  subproject_root: string;
  language: string;
  lint_cmds: string[][];
  type_cmds: string[][];
  test_cmds: string[][];
  build_cmds: string[][];
}

export interface DeepAnalysisReport {
  project_id: string;
  analyzed_at: string;
  commit_sha: string;
  codemap_provider: string;
  codemap_nodes: number;
  codemap_edges: number;
  repomap_tokens: number;
  repomap_files: number;
  verify_suites: DiscoveredVerifySuite[];
  tool_checks: ToolCheckRecord[];
  brain_artifacts_verified: Record<string, boolean>;
  brain_llm_synthesized: boolean;
  self_check_passed: boolean;
  self_check_notes: string[];
}

export interface GateCheckSummary {
  stage: string;
  tool: string;
  passed: boolean;
  duration_ms: number;
  error_excerpt: string | null;
}

export interface TaskStageEvent {
  stage:
    | "discovering"
    | "compiling_prompt"
    | "dispatching_worker"
    | "verifying"
    | "retrying_fix"
    | "updating_brain"
    | "completed"
    | "halted";
  attempt: number;
  max_attempts: number;
  message: string;
  detail?: Record<string, unknown>;
}

export interface PendingRetryTicketDTO {
  ticket_id: string;
  project_id: string;
  chat_id: string;
  user_prompt: string;
  failed_stage: string;
  error_code: string;
  error_output: string;
  files_changed: string[];
  attempt_number: number;
  tokens_in_so_far: number;
  tokens_out_so_far: number;
  suggested_action: string;
  created_at: string;
  status: "pending" | "approved_retried" | "aborted";
}

export interface RetryApprovalRequest {
  ticket_id: string;
  decision: "retry" | "abort";
  additional_guidance?: string | null | undefined;
}

export interface TaskLoopSummary {
  status: string;
  attempts: number;
  max_attempts: number;
  files_changed: string[];
  unified_diff: string;
  gate_results: GateCheckSummary[];
  worker_tool: string;
  active_tier?: TierKey | undefined;
  tiers_used?: string[] | undefined;
  runner_kind?: string | undefined;
  prompt_tokens_estimated: number;
  raw_log_tokens: number;
  sliced_log_tokens: number;
  brain_updated: boolean;
  halt_reason: string | null;
  gear_used?: string | undefined;
  tier0_autofix_saves?: number | undefined;
  need_context_count?: number | undefined;
  diff_coverage_pct?: number | null | undefined;
  flakes_quarantined?: number | undefined;
  estimated_cost_usd?: number | undefined;
  retry_ticket?: PendingRetryTicketDTO | null | undefined;
}

export type TierKey =
  | "tier1_architect"
  | "tier2_coder"
  | "tier3_reviewer"
  | "tier4_fast";

export interface TierModelSlot {
  provider: string;
  model: string;
  tool_id?: string | null | undefined;
}

export interface ModelTiersProfile {
  tier1_architect: TierModelSlot;
  tier2_coder: TierModelSlot;
  tier3_reviewer: TierModelSlot;
  tier4_fast: TierModelSlot;
}

export interface PartialModelTiers {
  tier1_architect?: TierModelSlot | null | undefined;
  tier2_coder?: TierModelSlot | null | undefined;
  tier3_reviewer?: TierModelSlot | null | undefined;
  tier4_fast?: TierModelSlot | null | undefined;
}

export interface ProjectModelTiersResponse {
  project_id: string;
  use_global_models: boolean;
  overrides: PartialModelTiers;
  effective: ModelTiersProfile;
  global_profile: ModelTiersProfile;
  inherited_tiers: TierKey[];
}

export interface PutProjectModelTiersRequest {
  use_global_models: boolean;
  tiers?: PartialModelTiers | null | undefined;
}

export interface ProjectEconomicsSummary {
  project_id: string;
  total_tasks: number;
  verified_green_tasks: number;
  green_rate: number;
  avg_tokens_per_green_task: number;
  avg_cost_per_green_task_usd: number;
  overall_cache_hit_ratio: number;
  log_compression_pct: number;
  tier0_zero_token_saves: number;
  gear1_share: number;
  gear2_share: number;
}

export interface UnifiedModelProfile {
  active_tool_id: string;
  active_provider: string;
  primary_model: string;
  fast_provider: string;
  fast_model: string;
  small_task_provider?: string;
  small_task_model?: string;
  reviewer_provider: string;
  reviewer_model: string;
  execution_mode: ExecutionMode;
  ready: boolean;
  summary: string;
}

export interface UpdateUnifiedProfileRequest {
  tool_id?: string | null;
  provider?: string;
  model: string;
  small_task_provider?: string | null;
  small_task_model?: string | null;
  execution_mode?: ExecutionMode | null;
  preserve_custom_overrides?: boolean;
}

export interface AutoBuildStartRequest {
  spec: string;
  autonomy_mode?: "silent_autopilot" | "collaborative_partner";
  unlimited_modules?: boolean;
}

export type AutoBuildPhase =
  | "idle"
  | "inception"
  | "decomposing"
  | "building"
  | "quota_paused"
  | "awaiting_decision"
  | "completed"
  | "halted";

export interface AutoBuildStatus {
  project_id: string;
  run_state: string;
  phase: AutoBuildPhase;
  autonomy_mode: string;
  unlimited_modules: boolean;
  total_modules: number;
  passed_modules: number;
  failed_or_halted_modules: number;
  current_module_id: string | null;
  current_module_title: string | null;
  current_attempt: number;
  resume_at_utc: string | null;
  started_at_utc: string | null;
  recent_milestones: string[];
  token_totals: Record<string, number>;
  active_wave_modules?: string[] | undefined;
  parked_modules?: string[] | undefined;
}

// ============================================================================
// V7 Global/Project Rules Hub, Zero-to-Done Project Builder & Radar Auto-Verify
// ============================================================================

export interface RulesOverviewResponse {
  global_path: string;
  project_id: string | null;
  global_markdown: string;
  project_markdown: string;
  merged_markdown: string;
}

export interface FormatAndSaveRuleRequest {
  target: string;
  raw_text: string;
  category?: string | null | undefined;
}

export interface FormatAndSaveRuleResponse {
  target: string;
  formatted_rule: string;
  added: boolean;
  used_llm: boolean;
  global_markdown: string;
  project_markdown: string;
  merged_markdown: string;
}

export type BuilderPromptStatus =
  | "PENDING"
  | "RUNNING"
  | "PASSED"
  | "PAUSED_APPROVAL"
  | "PAUSED_QUOTA"
  | "FAILED";

export type BuilderPacingMode = "pause_each" | "auto_quota_guard";

export interface BuilderPromptItem {
  index: number;
  title: string;
  content: string;
  source_file: string | null;
  status: BuilderPromptStatus;
  attempts: number;
  worker_tool: string | null;
  provider: string | null;
  model: string | null;
  used_fallback: boolean;
  files_changed: string[];
  gate_results: GateCheckSummary[];
  summary: string | null;
  error: string | null;
  completed_at: string | null;
}

export interface QuotaGuardStatus {
  five_hour_remaining_pct: number;
  weekly_remaining_pct: number;
  five_hour_used: number;
  five_hour_limit: number;
  weekly_used: number;
  weekly_limit: number;
  five_hour_threshold_pct: number;
  weekly_threshold_pct: number;
  rate_limit_detected: boolean;
  should_pause: boolean;
  pause_reason: string | null;
  live_cli_telemetry: Record<string, unknown>;
}

export interface BuilderSessionState {
  session_id: string;
  step: number;
  project_id: string | null;
  project_name: string;
  description: string;
  folder_path: string;
  rules_confirmed: boolean;
  pacing_mode: BuilderPacingMode;
  status:
    | "idle"
    | "ready"
    | "running"
    | "paused_approval"
    | "paused_quota"
    | "failed"
    | "completed";
  active_prompt_index: number | null;
  last_completed_index: number;
  prompts: BuilderPromptItem[];
  inspection: Record<string, unknown> | null;
  deep_analysis: Record<string, unknown> | null;
  quota: QuotaGuardStatus;
  active_provider: string | null;
  active_model: string | null;
  active_tool_id: string | null;
  pause_message: string | null;
  updated_at: string;
}

export interface BuilderHandoffResponse {
  handoff_complete: boolean;
  project_id: string;
  chat_id: string;
  builder_state: BuilderSessionState;
}

export interface ApplyAllProposalsRequest {
  project_id?: string | null | undefined;
  max_fix_attempts?: number | undefined;
}

export interface AppliedPackageOutcome {
  proposal_id: string;
  component_id: string;
  from_version: string | null;
  to_version: string;
  status: "applied" | "skipped_vulnerable" | "rolled_back";
  reason: string | null;
}

export interface ApplyAllProposalsResponse {
  status:
    | "up_to_date"
    | "verified_zero_token"
    | "verified_self_healed"
    | "rolled_back"
    | "no_eligible_updates";
  applied: AppliedPackageOutcome[];
  skipped: AppliedPackageOutcome[];
  rolled_back: AppliedPackageOutcome[];
  gates: GateCheckSummary[];
  llm_tokens_used: number;
  files_changed: string[];
  summary: string;
}

// ============================================================================
// V8-P7: Exhaustive 5-Tier Full-System Deep Scan
// ============================================================================

export type DeepScanTier =
  | "T1_WIRING"
  | "T2_SUBSYSTEMS"
  | "T3_LIBRARIES_TOOLS"
  | "T4_CLI_HOOKS"
  | "T5_LIVE_MODELS";

export type DeepScanItemStatus = "PASS" | "WARN" | "FAIL" | "SKIPPED";

export interface DeepScanItemResult {
  id: string;
  tier: DeepScanTier;
  category: string;
  title: string;
  status: DeepScanItemStatus;
  duration_ms: number;
  input_summary: string;
  output_summary: string;
  error_detail: string | null;
  source_file: string | null;
  fix_hint: string | null;
  safe_auto_fixable: boolean;
}

export interface DeepScanCounts {
  pass: number;
  warn: number;
  fail: number;
  skipped: number;
}

export interface DeepScanRunView {
  scan_id: string;
  status: "running" | "completed" | "cancelled" | "failed";
  started_at: string;
  finished_at: string | null;
  elapsed_ms: number;
  completed_count: number;
  total_count: number;
  current_item: string;
  counts: DeepScanCounts;
  results: DeepScanItemResult[];
  fix_prompt_markdown: string;
}

export interface DeepScanStartRequest {
  project_id?: string | null | undefined;
  include_live_models?: boolean | undefined;
  tiers?: DeepScanTier[] | undefined;
}

export interface DeepScanStartResponse {
  scan_id: string;
  status: string;
  total_planned: number;
}

export interface DeepScanFixSafeResponse {
  scan_id: string;
  applied: string[];
  rerun_scan_id: string | null;
}

// ============================================================================
// V8-P8: Brain Health, Operating Profile, Audit & Self-Test
// ============================================================================

export type BrainOperatingProfile = "normal" | "economical" | "manual";

export interface BrainLessonCounts {
  confirmed: number;
  candidates: number;
  dormant: number;
}

export interface BrainUsageSummary {
  injected: number;
  cited: number;
  ok: number;
  wrong: number;
  stale: number;
  dead_weight: number;
}

export interface BrainAuditSummary {
  checked_files: number;
  contradictions: number;
  duplicates: number;
  broken_links: number;
  findings_count: number;
  linked_pairs_skipped?: number;
  stale_anchors?: number;
  dead_weight?: number;
}

export interface BrainSelfTestSummary {
  passed: boolean;
  total_cases: number;
  passed_cases: number;
  controls_missed: number;
}

export interface BrainHealthResponse {
  brain_version?: string;
  profile: BrainOperatingProfile;
  lessons: BrainLessonCounts;
  usage?: BrainUsageSummary;
  hygiene_notices?: string[];
  indexed_passages?: number;
  last_audit: BrainAuditSummary | null;
  last_selftest: BrainSelfTestSummary | null;
}

export interface BrainLessonRecord {
  id: string;
  slug: string;
  text: string;
  scope_globs: string[];
  status: "candidate" | "confirmed" | "dormant" | "discarded";
  distinct_sessions_seen: string[];
  anchor_stale: boolean;
  created_at: string;
  updated_at: string;
  confirmation_code?: string;
}

export interface BrainSearchRequest {
  query: string;
  also_queries?: string[];
  share?: "top" | "balanced";
  strip_fillers?: boolean;
  abstain_coverage?: number | null;
  max_passages?: number;
  token_budget?: number;
}

export interface BrainPassageHit {
  source_path: string;
  heading: string;
  start_line: number;
  end_line: number;
  text: string;
  source_sha256: string;
  score: number;
}

export interface BrainSearchResponse {
  passages: BrainPassageHit[];
  unmatched_terms: string[];
  stale_excluded_count: number;
  skipped_reason: string | null;
  estimated_tokens: number;
  coverage_ratio: number;
}

export interface BrainSessionWriteRecord {
  ts_utc: string;
  session_id: string;
  owner: string;
  rel_path: string;
  sha256_before: string;
  sha256_after: string;
  action: string;
}

export interface BrainRecapReport {
  generated_at: string;
  days: number;
  recent_sessions: string[];
  open_threads: string[];
  session_writes: BrainSessionWriteRecord[];
  confirmed_lessons: number;
  candidate_lessons: number;
  usage: BrainUsageSummary;
  hygiene_notices: string[];
  incomplete_checks: string[];
}


// ============================================================================
// UI Preferences & Prompt Studio
// ============================================================================

export interface UiPreferences {
  show_extra_providers: boolean;
  enabled_providers?: string[] | undefined;
  security_gates_enabled: boolean;
  advanced_workspace_enabled: boolean;
  gemini_quota_only_models?: boolean | undefined;
  gemini_auto_rotate_quota?: boolean | undefined;
  gemini_embeddings_enabled?: boolean | undefined;
}

export interface PatchUiPreferencesRequest {
  show_extra_providers?: boolean | undefined;
  enabled_providers?: string[] | undefined;
  security_gates_enabled?: boolean | undefined;
  advanced_workspace_enabled?: boolean | undefined;
  gemini_quota_only_models?: boolean | undefined;
  gemini_auto_rotate_quota?: boolean | undefined;
  gemini_embeddings_enabled?: boolean | undefined;
}

export type PromptMode = "task" | "architecture" | "refactor";
export type FileIncludeMode = "auto" | "full" | "skeleton" | "exclude";
export type ResolvedFileMode = "full" | "skeleton" | "excluded";

export interface PromptFileCandidate {
  path: string;
  mode: ResolvedFileMode;
  reason: string;
  rrf_score: number;
  raw_tokens: number;
  included_tokens: number;
  is_dirty: boolean;
  is_blast_radius: boolean;
  symbols: string[];
}

export interface PromptEconomics {
  raw_naive_tokens: number;
  compiled_tokens: number;
  tokens_saved: number;
  compression_pct: number;
  zone_a_tokens: number;
  zone_b_tokens: number;
  zone_c_tokens: number;
  zone_a_sha256: string;
  cache_lint_clean: boolean;
  cache_lint_warnings: string[];
  complexity_tier: string;
  entropy_score: number;
  reasoning_effort: string;
  engines_used: string[];
  index_duration_ms: number;
}

export interface PromptCompileRequest {
  goal: string;
  mode?: PromptMode | undefined;
  token_budget?: number | undefined;
  include_dirty_git?: boolean | undefined;
  include_rules?: boolean | undefined;
  include_anti_stub?: boolean | undefined;
  include_security_checklist?: boolean | undefined;
  file_overrides?: Record<string, FileIncludeMode> | undefined;
  max_files?: number | undefined;
}

export interface PromptCompileResponse {
  prompt_markdown: string;
  zone_a: string;
  zone_b: string;
  zone_c: string;
  files: PromptFileCandidate[];
  blast_radius_files: string[];
  matched_docs: string[];
  economics: PromptEconomics;
}

export interface PromptSynthesizeRequest extends PromptCompileRequest {
  provider?: string | null | undefined;
  model?: string | null | undefined;
}

export interface PromptSynthesizeResponse {
  synthesized_prompt: string;
  provider: string;
  model: string;
  tokens_in: number;
  tokens_out: number;
  compiled: PromptCompileResponse;
}

export interface StudioVerifyFinding {
  gate: string;
  severity: string;
  file: string;
  line?: number | null | undefined;
  rule_id: string;
  message: string;
}

export interface PromptVerifyRequest {
  files?: string[] | undefined;
  run_autofix?: boolean | undefined;
  include_security_scan?: boolean | undefined;
}

export interface PromptVerifyResponse {
  passed: boolean;
  checked_files: string[];
  tier0_autofix_applied: boolean;
  tier0_modified_files: string[];
  findings: StudioVerifyFinding[];
  fix_prompt_markdown: string | null;
  raw_log_tokens: number;
  sliced_log_tokens: number;
  reduction_pct: number;
  tools_run: string[];
}

// ============================================================================
// Google API Free-Tier Integrations
// ============================================================================

export interface QuotaGeminiModelInfo {
  id: string;
  label: string;
  rpm: number;
  tpm: string;
  rpd: string;
  tier: string;
}

export interface GoogleProStatusResponse {
  gemini_key_set: boolean;
  gemini_quota_only_models: boolean;
  gemini_auto_rotate_quota: boolean;
  gemini_embeddings_enabled: boolean;
  quota_models: QuotaGeminiModelInfo[];
}

export interface GoogleProSemanticSearchRequest {
  query: string;
  top_k?: number | undefined;
  model?: string | undefined;
}

export interface GoogleProSemanticHit {
  path: string;
  score: number;
}

export interface GoogleProSemanticSearchResponse {
  model: string;
  indexed_files: number;
  newly_embedded: number;
  hits: GoogleProSemanticHit[];
}
