/**
 * Typed endpoint bindings wrapping all Gladron Core backend endpoints.
 * Each method documents its OpenAPI path template in a one-line comment.
 */

import { request } from "./client";
import {
  isBudgetStatus,
  isCommandResult,
  isPlanResponse,
  isRunStateResponse,
  type AddRootResponse,
  type AdrDetail,
  type AdrDoc,
  type AnalysisState,
  type ApproveAnalysisRequest,
  type ApproveAnalysisResponse,
  type ApproveProposalRequest,
  type ArrActionRequest,
  type ArrView,
  type AttemptView,
  type BrainFileResponse,
  type BrainTreeResponse,
  type BudgetStatus,
  type CatalogResponse,
  type ChatMessage,
  type ChatSession,
  type CliToolCatalogResponse,
  type CliToolVerifyResponse,
  type CommandResult,
  type ContextResponse,
  type ContractTestGenRequest,
  type ContractTestsResponse,
  type CreateArrRequest,
  type CreateChatRequest,
  type CreateProjectRequest,
  type CreateRuleRequest,
  type CustomEndpointRegisterPayload,
  type CustomEndpointRegisterResponse,
  type DecomposeResponse,
  type DeleteChatResponse,
  type ExplainRequestBody,
  type FlightLogListResponse,
  type FlightSessionReportDTO,
  type FolderInspection,
  type GateResultView,
  type HaltReportResponse,
  type InceptionAnswerRequest,
  type InceptionResultResponse,
  type InceptionStartRequest,
  type InceptionStatusResponse,
  type MaintRequestBody,
  type ModuleDiffResponse,
  type ModulePatchRequest,
  type PathRequestBody,
  type PickFolderResponse,
  type PlanModuleSummary,
  type PlanResponse,
  type PreviewPromptResponse,
  type PrivacyConfig,
  type ProbeResult,
  type ProjectCliWorkerConfig,
  type ProjectItemResponse,
  type ProjectUsageResponse,
  type ProposalKind,
  type ProposalStatus,
  type ProposalView,
  type ProposeArchiveRequest,
  type ProposeRequestBody,
  type ProviderBrand,
  type PutPriorityRequest,
  type PutRoutesRequest,
  type PutSecretRequest,
  type QueryRequestBody,
  type QueryResult,
  type RefreshModelsRequest,
  type RefreshRequestBody,
  type RejectProposalRequest,
  type RouteEntry,
  type Rule,
  type RulesResponse,
  type RunStateResponse,
  type SafetyModesConfig,
  type SendMessageResponse,
  type SliceApplyRequest,
  type SliceApplyResponse,
  type SliceProposalResponse,
  type SliceProposeRequest,
  type TestLLMRequest,
} from "./types";

// ============================================================================
// Health
// ============================================================================

export const health = {
  // GET /api/health
  async check(): Promise<{ status: string }> {
    return request<{ status: string }>("GET", "/api/health");
  },
};

// ============================================================================
// WebSocket Ticket
// ============================================================================

async function issueWsTicket(): Promise<{ ticket: string }> {
  // POST /api/ws-ticket
  return request<{ ticket: string }>("POST", "/api/ws-ticket");
}

export const wsTicket = Object.assign(issueWsTicket, {
  // POST /api/ws-ticket
  create: issueWsTicket,
});

// ============================================================================
// Projects
// ============================================================================

export const projects = {
  // GET /api/projects
  async list(): Promise<ProjectItemResponse[]> {
    return request<ProjectItemResponse[]>("GET", "/api/projects");
  },

  // POST /api/projects
  async create(body: CreateProjectRequest): Promise<ProjectItemResponse> {
    return request<ProjectItemResponse>("POST", "/api/projects", { body });
  },

  // GET /api/projects/{pid}/state
  async state(pid: string): Promise<RunStateResponse> {
    return request<RunStateResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/state`,
      { guard: isRunStateResponse },
    );
  },

  // GET /api/projects/{pid}/events
  async events(
    pid: string,
    sinceSeq?: number,
    limit?: number,
  ): Promise<unknown[]> {
    return request<unknown[]>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/events`,
      { query: { since_seq: sinceSeq, limit } },
    );
  },

  // GET /api/projects/{pid}/modules/{mid}/diff
  async diff(pid: string, mid: string): Promise<ModuleDiffResponse> {
    return request<ModuleDiffResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/modules/${encodeURIComponent(mid)}/diff`,
    );
  },

  // GET /api/projects/{pid}/halt-report
  async haltReport(pid: string): Promise<HaltReportResponse> {
    return request<HaltReportResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/halt-report`,
    );
  },

  // GET /api/projects/{project_id}/safety
  async getSafety(projectId: string): Promise<SafetyModesConfig> {
    return request<SafetyModesConfig>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/safety`,
    );
  },

  // PUT /api/projects/{project_id}/safety
  async updateSafety(
    projectId: string,
    payload: SafetyModesConfig,
  ): Promise<SafetyModesConfig> {
    return request<SafetyModesConfig>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/safety`,
      { body: payload },
    );
  },
};

