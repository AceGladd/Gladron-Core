/**
 * Typed endpoint bindings wrapping all Gladron Core backend endpoints.
 * Each method documents its OpenAPI path template in a one-line comment.
 */

import {
  LONG_LLM_TIMEOUT_MS,
  request,
  requestText,
  suppressNetworkErrorReporting,
} from "./client";
import {
  isBudgetStatus,
  isCommandResult,
  isPlanResponse,
  isRecord,
  isRunStateResponse,
  type AddRootResponse,
  type AdrDetail,
  type AdrDoc,
  type AnalysisState,
  type ApplyAllProposalsRequest,
  type ApplyAllProposalsResponse,
  type ApproveAnalysisRequest,
  type ApproveAnalysisResponse,
  type ApproveProposalRequest,
  type ArrActionRequest,
  type ArrView,
  type AttemptView,
  type AutoBuildStartRequest,
  type AutoBuildStatus,
  type BrainAuditSummary,
  type BrainFileResponse,
  type BrainHealthResponse,
  type BrainLessonRecord,
  type BrainOperatingProfile,
  type BrainRecapReport,
  type BrainSearchRequest,
  type BrainSearchResponse,
  type BrainSelfTestSummary,
  type BrainSessionWriteRecord,
  type BrainTreeResponse,
  type BudgetStatus,
  type BuilderHandoffResponse,
  type BuilderPacingMode,
  type BuilderSessionState,
  type CatalogResponse,
  type ChatMessage,
  type ChatSession,
  type RetryApprovalRequest,
  type CliToolCatalogResponse,
  type CliToolSyncModelsResponse,
  type CliToolVerifyResponse,
  type CommandResult,
  type ContextResponse,
  type ContractTestGenRequest,
  type ContractTestsResponse,
  type CreateArrRequest,
  type CreateChatRequest,
  type CreateCustomCliRequest,
  type CreateCustomCliResponse,
  type CreateProjectRequest,
  type CreateRuleRequest,
  type CustomCliListResponse,
  type CustomCliTestResult,
  type CustomEndpointRegisterPayload,
  type CustomEndpointRegisterResponse,
  type DecomposeResponse,
  type DeepAnalysisReport,
  type DeepScanFixSafeResponse,
  type DeepScanRunView,
  type DeepScanStartRequest,
  type DeepScanStartResponse,
  type DoctorFixOutcome,
  type DoctorReportNormalized,
  type DoctorStatus,
  type ErrorEventClearResponse,
  type ErrorEventCreateRequest,
  type ErrorEventListResponse,
  type ErrorEventRecordDTO,
  type NormalizedDoctorCheck,
  type PatchProjectRequest,
  type PatchUiPreferencesRequest,
  type DeleteChatResponse,
  type DeleteCustomCliResponse,
  type PromptCompileRequest,
  type PromptCompileResponse,
  type PromptSynthesizeRequest,
  type PromptSynthesizeResponse,
  type PromptVerifyRequest,
  type PromptVerifyResponse,
  type GoogleProSemanticSearchRequest,
  type GoogleProSemanticSearchResponse,
  type GoogleProStatusResponse,
  type UiPreferences,
  type ExecutionMode,
  type ExecutionModePreflight,
  type ExplainRequestBody,
  type FlightLogListResponse,
  type FlightSessionReportDTO,
  type FolderInspection,
  type FormatAndSaveRuleRequest,
  type FormatAndSaveRuleResponse,
  type GateResultView,
  type GlobalExecutionModeResponse,
  type HaltReportResponse,
  type HarnessUpdateRequest,
  type HarnessUpdateResponse,
  type InceptionAnswerRequest,
  type InceptionResultResponse,
  type InceptionStartRequest,
  type InceptionStatusResponse,
  type MaintRequestBody,
  type ModelTiersProfile,
  type ModuleDiffResponse,
  type ModulePatchRequest,
  type PathRequestBody,
  type PickFolderResponse,
  type PlanModuleSummary,
  type PlanResponse,
  type PrepareProjectRequest,
  type PrepareProjectStatusResponse,
  type PreviewPromptResponse,
  type PrivacyConfig,
  type ProbeResult,
  type ProjectCliWorkerConfig,
  type ProjectEconomicsSummary,
  type ProjectExecutionModeResponse,
  type ProjectItemResponse,
  type ProjectModelTiersResponse,
  type ProjectUsageResponse,
  type ProposalKind,
  type ProposalStatus,
  type ProposalView,
  type ProposeArchiveRequest,
  type ProposeRequestBody,
  type ProviderBrand,
  type PutPriorityRequest,
  type PutProjectModelTiersRequest,
  type PutRoutesRequest,
  type PutSecretRequest,
  type QueryRequestBody,
  type QueryResult,
  type RefreshModelsRequest,
  type RefreshRequestBody,
  type RejectProposalRequest,
  type RouteEntry,
  type Rule,
  type RulesOverviewResponse,
  type RulesResponse,
  type RunStateResponse,
  type SafetyModesConfig,
  type SelfUpdateTriggerRequest,
  type SelfUpdateTriggerResponse,
  type SendMessageResponse,
  type SliceApplyRequest,
  type SliceApplyResponse,
  type SliceProposalResponse,
  type SliceProposeRequest,
  type StagedActionRequest,
  type StagedActionResponse,
  type UnifiedModelProfile,
  type UpdateUnifiedProfileRequest,
  type TestLLMRequest,
  type UpdateProjectExecutionModeRequest,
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

  // PATCH /api/projects/{pid}
  async update(pid: string, body: PatchProjectRequest): Promise<ProjectItemResponse> {
    return request<ProjectItemResponse>(
      "PATCH",
      `/api/projects/${encodeURIComponent(pid)}`,
      { body },
    );
  },

  // DELETE /api/projects/{pid}
  async remove(pid: string): Promise<{ deleted: boolean; project_id: string }> {
    return request<{ deleted: boolean; project_id: string }>(
      "DELETE",
      `/api/projects/${encodeURIComponent(pid)}`,
    );
  },

  // POST /api/projects/{pid}/prepare
  async prepare(
    pid: string,
    body: PrepareProjectRequest = {},
  ): Promise<PrepareProjectStatusResponse> {
    return request<PrepareProjectStatusResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/prepare`,
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },

  // GET /api/projects/{pid}/prepare/status
  async prepareStatus(pid: string): Promise<PrepareProjectStatusResponse> {
    return request<PrepareProjectStatusResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/prepare/status`,
    );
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
  // GET /api/projects/{project_id}/analysis/report
  async analysisReport(projectId: string): Promise<DeepAnalysisReport> {
    return request<DeepAnalysisReport>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/analysis/report`,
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

  // POST /api/projects/{pid}/pause
  async pause(projectId: string): Promise<CommandResult> {
    return request<CommandResult>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/pause`,
      { guard: isCommandResult },
    );
  },

  // POST /api/projects/{pid}/emergency-stop
  async emergencyStop(projectId: string): Promise<CommandResult> {
    return request<CommandResult>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/emergency-stop`,
      { guard: isCommandResult },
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
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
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
      body !== undefined ? { body } : undefined,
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
    mode: "agent" | "ask" = "agent",
    askModel?: { provider: string; model: string },
  ): Promise<SendMessageResponse> {
    return request<SendMessageResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/chats/${encodeURIComponent(chatId)}/messages`,
      {
        body: { content, mode, ...(askModel ? { ask_model: askModel } : {}) },
        timeoutMs: mode === "agent" ? 0 : LONG_LLM_TIMEOUT_MS,
      },
    );
  },

  // POST /api/projects/{pid}/chats/{chat_id}/retry-approval
  async retryApproval(
    pid: string,
    chatId: string,
    body: RetryApprovalRequest,
  ): Promise<SendMessageResponse> {
    return request<SendMessageResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/chats/${encodeURIComponent(chatId)}/retry-approval`,
      {
        body,
        timeoutMs: body.decision === "retry" ? 0 : LONG_LLM_TIMEOUT_MS,
      },
    );
  },

  // POST /api/projects/{pid}/chats/{chat_id}/cancel
  async cancel(pid: string, chatId: string): Promise<{ cancelled: number }> {
    return request<{ cancelled: number }>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/chats/${encodeURIComponent(chatId)}/cancel`,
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
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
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
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },

  // POST /api/projects/{project_id}/decompose
  async decompose(projectId: string): Promise<DecomposeResponse> {
    return request<DecomposeResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/decompose`,
      { timeoutMs: LONG_LLM_TIMEOUT_MS },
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
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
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
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },
  // POST /api/projects/{project_id}/autobuild/start
  async startAutoBuild(
    projectId: string,
    body: AutoBuildStartRequest,
  ): Promise<AutoBuildStatus> {
    return request<AutoBuildStatus>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/autobuild/start`,
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },

  // GET /api/projects/{project_id}/autobuild/status
  async getAutoBuildStatus(projectId: string): Promise<AutoBuildStatus> {
    return request<AutoBuildStatus>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/autobuild/status`,
    );
  },

  // POST /api/projects/{project_id}/autobuild/pause | resume | abort
  async controlAutoBuild(
    projectId: string,
    action: "pause" | "resume" | "abort",
  ): Promise<{ ok: boolean; state: string; message: string }> {
    const encodedId = encodeURIComponent(projectId);
    const path =
      action === "pause"
        ? `/api/projects/${encodedId}/autobuild/pause`
        : action === "resume"
          ? `/api/projects/${encodedId}/autobuild/resume`
          : `/api/projects/${encodedId}/autobuild/abort`;
    return request<{ ok: boolean; state: string; message: string }>(
      "POST",
      path,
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

  // GET /api/projects/{project_id}/brain/health
  async brainHealth(projectId: string): Promise<BrainHealthResponse> {
    return request<BrainHealthResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/brain/health`,
    );
  },

  // PUT /api/projects/{project_id}/brain/profile
  async setBrainProfile(
    projectId: string,
    profile: BrainOperatingProfile,
  ): Promise<{ profile: BrainOperatingProfile }> {
    return request<{ profile: BrainOperatingProfile }>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/brain/profile`,
      { body: { profile } },
    );
  },

  // POST /api/projects/{project_id}/brain/audit
  async runBrainAudit(projectId: string): Promise<BrainAuditSummary> {
    return request<BrainAuditSummary>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/brain/audit`,
    );
  },

  // POST /api/projects/{project_id}/brain/selftest
  async runBrainSelftest(projectId: string): Promise<BrainSelfTestSummary> {
    return request<BrainSelfTestSummary>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/brain/selftest`,
    );
  },

  // GET /api/projects/{project_id}/brain/lessons
  async brainLessons(
    projectId: string,
    status?: "candidate" | "confirmed" | "dormant" | "discarded",
  ): Promise<BrainLessonRecord[]> {
    return request<BrainLessonRecord[]>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/brain/lessons`,
      status ? { query: { status } } : undefined,
    );
  },

  // POST /api/projects/{project_id}/brain/lessons/{lesson_id}/approve
  async approveBrainLesson(
    projectId: string,
    lessonId: string,
  ): Promise<BrainLessonRecord> {
    return request<BrainLessonRecord>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/brain/lessons/${encodeURIComponent(lessonId)}/approve`,
    );
  },

  // POST /api/projects/{project_id}/brain/lessons/{lesson_id}/reject
  async rejectBrainLesson(
    projectId: string,
    lessonId: string,
    reason = "",
  ): Promise<BrainLessonRecord> {
    return request<BrainLessonRecord>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/brain/lessons/${encodeURIComponent(lessonId)}/reject`,
      { body: { reason } },
    );
  },

  // POST /api/projects/{project_id}/brain/search
  async searchBrain(
    projectId: string,
    body: BrainSearchRequest,
  ): Promise<BrainSearchResponse> {
    return request<BrainSearchResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/brain/search`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/brain/recap
  async brainRecap(projectId: string, days = 1): Promise<BrainRecapReport> {
    return request<BrainRecapReport>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/brain/recap`,
      { query: { days } },
    );
  },

  // GET /api/projects/{project_id}/brain/session-writes
  async brainSessionWrites(
    projectId: string,
    days = 30,
  ): Promise<BrainSessionWriteRecord[]> {
    return request<BrainSessionWriteRecord[]>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/brain/session-writes`,
      { query: { days } },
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
      { timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },

  // POST /api/projects/{project_id}/codemap/query
  async query(projectId: string, body: QueryRequestBody): Promise<QueryResult> {
    return request<QueryResult>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/query`,
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },

  // POST /api/projects/{project_id}/codemap/path
  async path(projectId: string, body: PathRequestBody): Promise<QueryResult> {
    return request<QueryResult>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/path`,
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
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
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },

  // GET /api/projects/{project_id}/codemap/report
  async report(projectId: string): Promise<{ report: string }> {
    const raw = await requestText(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/report`,
      { timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
    const trimmed = raw.trim();
    if (trimmed.startsWith("{")) {
      try {
        const parsed: unknown = JSON.parse(trimmed);
        if (
          parsed !== null &&
          typeof parsed === "object" &&
          "report" in parsed &&
          typeof (parsed as { report?: unknown }).report === "string"
        ) {
          return { report: (parsed as { report: string }).report };
        }
      } catch {
        // Treat non-JSON text starting with '{' as plain text report
      }
    }
    return { report: raw };
  },

  // POST /api/projects/{project_id}/codemap/refresh
  async refresh(projectId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/codemap/refresh`,
      { timeoutMs: LONG_LLM_TIMEOUT_MS },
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
    return request<{ ok: boolean }>("POST", "/api/techintel/refresh", {
      body,
      timeoutMs: LONG_LLM_TIMEOUT_MS,
    });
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
    return request<{ ok: boolean }>("POST", "/api/techintel/maint", {
      body,
      timeoutMs: LONG_LLM_TIMEOUT_MS,
    });
  },

  // GET /api/techintel/updates
  async updates(projectId?: string, status?: string): Promise<unknown[]> {
    return request<unknown[]>("GET", "/api/techintel/updates", {
      query: { project_id: projectId, status },
    });
  },

  // POST /api/techintel/proposals/apply-all
  async applyAll(
    body?: ApplyAllProposalsRequest,
  ): Promise<ApplyAllProposalsResponse> {
    return request<ApplyAllProposalsResponse>(
      "POST",
      "/api/techintel/proposals/apply-all",
      { body: body ?? {}, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },
};

// ============================================================================
// Global/Project Rules Hub & Zero-to-Done Project Builder
// ============================================================================

export const rulesHub = {
  // GET /api/rules/overview
  async overview(projectId?: string | null): Promise<RulesOverviewResponse> {
    return request<RulesOverviewResponse>(
      "GET",
      "/api/rules/overview",
      projectId ? { query: { project_id: projectId } } : undefined,
    );
  },

  // POST /api/rules/format-and-save
  async formatAndSave(
    body: FormatAndSaveRuleRequest,
  ): Promise<FormatAndSaveRuleResponse> {
    return request<FormatAndSaveRuleResponse>("POST", "/api/rules/format-and-save", {
      body,
      timeoutMs: LONG_LLM_TIMEOUT_MS,
    });
  },
};

export const builder = {
  // GET /api/builder/state
  async state(): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("GET", "/api/builder/state");
  },

  // POST /api/builder/init
  async init(body: {
    name: string;
    description: string;
    folder_path: string;
  }): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("POST", "/api/builder/init", {
      body,
      timeoutMs: LONG_LLM_TIMEOUT_MS,
    });
  },

  // POST /api/builder/confirm-rules
  async confirmRules(): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("POST", "/api/builder/confirm-rules");
  },

  // POST /api/builder/queue/parse
  async parseQueue(text: string): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("POST", "/api/builder/queue/parse", {
      body: { text },
    });
  },

  // POST /api/builder/queue/load-path
  async loadQueuePath(path: string): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("POST", "/api/builder/queue/load-path", {
      body: { path },
    });
  },

  // POST /api/builder/pacing
  async setPacing(pacingMode: BuilderPacingMode): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("POST", "/api/builder/pacing", {
      body: { pacing_mode: pacingMode },
    });
  },

  // POST /api/builder/run
  async run(
    action: "next" | "next_5" | "all_until_quota" | "retry_current",
    pacingMode?: BuilderPacingMode,
  ): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("POST", "/api/builder/run", {
      body: {
        action,
        ...(pacingMode ? { pacing_mode: pacingMode } : {}),
      },
      timeoutMs: 0,
    });
  },

  // POST /api/builder/stop
  async stop(): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("POST", "/api/builder/stop");
  },

  // POST /api/builder/handoff
  async handoff(): Promise<BuilderHandoffResponse> {
    return request<BuilderHandoffResponse>("POST", "/api/builder/handoff", {
      timeoutMs: LONG_LLM_TIMEOUT_MS,
    });
  },

  // POST /api/builder/reset
  async reset(): Promise<BuilderSessionState> {
    return request<BuilderSessionState>("POST", "/api/builder/reset");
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
    const res = await request<
      | Record<string, RouteEntry>
      | {
          routes?: Record<string, RouteEntry>;
          effective_routes?: Record<string, RouteEntry>;
          default_source?: string;
        }
    >(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/llm/routes`,
    );
    if (res !== null && typeof res === "object" && "routes" in res) {
      const explicitRaw = res.routes;
      const explicit =
        explicitRaw !== null && typeof explicitRaw === "object" && !Array.isArray(explicitRaw)
          ? (explicitRaw as Record<string, RouteEntry>)
          : {};
      const effRaw = "effective_routes" in res ? res.effective_routes : undefined;
      const effective =
        effRaw !== null && typeof effRaw === "object" && !Array.isArray(effRaw)
          ? (effRaw as Record<string, RouteEntry>)
          : {};
      if (Object.keys(effective).length > 0) {
        return effective;
      }
      return explicit;
    }
    return res as Record<string, RouteEntry>;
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

  // GET /api/projects/{project_id}/profile
  async getProfile(projectId: string): Promise<UnifiedModelProfile> {
    return request<UnifiedModelProfile>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/profile`,
    );
  },

  // GET /api/projects/{project_id}/economics/summary
  async economicsSummary(projectId: string): Promise<ProjectEconomicsSummary> {
    return request<ProjectEconomicsSummary>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/economics/summary`,
    );
  },

  // PUT /api/projects/{project_id}/profile
  async putProfile(
    projectId: string,
    body: UpdateUnifiedProfileRequest,
  ): Promise<UnifiedModelProfile> {
    return request<UnifiedModelProfile>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/profile`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/llm/usage
  async usage(pid: string): Promise<ProjectUsageResponse> {
    return request<ProjectUsageResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(pid)}/llm/usage`,
    );
  },

  // GET /api/llm/execution-mode
  async globalExecutionMode(): Promise<GlobalExecutionModeResponse> {
    return request<GlobalExecutionModeResponse>("GET", "/api/llm/execution-mode");
  },

  // PUT /api/llm/execution-mode
  async setGlobalExecutionMode(
    mode: ExecutionMode,
  ): Promise<GlobalExecutionModeResponse> {
    return request<GlobalExecutionModeResponse>("PUT", "/api/llm/execution-mode", {
      body: { mode },
    });
  },

  // GET /api/projects/{project_id}/execution-mode
  async projectExecutionMode(
    projectId: string,
  ): Promise<ProjectExecutionModeResponse> {
    return request<ProjectExecutionModeResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/execution-mode`,
    );
  },

  // PUT /api/projects/{project_id}/execution-mode
  async setProjectExecutionMode(
    projectId: string,
    body: UpdateProjectExecutionModeRequest,
  ): Promise<ProjectExecutionModeResponse> {
    return request<ProjectExecutionModeResponse>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/execution-mode`,
      { body },
    );
  },

  // GET /api/projects/{project_id}/execution-mode/preflight
  async executionModePreflight(
    projectId: string,
  ): Promise<ExecutionModePreflight> {
    return request<ExecutionModePreflight>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/execution-mode/preflight`,
    );
  },

  // GET /api/llm/tiers/global
  async getGlobalTiers(): Promise<ModelTiersProfile> {
    return request<ModelTiersProfile>("GET", "/api/llm/tiers/global");
  },

  // PUT /api/llm/tiers/global
  async putGlobalTiers(body: ModelTiersProfile): Promise<ModelTiersProfile> {
    return request<ModelTiersProfile>("PUT", "/api/llm/tiers/global", { body });
  },

  // GET /api/projects/{project_id}/llm/tiers
  async getProjectTiers(projectId: string): Promise<ProjectModelTiersResponse> {
    return request<ProjectModelTiersResponse>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/llm/tiers`,
    );
  },

  // PUT /api/projects/{project_id}/llm/tiers
  async putProjectTiers(
    projectId: string,
    body: PutProjectModelTiersRequest,
  ): Promise<ProjectModelTiersResponse> {
    return request<ProjectModelTiersResponse>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/llm/tiers`,
      { body },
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
    const res = await request<string[] | { priority?: unknown }>(
      "GET",
      "/api/workers/priority",
    );
    if (Array.isArray(res)) {
      return res.filter((item): item is string => typeof item === "string");
    }
    if (
      res !== null &&
      typeof res === "object" &&
      "priority" in res &&
      Array.isArray(res.priority)
    ) {
      return res.priority.filter(
        (item): item is string => typeof item === "string",
      );
    }
    return [];
  },

  // PUT /api/workers/priority
  async putPriority(body: PutPriorityRequest): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>("PUT", "/api/workers/priority", { body });
  },

  // GET /api/projects/{project_id}/hooks/status
  async hooksStatus(projectId: string): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>(
      "GET",
      `/api/projects/${encodeURIComponent(projectId)}/hooks/status`,
    );
  },

  // POST /api/projects/{project_id}/hooks/install
  async installHooks(projectId: string): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/hooks/install`,
    );
  },

  // POST /api/projects/{project_id}/hooks/uninstall
  async uninstallHooks(projectId: string): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/hooks/uninstall`,
    );
  },

  // GET /api/workers/catalog
  // GET /api/workers/catalog
  async catalog(opts?: { coreOnly?: boolean }): Promise<CliToolCatalogResponse> {
    return request<CliToolCatalogResponse>(
      "GET",
      "/api/workers/catalog",
      opts?.coreOnly ? { query: { core_only: true } } : undefined,
    );
  },

  // POST /api/workers/{tool_id}/verify
  async verifyTool(toolId: string): Promise<CliToolVerifyResponse> {
    return request<CliToolVerifyResponse>(
      "POST",
      `/api/workers/${encodeURIComponent(toolId)}/verify`,
    );
  },

  // POST /api/workers/{tool_id}/sync-models
  async syncModels(toolId: string): Promise<CliToolSyncModelsResponse> {
    return request<CliToolSyncModelsResponse>(
      "POST",
      `/api/workers/${encodeURIComponent(toolId)}/sync-models`,
      { timeoutMs: LONG_LLM_TIMEOUT_MS },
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
      reviewer_tool_id?: string | null | undefined;
      reviewer_model_id?: string | null | undefined;
    },
  ): Promise<ProjectCliWorkerConfig> {
    return request<ProjectCliWorkerConfig>(
      "PUT",
      `/api/projects/${encodeURIComponent(projectId)}/workers/config`,
      { body: payload },
    );
  },

  customClis: {
    // GET /api/workers/custom-clis
    async list(): Promise<CustomCliListResponse> {
      return request<CustomCliListResponse>("GET", "/api/workers/custom-clis");
    },

    // POST /api/workers/custom-clis
    async create(body: CreateCustomCliRequest): Promise<CreateCustomCliResponse> {
      return request<CreateCustomCliResponse>("POST", "/api/workers/custom-clis", {
        body,
      });
    },

    // DELETE /api/workers/custom-clis/{tool_id}
    async remove(toolId: string): Promise<DeleteCustomCliResponse> {
      return request<DeleteCustomCliResponse>(
        "DELETE",
        `/api/workers/custom-clis/${encodeURIComponent(toolId)}`,
      );
    },

    // POST /api/workers/custom-clis/{tool_id}/test
    async test(toolId: string): Promise<CustomCliTestResult> {
      return request<CustomCliTestResult>(
        "POST",
        `/api/workers/custom-clis/${encodeURIComponent(toolId)}/test`,
      );
    },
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

  // POST /api/logs/error-event
  async postErrorEvent(body: ErrorEventCreateRequest): Promise<ErrorEventRecordDTO> {
    return request<ErrorEventRecordDTO>("POST", "/api/logs/error-event", { body });
  },

  // GET /api/logs/error-events
  async errorEvents(params?: {
    limit?: number | undefined;
    includeResolved?: boolean | undefined;
  }): Promise<ErrorEventListResponse> {
    return request<ErrorEventListResponse>("GET", "/api/logs/error-events", {
      query: {
        limit: params?.limit,
        include_resolved: params?.includeResolved,
      },
    });
  },

  // POST /api/logs/error-events/clear
  async clearErrorEvents(ids?: string[]): Promise<ErrorEventClearResponse> {
    return request<ErrorEventClearResponse>("POST", "/api/logs/error-events/clear", {
      body: ids !== undefined ? { ids } : {},
    });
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

function normalizeDoctorStatus(raw: unknown): DoctorStatus {
  if (raw === "WARN" || raw === "FAIL" || raw === "OK") {
    return raw;
  }
  return "OK";
}

function normalizeDoctorChecks(items: unknown[]): NormalizedDoctorCheck[] {
  const out: NormalizedDoctorCheck[] = [];
  for (const item of items) {
    if (!isRecord(item)) continue;
    const rawId =
      typeof item.id === "string" && item.id.trim().length > 0 ? item.id.trim() : undefined;
    const rawGroup =
      typeof item.group === "string" && item.group.trim().length > 0
        ? item.group.trim()
        : undefined;
    const rawTitle = typeof item.title === "string" ? item.title.trim() : "";
    const rawCheck = typeof item.check === "string" ? item.check.trim() : "";
    const check = rawTitle || rawCheck || rawId || "Diagnostic check";
    const status = normalizeDoctorStatus(item.status);
    const cause = typeof item.cause === "string" ? item.cause : undefined;
    const fixCommand =
      typeof item.fix_command === "string" && item.fix_command.trim().length > 0
        ? item.fix_command
        : undefined;
    out.push({
      check,
      status,
      ...(cause !== undefined ? { cause } : {}),
      ...(fixCommand !== undefined ? { fix_command: fixCommand } : {}),
      ...(rawId !== undefined ? { id: rawId } : {}),
      ...(rawGroup !== undefined ? { group: rawGroup } : {}),
    });
  }
  return out;
}

export function normalizeDoctorReport(raw: unknown): DoctorReportNormalized {
  if (!isRecord(raw)) {
    return { ok: true, checks: [] };
  }

  let checks: NormalizedDoctorCheck[] = [];
  if (Array.isArray(raw.results)) {
    checks = normalizeDoctorChecks(raw.results);
  } else if (Array.isArray(raw.checks)) {
    checks = normalizeDoctorChecks(raw.checks);
  }

  const overall =
    typeof raw.overall === "string"
      ? normalizeDoctorStatus(raw.overall)
      : checks.some((c) => c.status === "FAIL")
      ? "FAIL"
      : checks.some((c) => c.status === "WARN")
      ? "WARN"
      : "OK";

  const ok = typeof raw.ok === "boolean" ? raw.ok : overall !== "FAIL";

  let counts: Record<string, number> | undefined;
  if (isRecord(raw.counts)) {
    const parsedCounts: Record<string, number> = {};
    for (const [k, v] of Object.entries(raw.counts)) {
      if (typeof v === "number") {
        parsedCounts[k] = v;
      }
    }
    counts = parsedCounts;
  }

  let outcomes: DoctorFixOutcome[] | undefined;
  if (Array.isArray(raw.outcomes)) {
    outcomes = raw.outcomes
      .filter((entry): entry is Record<string, unknown> => isRecord(entry))
      .map((entry) => ({
        check_id: typeof entry.check_id === "string" ? entry.check_id : "",
        applied: Boolean(entry.applied),
        message: typeof entry.message === "string" ? entry.message : "",
      }));
  }

  return {
    ok,
    overall,
    ...(counts !== undefined ? { counts } : {}),
    checks,
    ...(outcomes !== undefined ? { outcomes } : {}),
  };
}

export const doctor = {
  // GET /api/doctor
  async diagnose(): Promise<DoctorReportNormalized> {
    const raw = await request<unknown>("GET", "/api/doctor");
    return normalizeDoctorReport(raw);
  },

  // POST /api/doctor/fix
  async fixSafe(): Promise<DoctorReportNormalized> {
    const raw = await request<unknown>("POST", "/api/doctor/fix");
    return normalizeDoctorReport(raw);
  },

  // POST /api/doctor/deep-scan/start
  async startDeepScan(
    body?: DeepScanStartRequest,
  ): Promise<DeepScanStartResponse> {
    return request<DeepScanStartResponse>("POST", "/api/doctor/deep-scan/start", {
      body: body ?? {},
    });
  },

  // GET /api/doctor/deep-scan/latest
  async getLatestDeepScan(): Promise<DeepScanRunView | null> {
    return request<DeepScanRunView | null>("GET", "/api/doctor/deep-scan/latest");
  },

  // GET /api/doctor/deep-scan/{scan_id}
  async getDeepScan(scanId: string): Promise<DeepScanRunView> {
    return request<DeepScanRunView>(
      "GET",
      `/api/doctor/deep-scan/${encodeURIComponent(scanId)}`,
    );
  },

  // POST /api/doctor/deep-scan/{scan_id}/cancel
  async cancelDeepScan(scanId: string): Promise<DeepScanRunView> {
    return request<DeepScanRunView>(
      "POST",
      `/api/doctor/deep-scan/${encodeURIComponent(scanId)}/cancel`,
    );
  },

  // POST /api/doctor/deep-scan/{scan_id}/fix-safe
  async fixSafeDeepScan(scanId: string): Promise<DeepScanFixSafeResponse> {
    return request<DeepScanFixSafeResponse>(
      "POST",
      `/api/doctor/deep-scan/${encodeURIComponent(scanId)}/fix-safe`,
    );
  },
};

export const system = {
  // GET /api/system/preferences
  async getPreferences(): Promise<UiPreferences> {
    return request<UiPreferences>("GET", "/api/system/preferences");
  },

  // PUT /api/system/preferences
  async updatePreferences(body: PatchUiPreferencesRequest): Promise<UiPreferences> {
    return request<UiPreferences>("PUT", "/api/system/preferences", { body });
  },

  // POST /api/system/self-update
  async selfUpdate(
    body?: SelfUpdateTriggerRequest,
  ): Promise<SelfUpdateTriggerResponse> {
    const payload = body ?? { auto_restart: true };
    const response = await request<SelfUpdateTriggerResponse>(
      "POST",
      "/api/system/self-update",
      { body: payload },
    );
    if (payload.auto_restart !== false) {
      suppressNetworkErrorReporting(30_000);
    }
    return response;
  },
};

export const harness = {
  // POST /api/projects/{project_id}/harness/update
  async update(
    projectId: string,
    body: HarnessUpdateRequest,
  ): Promise<HarnessUpdateResponse> {
    return request<HarnessUpdateResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/harness/update`,
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },

  // POST /api/projects/{project_id}/harness/apply
  async apply(
    projectId: string,
    stageId: string,
  ): Promise<StagedActionResponse> {
    const body: StagedActionRequest = { stage_id: stageId };
    return request<StagedActionResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/harness/apply`,
      { body },
    );
  },

  // POST /api/projects/{project_id}/harness/rollback
  async rollback(
    projectId: string,
    stageId: string,
  ): Promise<StagedActionResponse> {
    const body: StagedActionRequest = { stage_id: stageId };
    return request<StagedActionResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(projectId)}/harness/rollback`,
      { body },
    );
  },
};


