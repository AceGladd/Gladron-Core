/**
 * Mock backend harness for Playwright end-to-end tests.
 * Uses Playwright's page.route for /api/** and page.routeWebSocket for /ws/stream.
 * Enforces zero-external-network invariants and tracks page/console errors.
 */

import type { Page, WebSocketRoute } from "@playwright/test";
import type {
  CliToolEntry,
  CustomEndpointRegisterPayload,
  FlightLogEntryDTO,
  ProjectCliWorkerConfig,
  SafetyModesConfig,
} from "../src/api/types";

export interface MockBackendState {
  authenticated: boolean;
  user: string;
  projectId: string;
  runState: string;
  runVersion: number;
  modules: Array<{
    id: string;
    title: string;
    status: string;
    dependencies: string[];
    order_index: number;
    code_attempts?: number;
  }>;
  currentModuleId: string | null;
  autoPilot: boolean;
  vaultKeys: Array<{ name: string; hasValue: boolean }>;
  forkResolved: boolean;
  commandsReceived: Array<{ cmd: string; body?: unknown }>;
  whispersReceived: string[];
}

export interface MockHarness {
  state: MockBackendState;
  sendStreamEvent: (type: string, payload: unknown) => void;
  sendRunStateChange: (newState: string, moduleId?: string | null) => void;
  sendModuleStatusChange: (moduleId: string, status: string) => void;
  waitForWs: () => Promise<void>;
  errors: string[];
}