// ============================================================================
// Control
// ============================================================================

export const control = {
  // POST /api/projects/{pid}/control/{command}
  async send(
    projectId: string,
    command: string,
    body?: Record<string, unknown>,
  ): Promise<CommandResult> {
    return request<CommandResult>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/control/${encodeURIComponent(command)}`,
      { body, guard: isCommandResult },
    );
  },
};

// ============================================================================
// Workspace Onboarding
// ============================================================================

export const workspace = {
  // POST /api/workspace/pick-folder
  async pickFolder(): Promise<PickFolderResponse> {
    return request<PickFolderResponse>("POST", "/api/workspace/pick-folder");
  },

  // POST /api/workspace/inspect
  async inspect(path: string): Promise<FolderInspection> {
    return request<FolderInspection>("POST", "/api/workspace/inspect", {
      body: { path },
    });
  },

  // POST /api/workspace/roots
  async addRoot(path: string): Promise<AddRootResponse> {
    return request<AddRootResponse>("POST", "/api/workspace/roots", {
      body: { path },
    });
  },
};

// ============================================================================
// Project Analysis
// ============================================================================

export const analysis = {
  // GET /api/projects/{pid}/analysis
  async get(pid: string): Promise<AnalysisState> {
    return request<AnalysisState>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/analysis`,
    );
  },

  // POST /api/projects/{pid}/analysis/approve
  async approve(
    pid: string,
    body: ApproveAnalysisRequest,
  ): Promise<ApproveAnalysisResponse> {
    return request<ApproveAnalysisResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/analysis/approve`,
      { body },
    );
  },
};

// ============================================================================
// Project Chats
// ============================================================================

export const chats = {
  // GET /api/projects/{pid}/chats
  async list(pid: string): Promise<ChatSession[]> {
    return request<ChatSession[]>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/chats`,
    );
  },

  // POST /api/projects/{pid}/chats
  async create(pid: string, body?: CreateChatRequest): Promise<ChatSession> {
    return request<ChatSession>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/chats`,
      { body },
    );
  },

  // PATCH /api/projects/{pid}/chats/{chat_id}
  async rename(pid: string, chatId: string, title: string): Promise<ChatSession> {
    return request<ChatSession>(
      "PATCH",
      `/api/projects/${encodeURIComponent(pid)}/chats/${encodeURIComponent(chatId)}`,
      { body: { title } },
    );
  },

  // DELETE /api/projects/{pid}/chats/{chat_id}
  async remove(pid: string, chatId: string): Promise<DeleteChatResponse> {
    return request<DeleteChatResponse>(
      "DELETE",
      `/api/projects/${encodeURIComponent(pid)}/chats/${encodeURIComponent(chatId)}`,
    );
  },

  // GET /api/projects/{pid}/chats/{chat_id}/messages
  async messages(
    pid: string,
    chatId: string,
    opts?: { before?: string; limit?: number },
  ): Promise<ChatMessage[]> {
    return request<ChatMessage[]>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/chats/${encodeURIComponent(chatId)}/messages`,
      { query: { before: opts?.before, limit: opts?.limit } },
    );
  },

  // POST /api/projects/{pid}/chats/{chat_id}/messages
  async send(
    pid: string,
    chatId: string,
    content: string,
  ): Promise<SendMessageResponse> {
    return request<SendMessageResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/chats/${encodeURIComponent(chatId)}/messages`,
      { body: { content } },
    );
  },
};

// ============================================================================
// Planning
// ============================================================================

export const planning = {
  // POST /api/projects/{project_id}/inception/start
  async startInception(
    projectId: string,
    body: InceptionStartRequest,
  ): Promise<InceptionResultResponse> {
    return request<InceptionResultResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/inception/start`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/inception/status
  async inceptionStatus(projectId: string): Promise<InceptionStatusResponse> {
    return request<InceptionStatusResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/inception/status`,
    );
  },

  // POST /api/projects/{project_id}/inception/answer
  async answerInception(
    projectId: string,
    body: InceptionAnswerRequest,
  ): Promise<InceptionStatusResponse> {
    return request<InceptionStatusResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/inception/answer`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/decompose
  async decompose(projectId: string): Promise<DecomposeResponse> {
    return request<DecomposeResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/decompose`,
    );
  },

  // GET /api/projects/{project_id}/plan
  async getPlan(projectId: string): Promise<PlanResponse> {
    return request<PlanResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/plan`,
      { guard: isPlanResponse },
    );
  },

  // PUT /api/projects/{project_id}/plan/modules/{module_id}
  async putModule(
    projectId: string,
    moduleId: string,
    body: ModulePatchRequest,
  ): Promise<PlanModuleSummary> {
    return request<PlanModuleSummary>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/plan/modules/${encodeURIComponent(moduleId)}`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/plan/approve
  async approvePlan(projectId: string): Promise<{ ok: boolean; status: string }> {
    return request<{ ok: boolean; status: string }>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/plan/approve`,
    );
  },

  // GET /api/projects/{project_id}/arrs
  async listArrs(projectId: string, status?: string): Promise<ArrView[]> {
    return request<ArrView[]>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/arrs`,
      { query: { status } },
    );
  },

  // POST /api/projects/{project_id}/arrs
  async createArr(projectId: string, body: CreateArrRequest): Promise<ArrView> {
    return request<ArrView>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/arrs`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/arrs/{arr_id}/approve
  async approveArr(
    projectId: string,
    arrId: string,
    body?: ArrActionRequest,
  ): Promise<ArrView> {
    return request<ArrView>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/arrs/${encodeURIComponent(arrId)}/approve`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/arrs/{arr_id}/reject
  async rejectArr(
    projectId: string,
    arrId: string,
    body?: ArrActionRequest,
  ): Promise<ArrView> {
    return request<ArrView>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/arrs/${encodeURIComponent(arrId)}/reject`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/modules/{module_id}/slice/propose
  async proposeSlice(
    projectId: string,
    moduleId: string,
    body: SliceProposeRequest,
  ): Promise<SliceProposalResponse> {
    return request<SliceProposalResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/modules/${encodeURIComponent(moduleId)}/slice/propose`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/modules/{module_id}/slice/apply
  async applySlice(
    projectId: string,
    moduleId: string,
    body: SliceApplyRequest,
  ): Promise<SliceApplyResponse> {
    return request<SliceApplyResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/modules/${encodeURIComponent(moduleId)}/slice/apply`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/modules/{module_id}/preview-prompt
  async previewPrompt(
    projectId: string,
    moduleId: string,
    attempt?: number,
    level?: number,
  ): Promise<PreviewPromptResponse> {
    return request<PreviewPromptResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/modules/${encodeURIComponent(moduleId)}/preview-prompt`,
      { query: { attempt, level } },
    );
  },

  // GET /api/projects/{project_id}/modules/{module_id}/contract-tests
  async contractTests(
    projectId: string,
    moduleId: string,
  ): Promise<ContractTestsResponse> {
    return request<ContractTestsResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/modules/${encodeURIComponent(moduleId)}/contract-tests`,
    );
  },

  // POST /api/projects/{project_id}/modules/{module_id}/contract-tests/generate
  async generateContractTests(
    projectId: string,
    moduleId: string,
    body?: ContractTestGenRequest,
  ): Promise<ContractTestsResponse> {
    return request<ContractTestsResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/modules/${encodeURIComponent(moduleId)}/contract-tests/generate`,
      { body },
    );
  },
};

// ============================================================================
// Memory & Brain
// ============================================================================

export const memory = {
  // GET /api/projects/{project_id}/brain/tree
  async brainTree(projectId: string): Promise<BrainTreeResponse> {
    return request<BrainTreeResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/brain/tree`,
    );
  },

  // GET /api/projects/{project_id}/brain/file
  async brainFile(projectId: string, path: string): Promise<BrainFileResponse> {
    return request<BrainFileResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/brain/file`,
      { query: { path } },
    );
  },

  // GET /api/projects/{project_id}/proposals
  async listProposals(
    projectId: string,
    status?: ProposalStatus,
    kind?: ProposalKind,
  ): Promise<ProposalView[]> {
    return request<ProposalView[]>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/proposals`,
      { query: { status, kind } },
    );
  },

  // POST /api/projects/{project_id}/proposals/{proposal_id}/approve
  async approveProposal(
    projectId: string,
    proposalId: string,
    body?: ApproveProposalRequest,
  ): Promise<ProposalView> {
    return request<ProposalView>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/proposals/${encodeURIComponent(proposalId)}/approve`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/proposals/{proposal_id}/reject
  async rejectProposal(
    projectId: string,
    proposalId: string,
    body?: RejectProposalRequest,
  ): Promise<ProposalView> {
    return request<ProposalView>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/proposals/${encodeURIComponent(proposalId)}/reject`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/brain/rules
  async rules(projectId: string): Promise<RulesResponse> {
    return request<RulesResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/brain/rules`,
    );
  },

  // POST /api/projects/{project_id}/brain/rules
  async createRule(projectId: string, body: CreateRuleRequest): Promise<Rule> {
    return request<Rule>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/brain/rules`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/proposals/propose-archive
  async corrections(
    projectId: string,
    body: ProposeArchiveRequest,
  ): Promise<{ count?: number }> {
    return request<{ count?: number }>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/proposals/propose-archive`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/adrs
  async adrs(projectId: string, status?: string): Promise<AdrDoc[]> {
    return request<AdrDoc[]>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/adrs`,
      { query: { status } },
    );
  },

  // GET /api/projects/{project_id}/adrs/{adr_key}
  async adr(projectId: string, adrKey: string): Promise<AdrDetail> {
    return request<AdrDetail>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/adrs/${encodeURIComponent(adrKey)}`,
    );
  },

  // POST /api/projects/{project_id}/adrs/{adr_key}/accept
  async acceptAdr(projectId: string, adrKey: string): Promise<AdrDetail> {
    return request<AdrDetail>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/adrs/${encodeURIComponent(adrKey)}/accept`,
    );
  },

  // POST /api/projects/{project_id}/adrs/{adr_key}/reject
  async rejectAdr(projectId: string, adrKey: string): Promise<AdrDetail> {
    return request<AdrDetail>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/adrs/${encodeURIComponent(adrKey)}/reject`,
    );
  },

  // GET /api/projects/{project_id}/context
  async context(
    projectId: string,
    moduleId?: string,
    purpose?: string,
    budgetTokens?: number,
  ): Promise<ContextResponse> {
    return request<ContextResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/context`,
      { query: { module_id: moduleId, purpose, budget_tokens: budgetTokens } },
    );
  },
};

