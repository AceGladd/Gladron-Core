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

export interface ProjectItem {
  id: string;
  name: string;
  repo_path: string;
  base_branch: string;
  created_at: string;
  onboarding_status?: string;
  is_existing_codebase?: boolean;
}

export type ProjectItemResponse = ProjectItem;

export interface CreateProjectRequest {
  name: string;
  repo_path: string;
  base_branch?: string;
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
}

export interface ChatSession {
  id: string;
  title: string;
  provider: string | null;
  model: string | null;
  created_at: string;
  updated_at: string;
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
  created_at: string;
}

export interface SendMessageResponse {
  user_message: ChatMessage;
  assistant_message: ChatMessage | null;
  system_message: ChatMessage | null;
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
