/**
 * Mock backend harness for Playwright end-to-end tests.
 * Uses Playwright's page.route for /api/** and page.routeWebSocket for /ws/stream.
 * Enforces zero-external-network invariants and tracks page/console errors.
 */

import type { Page, WebSocketRoute } from "@playwright/test";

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

    // 16. LLM Budget
    if (pathname === `/api/projects/${state.projectId}/llm/budget`) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          spent_today: 1.25,
          budget: 10.0,
          remaining: 8.75,
          share_used: 0.125,
          warn: false,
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
        body: JSON.stringify({ brands: [], models: [] }),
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