// ============================================================================
// Codemap
// ============================================================================

export const codemap = {
  // GET /api/projects/{project_id}/codemap/status
  async status(projectId: string): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/status`,
    );
  },

  // POST /api/projects/{project_id}/codemap/query
  async query(projectId: string, body: QueryRequestBody): Promise<QueryResult> {
    return request<QueryResult>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/query`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/codemap/path
  async path(projectId: string, body: PathRequestBody): Promise<QueryResult> {
    return request<QueryResult>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/path`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/codemap/explain
  async explain(
    projectId: string,
    body: ExplainRequestBody,
  ): Promise<QueryResult> {
    return request<QueryResult>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/explain`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/codemap/report
  async report(projectId: string): Promise<{ report: string }> {
    return request<{ report: string }>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/report`,
    );
  },

  // POST /api/projects/{project_id}/codemap/refresh
  async refresh(projectId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/refresh`,
    );
  },
};

// ============================================================================
// Tech Intel
// ============================================================================

export const techintel = {
  // GET /api/techintel/lock
  async lock(projectId?: string): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>("GET", "/api/techintel/lock", {
      query: { project_id: projectId },
    });
  },

  // GET /api/techintel/components
  async components(projectId?: string): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>("GET", "/api/techintel/components", {
      query: { project_id: projectId },
    });
  },

  // POST /api/techintel/refresh
  async refresh(body?: RefreshRequestBody): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>("POST", "/api/techintel/refresh", { body });
  },

  // GET /api/techintel/profiles
  async profiles(projectId?: string): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>("GET", "/api/techintel/profiles", {
      query: { project_id: projectId },
    });
  },

  // POST /api/techintel/propose
  async propose(body: ProposeRequestBody): Promise<ProposalView> {
    return request<ProposalView>("POST", "/api/techintel/propose", { body });
  },

  // POST /api/techintel/maint
  async maint(body: MaintRequestBody): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>("POST", "/api/techintel/maint", { body });
  },

  // GET /api/techintel/updates
  async updates(projectId?: string, status?: string): Promise<unknown[]> {
    return request<unknown[]>("GET", "/api/techintel/updates", {
      query: { project_id: projectId, status },
    });
  },
};

