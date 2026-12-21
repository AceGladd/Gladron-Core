/**
 * Typed REST and Bearer-authenticated SSE streaming client for `/api/brain/*`.
 */

import { getToken, request } from "./client";

export type IdeName = "antigravity" | "codex" | "claude" | "gemini" | "cursor" | "opencode";
export type HealthState = "GREEN" | "ACTION_REQUIRED" | "FAIL" | "SKIPPED";
export type EffortTier = "low" | "medium" | "high" | "xhigh";

export const ALL_IDES: readonly IdeName[] = [
  "antigravity",
  "codex",
  "claude",
  "gemini",
  "cursor",
  "opencode",
];

export interface FleetProject {
  id: string;
  name: string;
  repo_root: string;
  selected_ides: IdeName[];
  companion_enabled: boolean;
  attached_at: string;
  last_synced_at: string | null;
  last_health_status: string;
}

export interface ComponentHealth {
  id: string;
  label: string;
  status: HealthState;
  detail: string;
  action_hint: string;
  latency_ms: number;
}

export interface ProjectHealthLedger {
  project_id: string;
  overall_status: HealthState;
  checked_at: string;
  components: ComponentHealth[];
}

export interface DependencyItem {
  name: string;
  ecosystem: string;
  current_version: string | null;
  latest_stable: string | null;
  status: string;
  advisories: string[];
  manifest: string;
  checked_at: string;
}

export interface ToolchainProbe {
  name: string;
  installed: boolean;
  path: string | null;
  version: string | null;
}

export interface EnvironmentHazard {
  id: string;
  severity: "critical" | "high" | "medium" | "low" | "info";
  title: string;
  detail: string;
  file_path: string | null;
  fix_hint: string;
}

export interface VerifySuiteSummary {
  subproject_root: string;
  language: string;
  lint_cmds: string[];
  type_cmds: string[];
  test_cmds: string[];
  build_cmds: string[];
  security_cmds: string[];
}

export interface BaselineToolCheck {
  tool_id: string;
  category: string;
  status: string;
  summary: string;
  findings_count: number;
  duration_ms: number;
}

export interface CodeIntelSummary {
  codemap_provider: string;
  symbols_count: number;
  edges_count: number;
  repomap_tokens: number;
  repomap_files: number;
  top_modules: string[];
  indexed_files: number;
  co_change_edges: number;
  verify_suites: VerifySuiteSummary[];
  tool_checks: BaselineToolCheck[];
  repomap_written: boolean;
  verify_suites_written: boolean;
}

export interface SarifToolStatus {
  tool: string;
  status: "complete" | "partial" | "failed" | "timed_out" | "unavailable";
  findings_count: number;
  duration_ms: number;
  detail: string;
}

export interface NormalizedFinding {
  schema_version: string;
  tool: string;
  rule_id: string;
  family: string;
  severity: "critical" | "high" | "medium" | "low" | "info";
  file_path: string | null;
  line: number | null;
  message: string;
  ai_eligible: boolean;
}

export interface SarifAggregateReport {
  tools: SarifToolStatus[];
  findings: NormalizedFinding[];
}

export interface PhaseAReport {
  repo_root: string;
  scanned_at: string;
  manifests_found: string[];
  languages: string[];
  dependencies: DependencyItem[];
  toolchains: ToolchainProbe[];
  hazards: EnvironmentHazard[];
  code_intel?: CodeIntelSummary | null;
  sarif_summary?: SarifAggregateReport | null;
  registries_checked?: boolean;
}

export interface AuditFinding {
  id: string;
  severity: "critical" | "high" | "medium" | "low" | "info";
  category: string;
  file_path: string | null;
  line_range: string | null;
  title: string;
  explanation: string;
  proposed_patch_diff: string | null;
  applied: boolean;
  invariant?: string;
  counterevidence?: string;
  verification?: string;
  risk_score?: number;
  cross_model_verified?: boolean;
  span_id?: string | null;
}

export interface BrainSynthesisDraft {
  core_invariants: string[];
  project_rules: string[];
  glossary_terms: string[];
  architecture_summary: string;
  optimization_notes?: string[];
}

export interface PhaseBReport {
  repo_root: string;
  model_used: string;
  completed_at: string;
  read_only_enforced: boolean;
  ai_executed?: boolean;
  ai_error?: string | null;
  tokens_in?: number;
  tokens_out?: number;
  synthesis_applied?: boolean;
  synthesis?: BrainSynthesisDraft | null;
  findings: AuditFinding[];
  verification_mode?: string;
  skeptic_model?: string | null;
  filtered_false_positives?: number;
}

export interface JobEvent {
  seq: number;
  ts: string;
  stage: string;
  message: string;
  awaiting_green: boolean;
}

export interface BrainJobState {
  job_id: string;
  project_id: string;
  status: "queued" | "running" | "completed" | "action_required" | "failed" | "cancelled";
  stage: string;
  awaiting_green: boolean;
  repair_cycle: number;
  started_at: string;
  finished_at: string | null;
  error: string | null;
  events: JobEvent[];
}

export interface BrainModelInfo {
  id: string;
  provider: string;
  display_name?: string;
  zdr_supported?: boolean;
  retention_warning?: string | null;
  price_cliff_tokens?: number | null;
  price_cliff_multiplier?: number | null;
  effort_tiers?: string[];
}

export interface McpInspectResponse {
  discover: Record<string, unknown>;
  tools: Array<Record<string, unknown>>;
  skills: Array<Record<string, unknown>>;
}

export async function fetchFleet(): Promise<{ projects: FleetProject[] }> {
  return request<{ projects: FleetProject[] }>("GET", "/api/brain/fleet");
}