export async function setupMockBackend(
  page: Page,
  initialStatePartial?: Partial<MockBackendState>
): Promise<MockHarness> {
  const errors: string[] = [];

  // Default mock state
  const state: MockBackendState = {
    authenticated: true,
    user: "operator",
    projectId: "proj-1",
    runState: "IDLE",
    runVersion: 1,
    modules: [
      {
        id: "mod-1",
        title: "Foundation Layer",
        status: "PENDING",
        dependencies: [],
        order_index: 1,
        code_attempts: 0,
      },
      {
        id: "mod-2",
        title: "API Layer",
        status: "PENDING",
        dependencies: ["mod-1"],
        order_index: 2,
        code_attempts: 0,
      },
    ],
    currentModuleId: null,
    autoPilot: false,
    vaultKeys: [{ name: "openai", hasValue: true }],
    forkResolved: false,
    commandsReceived: [],
    whispersReceived: [],
    ...initialStatePartial,
  };

  let dailyBudgetUsd: number | null = 10.0;
  const spentTodayUsd = 1.25;
  let safetyConfig: SafetyModesConfig = {
    mutation_mode: "warn",
    red_team: "advisory",
    visual_gate: "auto",
    strict_mode: true,
  };
  let workerConfig: ProjectCliWorkerConfig = {
    project_id: state.projectId,
    active_tool_id: "claude_code",
    active_model_id: "claude-sonnet-4-5",
    auto_sync_models: true,
    updated_at: "2026-11-14T18:00:00Z",
  };
  const customModels: Array<{
    id: string;
    provider: string;
    context_window: number | null;
    input_price_per_mtok: number | null;
    output_price_per_mtok: number | null;
    tags: string[];
  }> = [];

  const cliTools: CliToolEntry[] = [
    {
      tool_id: "opencode",
      display_name: "OpenCode CLI",
      brand: "opencode",
      binary_names: ["opencode"],
      installed: false,
      resolved_path: null,
      version: null,
      default_model: "claude-sonnet-4-5",
      available_models: [
        {
          id: "claude-sonnet-4-5",
          display_name: "claude-sonnet-4-5",
          provider: "anthropic",
          brand: "anthropic",
          context_window: 200000,
          input_price_per_mtok: 3.0,
          output_price_per_mtok: 15.0,
          recommended: true,
        },
      ],
      setup_steps: [
        {
          step_number: 1,
          title: "Verify runtime prerequisite",
          description: "Ensure Node.js/npm or Go is available on PATH.",
          command: "node --version",
          verification_hint: "Expected Node.js v20+ output.",
        },
        {
          step_number: 2,
          title: "Install OpenCode CLI",
          description: "Install the OpenCode CLI package globally.",
          command: "npm install -g opencode-ai",
          verification_hint: "Install finishes cleanly.",
        },
        {
          step_number: 3,
          title: "Configure API credentials",
          description: "Set OPENAI_API_KEY in PowerShell.",
          command: "$env:OPENAI_API_KEY = 'sk-...'",
          verification_hint: "Environment variable set.",
        },
        {
          step_number: 4,
          title: "Verify CLI installation",
          description: "Check version on PATH.",
          command: "opencode --version",
          verification_hint: "Prints version string.",
        },
        {
          step_number: 5,
          title: "Save selection in Gladron Core",
          description: "Click Save CLI Configuration.",
          command: "glc workers select opencode",
          verification_hint: "Badge turns active.",
        },
      ],
      docs_url: "https://opencode.ai/docs",
      env_var_name: "OPENAI_API_KEY",
    },
    {
      tool_id: "claude_code",
      display_name: "Claude Code CLI",
      brand: "claude_code",
      binary_names: ["claude"],
      installed: true,
      resolved_path: "C:/Users/operator/AppData/Roaming/npm/claude.cmd",
      version: "1.0.24",
      default_model: "claude-sonnet-4-5",
      available_models: [
        {
          id: "claude-sonnet-4-5",
          display_name: "claude-sonnet-4-5",
          provider: "anthropic",
          brand: "anthropic",
          context_window: 200000,
          input_price_per_mtok: 3.0,
          output_price_per_mtok: 15.0,
          recommended: true,
        },
      ],
      setup_steps: [
        {
          step_number: 1,
          title: "Verify runtime prerequisite",
          description: "Ensure Node.js is installed.",
          command: "node --version",
          verification_hint: "Expected v20+.",
        },
        {
          step_number: 2,
          title: "Install Claude Code CLI",
          description: "Install Anthropic Claude Code CLI.",
          command: "npm install -g @anthropic-ai/claude-code",
          verification_hint: "CLI installed.",
        },
        {
          step_number: 3,
          title: "Configure API key",
          description: "Set ANTHROPIC_API_KEY in session.",
          command: "$env:ANTHROPIC_API_KEY = 'sk-ant-...'",
          verification_hint: "Key set.",
        },
        {
          step_number: 4,
          title: "Verify CLI installation",
          description: "Run claude --version.",
          command: "claude --version",
          verification_hint: "Version displayed.",
        },
        {
          step_number: 5,
          title: "Save selection in Gladron Core",
          description: "Save project worker config.",
          command: "claude -p 'ready'",
          verification_hint: "Config persisted.",
        },
      ],
      docs_url: "https://docs.anthropic.com/en/docs/claude-code/overview",
      env_var_name: "ANTHROPIC_API_KEY",
    },
    {
      tool_id: "antigravity",
      display_name: "Antigravity CLI",
      brand: "antigravity",
      binary_names: ["agy", "antigravity"],
      installed: true,
      resolved_path: "C:/Program Files/Antigravity/bin/agy.cmd",
      version: "2.0.0",
      default_model: "gemini-3.8-flash",
      available_models: [
        {
          id: "gemini-3.8-flash",
          display_name: "gemini-3.8-flash",
          provider: "gemini",
          brand: "gemini",
          context_window: 1048576,
          input_price_per_mtok: 0.4,
          output_price_per_mtok: 1.2,
          recommended: true,
        },
      ],
      setup_steps: [],
      docs_url: "https://antigravity.google/docs",
      env_var_name: "GEMINI_API_KEY",
    },
    {
      tool_id: "codex",
      display_name: "OpenAI Codex CLI",
      brand: "codex",
      binary_names: ["codex"],
      installed: false,
      resolved_path: null,
      version: null,
      default_model: "gpt-4o",
      available_models: [
        {
          id: "gpt-4o",
          display_name: "gpt-4o",
          provider: "openai",
          brand: "openai",
          context_window: 128000,
          input_price_per_mtok: 2.5,
          output_price_per_mtok: 10.0,
          recommended: true,
        },
      ],
      setup_steps: [],
      docs_url: "https://github.com/openai/codex",
      env_var_name: "OPENAI_API_KEY",
    },
    {
      tool_id: "gemini_cli",
      display_name: "Gemini CLI",
      brand: "gemini_cli",
      binary_names: ["gemini"],
      installed: false,
      resolved_path: null,
      version: null,
      default_model: "gemini-2.5-pro",
      available_models: [
        {
          id: "gemini-2.5-pro",
          display_name: "gemini-2.5-pro",
          provider: "gemini",
          brand: "gemini",
          context_window: 1048576,
          input_price_per_mtok: 1.25,
          output_price_per_mtok: 10.0,
          recommended: true,
        },
      ],
      setup_steps: [],
      docs_url: "https://github.com/google-gemini/gemini-cli",
      env_var_name: "GEMINI_API_KEY",
    },
    {
      tool_id: "aider",
      display_name: "Aider CLI",
      brand: "aider",
      binary_names: ["aider"],
      installed: false,
      resolved_path: null,
      version: null,
      default_model: "deepseek-chat",
      available_models: [
        {
          id: "deepseek-chat",
          display_name: "deepseek-chat",
          provider: "deepseek",
          brand: "deepseek",
          context_window: 128000,
          input_price_per_mtok: 0.27,
          output_price_per_mtok: 1.1,
          recommended: true,
        },
      ],
      setup_steps: [],
      docs_url: "https://aider.chat/docs/",
      env_var_name: "OPENAI_API_KEY",
    },
  ];

  let flightSeq = 1;
  const flightEntries: FlightLogEntryDTO[] = [
    {
      seq: 1,
      ts: "2026-11-14T18:00:00Z",
      source: "lifecycle",
      category: "lifespan.startup",
      level: "INFO",
      component: "bootstrap",
      message: "Backend lifespan initialized",
      detail: {},
      duration_ms: null,
    },
  ];

  // Ensure setTimeout and clearTimeout are bound to window to prevent Illegal invocation
  await page.addInitScript(() => {
    window.setTimeout = window.setTimeout.bind(window);
    window.clearTimeout = window.clearTimeout.bind(window);
  });

  // Monitor uncaught errors and console errors
  page.on("pageerror", (err) => {
    errors.push(`PageError: ${err.message} at ${err.stack ?? "no stack"}`);
  });

  page.on("console", (msg) => {
    if (msg.type() === "error") {
      const text = msg.text();
      // Ignore known benign connection retries if any
      if (!text.includes("favicon.ico")) {
        errors.push(`ConsoleError: ${text}`);
      }
    }
  });

  // Verify page makes ZERO requests to any host other than 127.0.0.1 or localhost
  page.on("request", (req) => {
    const url = new URL(req.url());
    if (url.hostname !== "127.0.0.1" && url.hostname !== "localhost") {
      errors.push(`Disallowed external request: ${req.url()}`);
    }
  });

  // Intercept WebSocket route for /ws/stream
  let activeWs: WebSocketRoute | null = null;
  let wsConnectedResolver: (() => void) | null = null;
  const wsConnectedPromise = new Promise<void>((resolve) => {
    wsConnectedResolver = resolve;
  });

  let seqCounter = 1;

  await page.routeWebSocket("**/ws/stream**", (ws) => {
    activeWs = ws;
    wsConnectedResolver?.();
    ws.send(
      JSON.stringify({
        seq: 1,
        event_seq: 1,
        project_id: state.projectId,
        type: "notification",
        timestamp: new Date().toISOString(),
        payload: { message: "Connected to Gladron stream", level: "info" },
      })
    );
  });

  function waitForWs(): Promise<void> {
    if (activeWs) return Promise.resolve();
    return wsConnectedPromise;
  }

  function sendStreamEvent(type: string, payload: unknown): void {
    seqCounter++;
    if (activeWs) {
      activeWs.send(
        JSON.stringify({
          seq: seqCounter,
          event_seq: seqCounter,
          project_id: state.projectId,
          type,
          timestamp: new Date().toISOString(),
          payload,
        })
      );
    }
  }

  function sendRunStateChange(newState: string, moduleId?: string | null): void {
    const fromState = state.runState;
    state.runState = newState;
    if (moduleId !== undefined) {
      state.currentModuleId = moduleId;
    }
    state.runVersion = (state.runVersion ?? 1) + 1;
    sendStreamEvent("run_state_changed", {
      from: fromState,
      to: newState,
      reason: "state transition",
      version: state.runVersion,
    });
  }

  function sendModuleStatusChange(moduleId: string, status: string): void {
    const mod = state.modules.find((m) => m.id === moduleId);
    if (mod) {
      mod.status = status;
    }
    sendStreamEvent("module_status_changed", {
      module_id: moduleId,
      order_index: mod?.order_index ?? 1,
      status,
      code_attempts: mod?.code_attempts ?? 1,
    });
  }

  // Intercept HTTP API routes
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const pathname = url.pathname;
    const method = req.method();

    // 0. WebSocket Ticket
    if (
      (pathname === "/api/ws-ticket" || pathname === "/api/ws/ticket") &&
      method === "POST"
    ) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ticket: "ws_ticket_mock_123" }),
      });
      return;
    }

    // 1. Session
    if (pathname === "/api/session") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          authenticated: state.authenticated,
          user: state.user,
          project_id: state.projectId,
        }),
      });
      return;
    }

    // 2. Projects list
    if (pathname === "/api/projects" && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(
          state.projectId
            ? [
                {
                  id: state.projectId,
                  name: "Sample App",
                  repo_path: "C:/repos/sample",
                  base_branch: "master",
                  created_at: "2026-11-08T00:00:00Z",
                },
              ]
            : []
        ),
      });
      return;
    }

    // 3. Project detail
    if (pathname === `/api/projects/${state.projectId}` && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          id: state.projectId,
          name: "Sample App",
          repo_path: "C:/repos/sample",
          base_branch: "master",
          created_at: "2026-11-08T00:00:00Z",
        }),
      });
      return;
    }

    // 4. Project run state
    if (pathname === `/api/projects/${state.projectId}/run` && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          projectId: state.projectId,
          runState: state.runState,
          modules: state.modules,
          currentModuleId: state.currentModuleId,
          autoPilot: state.autoPilot,
          manualOverride: false,
        }),
      });
      return;
    }

    // 5. Control commands (e.g. /control/{command} or /control/whisper)
    if (
      (pathname === `/api/projects/${state.projectId}/control` ||
        pathname.startsWith(`/api/projects/${state.projectId}/control/`)) &&
      method === "POST"
    ) {
      if (pathname.endsWith("/whisper")) {
        const body = req.postDataJSON() as { hint?: string; text?: string };
        const whisperHint = body?.hint || body?.text || "";
        state.whispersReceived.push(whisperHint);
        sendRunStateChange("WORKING", state.currentModuleId);
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ ok: true, state: "WORKING", message: "Whisper acknowledged" }),
        });
        return;
      }

      const cmd = pathname.split("/").pop() ?? "unknown";
      state.commandsReceived.push({ cmd });

      if (cmd === "approve") {
        sendRunStateChange("WORKING", "mod-2");
      } else if (cmd === "abort") {
        sendRunStateChange("ABORTED");
      }

      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ok: true,
          state: state.runState,
          message: `Command ${cmd} processed`,
        }),
      });
      return;
    }

    // 7. Planning / Plan
    if (pathname === `/api/projects/${state.projectId}/planning/plan`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "APPROVED",
          modules: state.modules,
          problems: [],
        }),
      });
      return;
    }

    // 8. Stack Assessments
    if (pathname === `/api/projects/${state.projectId}/planning/assessments`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([
          {
            name: "FastAPI",
            ops_overhead: "LOW",
            windows_compat: "LOW",
            attack_surface: "LOW",
            footprint: "LOW",
            recommendation: "KEEP",
            rationales: {
              ops_overhead: "standard",
              windows_compat: "full",
              attack_surface: "minimal",
              footprint: "small",
            },
            evidence: [],
            alternatives: [],
          },
        ]),
      });
      return;
    }

    // 9. Forks list
    if (pathname === `/api/projects/${state.projectId}/planning/forks` && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([
          {
            id: "fork-1",
            question: "Which database engine should be used?",
            status: state.forkResolved ? "RESOLVED" : "PENDING",
            options: [
              {
                id: "opt-sqlite",
                label: "SQLite (WAL mode)",
                description: "Local embedded file database",
                recommended: true,
              },
              {
                id: "opt-postgres",
                label: "PostgreSQL",
                description: "Client-server database",
              },
            ],
            selected_option_id: state.forkResolved ? "opt-sqlite" : null,
          },
        ]),
      });
      return;
    }

    // 10. Fork resolution POST
    if (
      pathname.startsWith(`/api/projects/${state.projectId}/planning/forks/`) &&
      method === "POST"
    ) {
      state.forkResolved = true;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ok: true,
          fork: {
            id: "fork-1",
            status: "RESOLVED",
            selected_option_id: "opt-sqlite",
          },
        }),
      });
      return;
    }

    // 11. Footprint & Packaging
    if (pathname === `/api/projects/${state.projectId}/planning/footprint`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          rows: [{ name: "disk", current: "12 MB", budget: "50 MB", status: "OK" }],
          packaging: [{ id: "single-exe", name: "Single Executable", selected: true }],
        }),
      });
      return;
    }

    // 12. Brain files & tree
    if (
      pathname === `/api/projects/${state.projectId}/brain/files` ||
      pathname === `/api/projects/${state.projectId}/brain/tree`
    ) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          files: ["Core.md", "Rules.md", "Last-Session.md"],
        }),
      });
      return;
    }

    // 13. Brain file content
    if (pathname === `/api/projects/${state.projectId}/brain/file`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          path: "Core.md",
          content: "# Core Invariants\nRule 1: Always verify.",
          truncated: false,
        }),
      });
      return;
    }

    // Brain ADRs
    if (pathname === `/api/projects/${state.projectId}/adrs`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([]),
      });
      return;
    }

    // Brain Proposals
    if (pathname === `/api/projects/${state.projectId}/proposals`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([]),
      });
      return;
    }

    // 14. Codemap status
    if (pathname === `/api/projects/${state.projectId}/codemap/status`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          provider: "graphify",
          version: "1.0.0",
          commit_sha: "a1b2c3d",
          built_at: "2026-11-08T12:00:00Z",
          node_count: 12,
          edge_count: 18,
          degraded: false,
        }),
      });
      return;
    }

    // 15. Tech Radar / components / profiles / updates
    if (
      pathname === `/api/projects/${state.projectId}/techintel/radar` ||
      pathname === "/api/techintel/components"
    ) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([
          {
            id: "fastapi",
            kind: "library",
            pinned: "0.115.0",
            latest_stable: "0.115.0",
            status: "CURRENT",
            license: "MIT",
          },
        ]),
      });
      return;
    }

    if (pathname === "/api/techintel/updates") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([]),
      });
      return;
    }

    if (pathname === "/api/techintel/profiles") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([
          {
            name: "fastapi",
            ecosystem: "pypi",
            verdict: "TRUSTED",
          },
        ]),
      });
      return;
    }

    if (pathname === "/api/techintel/lock") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({}),
      });
      return;
    }

    // 16. LLM Budget & Custom Endpoints
    const budgetMatch = /^\/api\/projects\/([^/]+)\/llm\/budget$/.exec(pathname);
    if (budgetMatch !== null) {
      if (method === "PUT") {
        const rawBody = req.postDataJSON() as Record<string, unknown> | null;
        const candidate =
          typeof rawBody?.budget === "number"
            ? rawBody.budget
            : typeof rawBody?.budget_usd === "number"
              ? rawBody.budget_usd
              : null;
        if (candidate !== null) {
          dailyBudgetUsd = candidate;
        }
      }
      const remaining =
        dailyBudgetUsd === null ? null : Math.max(0, dailyBudgetUsd - spentTodayUsd);
      const shareUsed =
        dailyBudgetUsd === null || dailyBudgetUsd === 0
          ? 0
          : spentTodayUsd / dailyBudgetUsd;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          spent_today: spentTodayUsd,
          budget: dailyBudgetUsd,
          remaining,
          share_used: shareUsed,
          warn: shareUsed >= 0.8,
        }),
      });
      return;
    }

    if (pathname === "/api/llm/endpoints" && method === "POST") {
      const body = (req.postDataJSON() ?? {}) as Partial<CustomEndpointRegisterPayload>;
      const registeredModel = {
        id: body.model_id ?? "custom-model",
        provider: body.provider ?? "custom",
        context_window: body.context_window ?? 128000,
        input_price_per_mtok: body.input_price_per_mtok ?? 0,
        output_price_per_mtok: body.output_price_per_mtok ?? 0,
        tags: ["coding"],
      };
      customModels.push(registeredModel);
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          registered: true,
          model: registeredModel,
          base_url: body.base_url ?? "http://127.0.0.1:11434/v1",
        }),
      });
      return;
    }

    // 16b. Project Safety Modes
    const safetyMatch = /^\/api\/projects\/([^/]+)\/safety$/.exec(pathname);
    if (safetyMatch !== null) {
      if (method === "PUT") {
        const body = (req.postDataJSON() ?? {}) as Partial<SafetyModesConfig>;
        safetyConfig = {
          mutation_mode: body.mutation_mode ?? safetyConfig.mutation_mode,
          red_team: body.red_team ?? safetyConfig.red_team,
          visual_gate: body.visual_gate ?? safetyConfig.visual_gate,
          strict_mode: body.strict_mode ?? safetyConfig.strict_mode,
        };
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(safetyConfig),
      });
      return;
    }

    // 16b2. V6 Unified Profile, Deep Analysis Report & Auto-Build
    const profileMatch = /^\/api\/projects\/([^/]+)\/profile$/.exec(pathname);
    if (profileMatch !== null) {
      const body = method === "PUT" ? ((req.postDataJSON() ?? {}) as Record<string, unknown>) : {};
      const toolId = typeof body.tool_id === "string" && body.tool_id ? body.tool_id : "antigravity";
      const modelId = typeof body.model === "string" && body.model ? body.model : "gemini-4-neon-high";
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          active_tool_id: toolId,
          active_provider: "antigravity_cli",
          primary_model: modelId,
          fast_provider: "antigravity_cli",
          fast_model: "gemini-3.8-flash-low",
          reviewer_provider: "antigravity_cli",
          reviewer_model: "claude-sonnet-5-5-high",
          execution_mode: "cli",
          ready: true,
          summary: `${toolId} -> antigravity_cli/${modelId}`,
        }),
      });
      return;
    }

    const analysisRepMatch = /^\/api\/projects\/([^/]+)\/analysis\/report$/.exec(pathname);
    if (analysisRepMatch !== null) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          project_id: analysisRepMatch[1],
          analyzed_at: "2026-11-21T20:00:00Z",
          commit_sha: "0".repeat(40),
          codemap_provider: "builtin_ast",
          codemap_nodes: 24,
          codemap_edges: 18,
          repomap_tokens: 420,
          repomap_files: 6,
          verify_suites: [],
          tool_checks: [
            {
              tool_id: "codemap:builtin_ast",
              category: "codemap",
              status: "passed",
              summary: "24 nodes / 18 edges",
              findings_count: 0,
              duration_ms: 80,
              repair_attempted: false,
              repair_note: null,
              command_preview: null,
            },
          ],
          brain_artifacts_verified: { "Core.md": true, "Rules.md": true, "REPO_MAP.md": true },
          brain_llm_synthesized: true,
          self_check_passed: true,
          self_check_notes: [],
        }),
      });
      return;
    }

    const autobuildMatch = /^\/api\/projects\/([^/]+)\/autobuild\/(start|status|pause|resume|abort)$/.exec(pathname);
    if (autobuildMatch !== null) {
      const pid = autobuildMatch[1];
      const action = autobuildMatch[2];
      if (action === "pause" || action === "resume" || action === "abort") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ ok: true, state: action.toUpperCase(), message: `${action} ok` }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          project_id: pid,
          run_state: action === "start" ? "PREPARING" : "IDLE",
          phase: action === "start" ? "building" : "idle",
          autonomy_mode: "silent_autopilot",
          unlimited_modules: true,
          total_modules: action === "start" ? 3 : 0,
          passed_modules: 0,
          failed_or_halted_modules: 0,
          current_module_id: action === "start" ? "m1" : null,
          current_module_title: action === "start" ? "Frozen Types Contract" : null,
          current_attempt: action === "start" ? 1 : 0,
          resume_at_utc: null,
          started_at_utc: action === "start" ? "2026-11-21T20:00:00Z" : null,
          recent_milestones: action === "start" ? ["Approved 3-module plan"] : [],
          token_totals: {},
        }),
      });
      return;
    }

    // 16c. Coding CLI Workers Catalog, Verify & Project Config
    if (pathname === "/api/llm/execution-mode") {
      if (method === "PUT") {
        const rawBody = req.postDataJSON() as { mode?: string } | null;
        const nextMode = rawBody?.mode ?? "cli";
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            mode: nextMode,
            available_modes: ["cli", "direct_api", "hybrid"],
            configured_api_providers: [],
            available_cli_providers: ["antigravity"],
          }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          mode: "cli",
          available_modes: ["cli", "direct_api", "hybrid"],
          configured_api_providers: [],
          available_cli_providers: ["antigravity"],
        }),
      });
      return;
    }

    const projectModeMatch = /^\/api\/projects\/([^/]+)\/execution-mode(\/preflight)?$/.exec(pathname);
    if (projectModeMatch !== null) {
      const targetPid = decodeURIComponent(projectModeMatch[1] ?? "p1");
      const isPreflightOnly = Boolean(projectModeMatch[2]);
      const preflightPayload = {
        mode: "cli",
        global_mode: "cli",
        source: "global",
        ready: true,
        status: "ready",
        summary: "CLI Subscription mode ready via antigravity.",
        missing_requirements: [],
        configured_api_providers: [],
        available_cli_providers: ["antigravity"],
        available_worker_adapters: ["claude", "agy"],
        active_cli_provider: "antigravity",
        active_coder_tool: "claude",
        active_reviewer_tool: null,
      };
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(
          isPreflightOnly
            ? preflightPayload
            : {
                project_id: targetPid,
                mode: "cli",
                global_mode: "cli",
                source: "global",
                cli_provider: "antigravity",
                preflight: preflightPayload,
              },
        ),
      });
      return;
    }

    if (pathname === "/api/workers/custom-clis" && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: [], errors: [] }),
      });
      return;
    }

    if (pathname === "/api/workers/catalog" && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          tools: cliTools,
          synced_at: "2026-11-14T18:00:00Z",
        }),
      });
      return;
    }

    const verifyToolMatch = /^\/api\/workers\/([^/]+)\/verify$/.exec(pathname);
    if (verifyToolMatch !== null && method === "POST") {
      const toolId = decodeURIComponent(verifyToolMatch[1] ?? "");
      const found = cliTools.find((entry) => entry.tool_id === toolId) ?? cliTools[0];
      if (!found) {
        await route.fulfill({
          status: 404,
          contentType: "application/json",
          body: JSON.stringify({ error: { code: "NOT_FOUND", message: "Unknown CLI tool" } }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          tool: found,
          ready: found.installed,
          diagnostic: found.installed
            ? `${found.display_name} detected at ${found.resolved_path} (${found.version})`
            : `${found.display_name} executable (${found.binary_names.join(", ")}) was not found on PATH`,
        }),
      });
      return;
    }

    const workerConfigMatch = /^\/api\/projects\/([^/]+)\/workers\/config$/.exec(pathname);
    if (workerConfigMatch !== null) {
      const pid = decodeURIComponent(workerConfigMatch[1] ?? state.projectId);
      if (method === "PUT") {
        const body = (req.postDataJSON() ?? {}) as Partial<ProjectCliWorkerConfig>;
        workerConfig = {
          project_id: pid,
          active_tool_id: body.active_tool_id ?? workerConfig.active_tool_id,
          active_model_id: body.active_model_id ?? workerConfig.active_model_id,
          auto_sync_models: body.auto_sync_models ?? workerConfig.auto_sync_models,
          updated_at: new Date().toISOString(),
        };
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ...workerConfig,
          project_id: pid,
        }),
      });
      return;
    }

    // 16d. Continuous Flight Recorder Logs
    if (pathname === "/api/logs/ui" && method === "POST") {
      const raw = req.postDataJSON() as Record<string, unknown> | null;
      const items = Array.isArray(raw?.events)
        ? (raw.events as Array<Record<string, unknown>>)
        : raw !== null
          ? [raw]
          : [];
      for (const item of items) {
        flightSeq += 1;
        flightEntries.push({
          seq: flightSeq,
          ts: new Date().toISOString(),
          source: "frontend",
          category: typeof item.category === "string" ? item.category : "ui.event",
          level:
            item.level === "DEBUG" ||
            item.level === "INFO" ||
            item.level === "WARN" ||
            item.level === "ERROR"
              ? item.level
              : "INFO",
          component: typeof item.component === "string" ? item.component : "UI",
          message: typeof item.message === "string" ? item.message : "",
          detail:
            typeof item.detail === "object" && item.detail !== null
              ? (item.detail as Record<string, unknown>)
              : {},
          duration_ms: typeof item.duration_ms === "number" ? item.duration_ms : null,
        });
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ recorded: items.length, seq: flightSeq }),
      });
      return;
    }

    if (pathname === "/api/logs/flight" && method === "GET") {
      const levelParam = url.searchParams.get("level");
      const sourceParam = url.searchParams.get("source");
      const categoryParam = url.searchParams.get("category");
      const limitParam = Number.parseInt(url.searchParams.get("limit") ?? "200", 10);
      const limit = Number.isFinite(limitParam) && limitParam >= 0 ? limitParam : 200;

      const filtered = flightEntries.filter((entry) => {
        if (levelParam && entry.level !== levelParam) return false;
        if (sourceParam && entry.source !== sourceParam) return false;
        if (categoryParam && entry.category !== categoryParam) return false;
        return true;
      });
      const counts: Record<string, number> = { DEBUG: 0, INFO: 0, WARN: 0, ERROR: 0 };
      for (const entry of flightEntries) {
        counts[entry.level] = (counts[entry.level] ?? 0) + 1;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          session_id: "mock-session-001",
          entries: limit === 0 ? [] : filtered.slice(-limit),
          counts_by_level: counts,
        }),
      });
      return;
    }

    if (pathname === "/api/logs/flight" && method === "DELETE") {
      const cleared = flightEntries.length;
      flightEntries.length = 0;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ cleared }),
      });
      return;
    }

    if (pathname === "/api/logs/flight/report" && method === "POST") {
      const countsByLevel: Record<string, number> = { DEBUG: 0, INFO: 0, WARN: 0, ERROR: 0 };
      const countsByCategory: Record<string, number> = {};
      let uiClicks = 0;
      for (const entry of flightEntries) {
        countsByLevel[entry.level] = (countsByLevel[entry.level] ?? 0) + 1;
        countsByCategory[entry.category] = (countsByCategory[entry.category] ?? 0) + 1;
        if (entry.category === "button.click") {
          uiClicks += 1;
        }
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          session_id: "mock-session-001",
          started_at: "2026-11-14T18:00:00Z",
          ended_at: new Date().toISOString(),
          uptime_s: 12.5,
          total_events: flightEntries.length,
          counts_by_level: countsByLevel,
          counts_by_category: countsByCategory,
          ui_clicks: uiClicks,
          http_requests: 1,
          http_errors: 0,
          unhandled_errors: [],
          report_json_path: "logs/last-session-report.json",
          report_md_path: "logs/last-session-report.md",
        }),
      });
      return;
    }

    // 17. LLM Models
    if (pathname === "/api/llm/models") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(["claude-3-5-sonnet", "gpt-4o"]),
      });
      return;
    }

    // 18. Vault (keys)
    if (
      (pathname === "/api/vault" || pathname === "/api/settings/keys") &&
      method === "GET"
    ) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(state.vaultKeys.map((k) => k.name)),
      });
      return;
    }

    if (
      (pathname.startsWith("/api/vault/") ||
        pathname.startsWith("/api/settings/keys/")) &&
      method === "PUT"
    ) {
      const parts = pathname.split("/");
      const keyName = parts[parts.length - 1];
      if (keyName) {
        state.vaultKeys.push({ name: keyName, hasValue: true });
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ok: true }),
      });
      return;
    }

    // 19. Triage Halt Report
    if (pathname === `/api/projects/${state.projectId}/triage/halt-report`) {
      await route.fulfill({
        status: 200,
        contentType: "text/markdown",
        body: "# Halt Report: Module mod-1\n- **Reason**: max_attempts\n\n## Loop Analysis\nModel repeated syntax error.\n\n## Inspect Commands\n`git status`\n",
      });
      return;
    }

    // 20. Telemetry tail
    if (pathname === `/api/projects/${state.projectId}/telemetry/tail`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([]),
      });
      return;
    }

    // 21. Project run state (canonical /state endpoint used by the UI)
    if (pathname === `/api/projects/${state.projectId}/state` && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          run_state: state.runState,
          run_version: state.runVersion,
          current_module_id: state.currentModuleId,
          auto_pilot: state.autoPilot,
          pause: null,
          last_event_seq: 0,
          modules: state.modules.map((mod) => ({
            id: mod.id,
            order_index: mod.order_index,
            title: mod.title,
            status: mod.status,
            code_attempts: mod.code_attempts ?? 0,
            kind: "CODE",
          })),
        }),
      });
      return;
    }

    // 22. Brownfield analysis state
    if (pathname === `/api/projects/${state.projectId}/analysis` && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "ready",
          inspection: {
            exists: true,
            is_empty: false,
            file_count: 0,
            truncated: false,
            has_git: true,
            languages: {},
            manifests: [],
            size_bytes: 0,
            requires_approval: false,
          },
          summary_markdown: null,
          error_code: null,
        }),
      });
      return;
    }

    // 23. Project chats
    if (pathname === `/api/projects/${state.projectId}/chats` && method === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([]),
      });
      return;
    }

    if (
      pathname.match(new RegExp(`^/api/projects/${state.projectId}/chats/[^/]+/messages$`)) &&
      method === "GET"
    ) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([]),
      });
      return;
    }

    // 24. Per-project model routes and usage
    if (pathname === `/api/projects/${state.projectId}/llm/routes`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({}),
      });
      return;
    }

    if (pathname === `/api/projects/${state.projectId}/llm/usage`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          by_model: [],
          items: [],
          totals: { tokens_in: 0, tokens_out: 0, calls: 0, cost_usd: 0 },
          spent_today_usd: 0,
          daily_budget_usd: null,
        }),
      });
      return;
    }

    if (pathname === `/api/projects/${state.projectId}/economics/summary`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          project_id: state.projectId,
          total_tasks: 5,
          verified_green_tasks: 4,
          green_rate: 0.8,
          avg_tokens_per_green_task: 2800,
          avg_cost_per_green_task_usd: 0.01,
          overall_cache_hit_ratio: 0.84,
          log_compression_pct: 93,
          tier0_zero_token_saves: 4,
          gear1_share: 0.6,
          gear2_share: 0.4,
        }),
      });
      return;
    }

    if (pathname === `/api/projects/${state.projectId}/llm/privacy`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ local_only: false, acknowledged_providers: [] }),
      });
      return;
    }

    if (pathname === "/api/llm/catalog") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ brands: [], models: customModels }),
      });
      return;
    }

    // 25. Workspace onboarding helpers
    if (pathname === "/api/workspace/inspect") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          exists: true,
          is_empty: true,
          file_count: 0,
          truncated: false,
          has_git: false,
          languages: {},
          manifests: [],
          size_bytes: 0,
          requires_approval: false,
        }),
      });
      return;
    }

    if (pathname === "/api/workspace/pick-folder") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ cancelled: true, path: null }),
      });
      return;
    }

    // Default 200 for other /api/* calls
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ ok: true }),
    });
  });

  return {
    state,
    sendStreamEvent,
    sendRunStateChange,
    sendModuleStatusChange,
    waitForWs,
    errors,
  };
}