// ============================================================================
// LLM
// ============================================================================

export const llm = {
  // GET /api/llm/brands
  async brands(): Promise<ProviderBrand[]> {
    return request<ProviderBrand[]>("GET", "/api/llm/brands");
  },

  // GET /api/llm/catalog
  async catalog(): Promise<CatalogResponse> {
    return request<CatalogResponse>("GET", "/api/llm/catalog");
  },

  // GET /api/llm/models
  async models(provider?: string, tag?: string): Promise<string[]> {
    return request<string[]>("GET", "/api/llm/models", {
      query: { provider, tag },
    });
  },

  // POST /api/llm/models/refresh
  async refresh(body?: RefreshModelsRequest): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>("POST", "/api/llm/models/refresh", { body });
  },

  // GET /api/projects/{project_id}/llm/routes
  async routes(projectId: string): Promise<Record<string, RouteEntry>> {
    return request<Record<string, RouteEntry>>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/llm/routes`,
    );
  },

  // PUT /api/projects/{project_id}/llm/routes
  async putRoutes(
    projectId: string,
    body: PutRoutesRequest,
  ): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/llm/routes`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/llm/privacy
  async getPrivacy(pid: string): Promise<PrivacyConfig> {
    return request<PrivacyConfig>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/llm/privacy`,
    );
  },

  // PUT /api/projects/{project_id}/llm/privacy
  async putPrivacy(pid: string, body: PrivacyConfig): Promise<PrivacyConfig> {
    return request<PrivacyConfig>(
      "PUT",
      `/api/projects/${encodeURIComponent(pid)}/llm/privacy`,
      { body },
    );
  },

  // POST /api/llm/test
  async test(body: TestLLMRequest): Promise<{ ok: boolean; response: string }> {
    return request<{ ok: boolean; response: string }>("POST", "/api/llm/test", {
      body,
    });
  },

  // GET /api/projects/{project_id}/llm/budget
  async budget(projectId: string): Promise<BudgetStatus> {
    return request<BudgetStatus>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/llm/budget`,
      { guard: isBudgetStatus },
    );
  },

  // PUT /api/projects/{project_id}/llm/budget
  async updateProjectBudget(
    projectId: string,
    budget: number,
  ): Promise<BudgetStatus> {
    return request<BudgetStatus>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/llm/budget`,
      { body: { budget, budget_usd: budget }, guard: isBudgetStatus },
    );
  },

  // POST /api/llm/endpoints
  async registerCustomEndpoint(
    payload: CustomEndpointRegisterPayload,
  ): Promise<CustomEndpointRegisterResponse> {
    return request<CustomEndpointRegisterResponse>("POST", "/api/llm/endpoints", {
      body: payload,
    });
  },

  // GET /api/projects/{project_id}/llm/usage
  async usage(pid: string): Promise<ProjectUsageResponse> {
    return request<ProjectUsageResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/llm/usage`,
    );
  },
};