// ============================================================================
// Prompt Studio (0-Token Compiler, 1-Call Synthesizer, Optional Verifier)
// ============================================================================

export const promptStudio = {
  // POST /api/projects/{pid}/prompt-studio/compile
  async compile(pid: string, body: PromptCompileRequest): Promise<PromptCompileResponse> {
    return request<PromptCompileResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/prompt-studio/compile`,
      { body },
    );
  },

  // POST /api/projects/{pid}/prompt-studio/synthesize
  async synthesize(
    pid: string,
    body: PromptSynthesizeRequest,
  ): Promise<PromptSynthesizeResponse> {
    return request<PromptSynthesizeResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/prompt-studio/synthesize`,
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },

  // POST /api/projects/{pid}/prompt-studio/verify
  async verify(pid: string, body: PromptVerifyRequest = {}): Promise<PromptVerifyResponse> {
    return request<PromptVerifyResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/prompt-studio/verify`,
      { body },
    );
  },
};

export const googlePro = {
  // GET /api/google-pro/status
  async status(): Promise<GoogleProStatusResponse> {
    return request<GoogleProStatusResponse>("GET", "/api/google-pro/status");
  },

  // POST /api/projects/{pid}/google-pro/semantic-search
  async semanticSearch(
    pid: string,
    body: GoogleProSemanticSearchRequest,
  ): Promise<GoogleProSemanticSearchResponse> {
    return request<GoogleProSemanticSearchResponse>(
      "POST",
      `/api/projects/${encodeURIComponent(pid)}/google-pro/semantic-search`,
      { body, timeoutMs: LONG_LLM_TIMEOUT_MS },
    );
  },
};