export async function attachProject(body: {
  repo_root: string;
  name?: string;
  selected_ides?: IdeName[];
  companion_enabled?: boolean;
}): Promise<FleetProject> {
  return request<FleetProject>("POST", "/api/brain/projects/attach", {
    body,
  });
}

export async function deleteProject(projectId: string): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>("DELETE", `/api/brain/projects/${encodeURIComponent(projectId)}`);
}

export async function pickFolder(): Promise<{ path: string | null }> {
  return request<{ path: string | null }>("POST", "/api/brain/pick-folder");
}

export async function runProjectPipeline(
  projectId: string,
  body: {
    run_phase_b: boolean;
    selected_ides: IdeName[];
    companion_enabled: boolean;
    model_id?: string;
    effort_tier?: EffortTier;
  },
): Promise<BrainJobState> {
  return request<BrainJobState>("POST", `/api/brain/projects/${encodeURIComponent(projectId)}/run`, {
    body,
  });
}

export async function cancelJob(jobId: string): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>("POST", `/api/brain/jobs/${encodeURIComponent(jobId)}/cancel`);
}

export async function fetchProjectHealth(projectId: string): Promise<ProjectHealthLedger> {
  return request<ProjectHealthLedger>(
    "GET",
    `/api/brain/projects/${encodeURIComponent(projectId)}/health`,
  );
}

export async function fetchTechRadar(
  projectId: string,
  refresh = false,
): Promise<PhaseAReport> {
  const qs = refresh ? "?refresh=true" : "";
  return request<PhaseAReport>(
    "GET",
    `/api/brain/projects/${encodeURIComponent(projectId)}/tech-radar${qs}`,
  );
}

export async function fetchFindings(projectId: string): Promise<PhaseBReport> {
  return request<PhaseBReport>(
    "GET",
    `/api/brain/projects/${encodeURIComponent(projectId)}/findings`,
  );
}

export async function applyFindingPatch(
  projectId: string,
  findingId: string,
  replacementContent: string,
): Promise<{ ok: boolean; message: string }> {
  return request<{ ok: boolean; message: string }>(
    "POST",
    `/api/brain/projects/${encodeURIComponent(projectId)}/findings/${encodeURIComponent(findingId)}/apply`,
    {
      body: { replacement_content: replacementContent },
    },
  );
}

export async function reverifyProject(projectId: string): Promise<ProjectHealthLedger> {
  return request<ProjectHealthLedger>(
    "POST",
    `/api/brain/projects/${encodeURIComponent(projectId)}/reverify`,
  );
}

export async function rollbackProject(projectId: string): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>(
    "POST",
    `/api/brain/projects/${encodeURIComponent(projectId)}/rollback`,
  );
}

export async function upgradeAllFleet(): Promise<{ results: Record<string, unknown> }> {
  return request<{ results: Record<string, unknown> }>("POST", "/api/brain/fleet/upgrade-all");
}

export async function fetchProjectMemory(
  projectId: string,
): Promise<{ files: Record<string, string> }> {
  return request<{ files: Record<string, string> }>(
    "GET",
    `/api/brain/projects/${encodeURIComponent(projectId)}/memory`,
  );
}

export async function recallProjectMemory(
  projectId: string,
  body: { query: string; mode: string; ids?: string[]; limit?: number },
): Promise<{ result: Record<string, unknown> }> {
  return request<{ result: Record<string, unknown> }>(
    "POST",
    `/api/brain/projects/${encodeURIComponent(projectId)}/recall`,
    {
      body,
    },
  );
}

export async function fetchHookLogs(
  projectId: string,
  limit = 100,
): Promise<{ logs: Array<Record<string, unknown>> }> {
  return request<{ logs: Array<Record<string, unknown>> }>(
    "GET",
    `/api/brain/projects/${encodeURIComponent(projectId)}/hook-logs?limit=${limit}`,
  );
}

export async function fetchMcpInspect(projectId: string): Promise<McpInspectResponse> {
  return request<McpInspectResponse>(
    "GET",
    `/api/brain/projects/${encodeURIComponent(projectId)}/mcp-inspect`,
  );
}

export async function fetchBrainModels(): Promise<{ models: BrainModelInfo[] }> {
  return request<{ models: BrainModelInfo[] }>("GET", "/api/brain/models");
}

/**
 * Consume `/api/brain/jobs/{jobId}/stream` via authenticated `fetch()` + `ReadableStream`.
 * Never uses unauthenticated bare `EventSource`.
 */
export async function streamJobEvents(
  jobId: string,
  onEvent: (ev: JobEvent) => void,
  onDone: (status: string) => void,
  signal?: AbortSignal,
): Promise<void> {
  const bearer = getToken();
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  if (bearer) {
    headers["Authorization"] = `Bearer ${bearer}`;
  }

  const init: RequestInit = { method: "GET", headers };
  if (signal !== undefined) {
    init.signal = signal;
  }
  const res = await fetch(`/api/brain/jobs/${encodeURIComponent(jobId)}/stream`, init);
  if (!res.ok || !res.body) {
    onDone("failed");
    return;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let isDoneEvent = false;

  while (true) {
    const chunk = await reader.read();
    if (chunk.done) break;
    buffer += decoder.decode(chunk.value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    for (const raw of lines) {
      const line = raw.trim();
      if (line.startsWith("event:")) {
        isDoneEvent = line.slice(6).trim() === "done";
      } else if (line.startsWith("data:")) {
        const jsonText = line.slice(5).trim();
        if (!jsonText) continue;
        const parsed = JSON.parse(jsonText) as Record<string, unknown>;
        if (isDoneEvent) {
          onDone(typeof parsed["status"] === "string" ? parsed["status"] : "completed");
          return;
        }
        onEvent(parsed as unknown as JobEvent);
      }
    }
  }
  onDone("completed");
}