// ============================================================================
// Vault
// ============================================================================

export function vaultKeyFor(provider: string): string {
  return `llm.${provider}`;
}

export const vault = {
  // GET /api/vault
  async list(): Promise<string[]> {
    return request<string[]>("GET", "/api/vault");
  },

  // PUT /api/vault/{name}
  async put(name: string, body: PutSecretRequest): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      "PUT",
      `/api/vault/${encodeURIComponent(name)}`,
      { body },
    );
  },

  // DELETE /api/vault/{name}
  async delete(name: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      "DELETE",
      `/api/vault/${encodeURIComponent(name)}`,
    );
  },
};

// ============================================================================
// Workers
// ============================================================================

export const workers = {
  // GET /api/workers/probe
  async probe(): Promise<Record<string, ProbeResult>> {
    return request<Record<string, ProbeResult>>("GET", "/api/workers/probe");
  },

  // GET /api/workers/priority
  async priority(): Promise<string[]> {
    return request<string[]>("GET", "/api/workers/priority");
  },

  // PUT /api/workers/priority
  async putPriority(body: PutPriorityRequest): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>("PUT", "/api/workers/priority", { body });
  },

  // GET /api/projects/{project_id}/hooks/status
  async hooksStatus(projectId: string): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/hooks/status`,
    );
  },

  // POST /api/projects/{project_id}/hooks/install
  async installHooks(projectId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/hooks/install`,
    );
  },

  // POST /api/projects/{project_id}/hooks/uninstall
  async uninstallHooks(projectId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/hooks/uninstall`,
    );
  },

  // GET /api/workers/catalog
  async catalog(): Promise<CliToolCatalogResponse> {
    return request<CliToolCatalogResponse>("GET", "/api/workers/catalog");
  },

  // POST /api/workers/{tool_id}/verify
  async verifyTool(toolId: string): Promise<CliToolVerifyResponse> {
    return request<CliToolVerifyResponse>(
      "POST",
      `/api/workers/${encodeURIComponent(toolId)}/verify`,
    );
  },

  // GET /api/projects/{project_id}/workers/config
  async getProjectConfig(projectId: string): Promise<ProjectCliWorkerConfig> {
    return request<ProjectCliWorkerConfig>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/workers/config`,
    );
  },

  // PUT /api/projects/{project_id}/workers/config
  async updateProjectConfig(
    projectId: string,
    payload: {
      active_tool_id: string;
      active_model_id: string;
      auto_sync_models?: boolean | undefined;
    },
  ): Promise<ProjectCliWorkerConfig> {
    return request<ProjectCliWorkerConfig>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/workers/config`,
      { body: payload },
    );
  },
};

// ============================================================================
// Flight Logs
// ============================================================================

export const logs = {
  // GET /api/logs/flight
  async listFlight(params?: {
    limit?: number | undefined;
    level?: string | undefined;
    source?: string | undefined;
    category?: string | undefined;
  }): Promise<FlightLogListResponse> {
    if (params === undefined) {
      return request<FlightLogListResponse>("GET", "/api/logs/flight");
    }
    return request<FlightLogListResponse>("GET", "/api/logs/flight", {
      query: {
        limit: params.limit,
        level: params.level,
        source: params.source,
        category: params.category,
      },
    });
  },

  // POST /api/logs/flight/report
  async exportFlightReport(): Promise<FlightSessionReportDTO> {
    return request<FlightSessionReportDTO>("POST", "/api/logs/flight/report");
  },

  // DELETE /api/logs/flight
  async clearFlight(): Promise<{ cleared: number }> {
    return request<{ cleared: number }>("DELETE", "/api/logs/flight");
  },
};

// ============================================================================
// Verification
// ============================================================================

export const verification = {
  // GET /api/projects/{pid}/modules/{mid}/attempts
  async attempts(pid: string, mid: string): Promise<AttemptView[]> {
    return request<AttemptView[]>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/modules/${encodeURIComponent(mid)}/attempts`,
    );
  },

  // GET /api/attempts/{attempt_id}/gates
  async gates(attemptId: string): Promise<GateResultView[]> {
    return request<GateResultView[]>(
      "GET",
      `/api/attempts/${encodeURIComponent(attemptId)}/gates`,
    );
  },

  // GET /api/attempts/{attempt_id}/report
  async report(attemptId: string): Promise<{ report: string }> {
    return request<{ report: string }>(
      "GET",
      `/api/attempts/${encodeURIComponent(attemptId)}/report`,
    );
  },
};

// ============================================================================
// Doctor (guarded before M12.4)
// ============================================================================

export const doctor = {
  // GET /api/doctor
  async diagnose(): Promise<{ ok: boolean; checks: unknown[] }> {
    return request<{ ok: boolean; checks: unknown[] }>("GET", "/api/doctor");
  },
};
