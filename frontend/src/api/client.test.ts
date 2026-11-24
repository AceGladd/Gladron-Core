import * as fs from "node:fs";
import * as path from "node:path";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  ApiError,
  hasToken,
  request,
  setToken,
  setUnauthorizedHandler,
} from "./client";
import * as endpoints from "./endpoints";
import {
  asNumber,
  asString,
  isBudgetStatus,
  isCommandResult,
  isModuleRow,
  isPlanResponse,
  isProbeResult,
  isProposalView,
  isRecord,
  isRunStateResponse,
  parse,
} from "./types";

describe("API Client & Types", () => {
  beforeEach(() => {
    setToken(null);
    setUnauthorizedHandler(null);
    vi.restoreAllMocks();
  });

  describe("Token and Headers", () => {
    it("handles token lifecycle and applies Authorization header", async () => {
      expect(hasToken()).toBe(false);

      const secretToken = "super-secret-token-xyz-987";
      setToken(secretToken);
      expect(hasToken()).toBe(true);

      let capturedUrl = "";
      let capturedHeaders: Record<string, string> = {};

      vi.stubGlobal(
        "fetch",
        vi.fn((url: string | URL | Request, init?: RequestInit) => {
          capturedUrl =
            typeof url === "string"
              ? url
              : url instanceof URL
                ? url.toString()
                : url.url;
          capturedHeaders = (init?.headers as Record<string, string>) ?? {};
          return Promise.resolve(
            new Response(JSON.stringify({ ok: true }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }),
      );

      const res = await request<{ ok: boolean }>("GET", "/api/health");
      expect(res).toEqual({ ok: true });
      expect(capturedHeaders["Authorization"]).toBe(`Bearer ${secretToken}`);
      expect(capturedHeaders["Accept"]).toBe("application/json");

      // Verify token never appears in URL
      expect(capturedUrl).not.toContain(secretToken);
    });

    it("ensures secret token never appears in thrown error messages", async () => {
      const sensitiveToken = "secret_agent_token_value_abc_123";
      setToken(sensitiveToken);

      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response(
              JSON.stringify({
                error: { code: "UNAUTHORIZED", message: "Access denied" },
              }),
              {
                status: 401,
                headers: { "Content-Type": "application/json" },
              },
            ),
          ),
        ),
      );

      try {
        await request("GET", "/api/projects");
        expect.unreachable("should have thrown");
      } catch (err: unknown) {
        expect(err).toBeInstanceOf(ApiError);
        const apiErr = err as ApiError;
        expect(apiErr.message).not.toContain(sensitiveToken);
        expect(apiErr.code).not.toContain(sensitiveToken);
        expect(String(apiErr)).not.toContain(sensitiveToken);
      }
    });

    it("sets Content-Type to application/json when body is provided", async () => {
      let capturedHeaders: Record<string, string> = {};
      let capturedBody: unknown = null;

      vi.stubGlobal(
        "fetch",
        vi.fn((_url: string | URL | Request, init?: RequestInit) => {
          capturedHeaders = (init?.headers as Record<string, string>) ?? {};
          capturedBody = init?.body;
          return Promise.resolve(
            new Response(JSON.stringify({ id: "p1" }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }),
      );

      await request("POST", "/api/projects", { body: { name: "test-proj" } });
      expect(capturedHeaders["Content-Type"]).toBe("application/json");
      expect(capturedBody).toBe(JSON.stringify({ name: "test-proj" }));
    });
  });

  describe("Validation & Query Params", () => {
    it("throws ApiError if path does not start with /api/", async () => {
      await expect(request("GET", "/v1/projects")).rejects.toThrow(ApiError);
      await expect(request("GET", "api/projects")).rejects.toThrow(
        "Path must start with /api/",
      );
    });

    it("skips undefined query parameters safely", async () => {
      let capturedUrl = "";

      vi.stubGlobal(
        "fetch",
        vi.fn((url: string | URL | Request) => {
          capturedUrl =
            typeof url === "string"
              ? url
              : url instanceof URL
                ? url.toString()
                : url.url;
          return Promise.resolve(
            new Response(JSON.stringify([]), { status: 200 }),
          );
        }),
      );

      await request("GET", "/api/projects", {
        query: {
          str: "active",
          num: 42,
          bool: true,
          omitted: undefined,
        },
      });

      expect(capturedUrl).toContain("str=active");
      expect(capturedUrl).toContain("num=42");
      expect(capturedUrl).toContain("bool=true");
      expect(capturedUrl).not.toContain("omitted");
    });
  });

  describe("Error Handling", () => {
    it("triggers onUnauthorized handler on 401 response", async () => {
      const unauthorizedMock = vi.fn();
      setUnauthorizedHandler(unauthorizedMock);

      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response(
              JSON.stringify({
                error: { code: "UNAUTHORIZED", message: "Token expired" },
              }),
              { status: 401 },
            ),
          ),
        ),
      );

      await expect(request("GET", "/api/projects")).rejects.toThrow(ApiError);
      expect(unauthorizedMock).toHaveBeenCalledTimes(1);
    });

    it("parses structured error envelope { error: { code, message } }", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response(
              JSON.stringify({
                error: {
                  code: "VALIDATION_FAILED",
                  message: "Field 'name' is required",
                },
              }),
              { status: 422 },
            ),
          ),
        ),
      );

      try {
        await request("POST", "/api/projects", { body: {} });
        expect.unreachable("should have thrown");
      } catch (err: unknown) {
        expect(err).toBeInstanceOf(ApiError);
        const apiErr = err as ApiError;
        expect(apiErr.status).toBe(422);
        expect(apiErr.code).toBe("VALIDATION_FAILED");
        expect(apiErr.message).toBe("Field 'name' is required");
      }
    });

    it("falls back to HTTP <status> when error envelope is missing", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response("Internal Server Crash", {
              status: 500,
              headers: { "Content-Type": "text/plain" },
            }),
          ),
        ),
      );

      try {
        await request("GET", "/api/health");
        expect.unreachable("should have thrown");
      } catch (err: unknown) {
        expect(err).toBeInstanceOf(ApiError);
        const apiErr = err as ApiError;
        expect(apiErr.status).toBe(500);
        expect(apiErr.message).toBe("HTTP 500");
      }
    });
  });

  describe("Response parsing, 204, and AbortSignal", () => {
    it("returns undefined on 204 No Content response", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(() => Promise.resolve(new Response(null, { status: 204 }))),
      );

      const res = await request<void>("DELETE", "/api/vault/my-secret");
      expect(res).toBeUndefined();
    });

    it("respects caller AbortSignal", async () => {
      const controller = new AbortController();
      controller.abort();

      vi.stubGlobal(
        "fetch",
        vi.fn((_url: string | URL | Request, init?: RequestInit) => {
          if (init?.signal?.aborted) {
            return Promise.reject(new Error("aborted"));
          }
          return Promise.resolve(new Response(JSON.stringify({ ok: true })));
        }),
      );

      await expect(
        request("GET", "/api/health", { signal: controller.signal }),
      ).rejects.toThrow("aborted");
    });

    it("classifies TimeoutError as TIMEOUT instead of NETWORK_ERROR", async () => {
      const { clearRecentApiTraffic, getRecentApiTraffic } = await import("./client");
      clearRecentApiTraffic();
      const fetchCalls: string[] = [];

      vi.stubGlobal(
        "fetch",
        vi.fn((input: string | URL | Request) => {
          const url =
            typeof input === "string"
              ? input
              : input instanceof URL
                ? input.toString()
                : input.url;
          fetchCalls.push(url);
          return Promise.reject(new DOMException("signal timed out", "TimeoutError"));
        }),
      );

      await expect(request("GET", "/api/workers/catalog")).rejects.toThrow(
        "signal timed out",
      );
      const traffic = getRecentApiTraffic();
      const entry = traffic.find((item) => item.path === "/api/workers/catalog");
      expect(entry).toBeDefined();
      expect(entry?.errorCode).toBe("TIMEOUT");
      expect(fetchCalls.some((u) => u.includes("/api/logs/error-event"))).toBe(false);
    });

    it("throws ApiError when response does not satisfy provided guard", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response(
              JSON.stringify({ ok: "not-a-boolean", state: 123 }),
              { status: 200 },
            ),
          ),
        ),
      );

      await expect(
        request("POST", "/api/projects/p1/control/cmd", {
          guard: isCommandResult,
        }),
      ).rejects.toThrow(ApiError);
    });
  });

  describe("Narrowing Helpers & parse()", () => {
    it("validates narrowing helpers isRecord, asString, asNumber", () => {
      expect(isRecord({})).toBe(true);
      expect(isRecord({ a: 1 })).toBe(true);
      expect(isRecord([])).toBe(false);
      expect(isRecord(null)).toBe(false);
      expect(isRecord("str")).toBe(false);

      expect(asString("hello")).toBe("hello");
      expect(asString(null, "fallback")).toBe("fallback");

      expect(asNumber(42)).toBe(42);
      expect(asNumber("42", 0)).toBe(0);
      expect(asNumber(NaN, 5)).toBe(5);
    });

    it("parse() returns typed object on valid input and throws ApiError on invalid input", () => {
      const valid = { ok: true, state: "IDLE", message: "ready" };
      const parsed = parse(valid, isCommandResult, "CommandResult");
      expect(parsed).toEqual(valid);

      expect(() =>
        parse({ invalid: true }, isCommandResult, "CommandResult"),
      ).toThrow(ApiError);
      expect(() =>
        parse({ invalid: true }, isCommandResult, "CommandResult"),
      ).toThrow("unexpected response shape: CommandResult");
    });

    it("validates type guards for core control-flow responses", () => {
      expect(
        isRunStateResponse({
          run_state: "IDLE",
          run_version: 1,
          current_module_id: null,
          auto_pilot: false,
          pause: null,
          last_event_seq: 10,
          modules: [],
        }),
      ).toBe(true);
      expect(isRunStateResponse({ run_state: 123 })).toBe(false);

      expect(
        isCommandResult({
          ok: true,
          state: "RUNNING",
          message: "started",
        }),
      ).toBe(true);

      expect(
        isPlanResponse({
          modules: [],
          dependencies: [],
          problems: [],
        }),
      ).toBe(true);

      expect(
        isProposalView({
          id: "prop1",
          project_id: "p1",
          kind: "RULE",
          text: "do not delete",
          reason: "security",
          scope: "all",
          source_event: "ev1",
          status: "PENDING",
          payload: {},
          created_at: "2026-11-08T00:00:00Z",
        }),
      ).toBe(true);

      expect(
        isModuleRow({
          id: "m1",
          order_index: 1,
          title: "Scaffold",
          status: "PASSED",
          code_attempts: 1,
          kind: "CODE",
        }),
      ).toBe(true);

      expect(
        isProbeResult({
          name: "dummy-adapter",
          ok: true,
          detail: "online",
        }),
      ).toBe(true);

      expect(
        isBudgetStatus({
          spent_today: 1.25,
          budget: 10.0,
          remaining: 8.75,
          share_used: 0.125,
          warn: false,
        }),
      ).toBe(true);
    });
  });

  describe("OpenAPI Contract Verification", () => {
    it("asserts that EVERY path template in endpoints.ts matches openapi.json with matching HTTP method", async () => {
      // 1. Read docs/openapi.json
      const openapiPath = path.resolve(
        __dirname,
        "../../../docs/openapi.json",
      );
      expect(fs.existsSync(openapiPath)).toBe(true);
      const openapiRaw = fs.readFileSync(openapiPath, "utf-8");
      const openapi = JSON.parse(openapiRaw) as {
        paths: Record<string, Record<string, unknown>>;
      };

      // 2. Set up recording fetch mock
      const recordedCalls: { method: string; path: string }[] = [];
      vi.stubGlobal(
        "fetch",
        vi.fn((url: string | URL | Request, init?: RequestInit) => {
          const rawUrl =
            typeof url === "string"
              ? url
              : url instanceof URL
                ? url.toString()
                : url.url;
          const cleanPath = (rawUrl.split("?")[0] ?? rawUrl).trim();
          const method = (init?.method ?? "GET").toUpperCase();
          recordedCalls.push({ method, path: cleanPath });
          return Promise.resolve(
            new Response(
              JSON.stringify({
                ok: true,
                status: "OK",
                state: "IDLE",
                run_state: "IDLE",
                run_version: 1,
                current_module_id: null,
                auto_pilot: false,
                pause: null,
                last_event_seq: 0,
                modules: [],
                dependencies: [],
                problems: [],
                message: "OK",
                spent_today: 0,
                budget: null,
                remaining: null,
                share_used: 0,
                warn: false,
              }),
              {
                status: 200,
                headers: { "Content-Type": "application/json" },
              },
            ),
          );
        }),
      );

      // 3. Invoke each endpoint function across all exported objects with dummy arguments
      await endpoints.health.check();
      await endpoints.wsTicket.create();
      await endpoints.wsTicket();

      // Projects
      await endpoints.projects.list();
      await endpoints.projects.create({ name: "p1", repo_path: "repo" });
      await endpoints.projects.state("p1");
      await endpoints.projects.events("p1", 0, 10);
      await endpoints.projects.diff("p1", "m1");
      await endpoints.projects.haltReport("p1");

      // Control
      await endpoints.control.send("p1", "skip_module", { reason: "test" });

      // Planning
      await endpoints.planning.startInception("p1", { spec: "test spec" });
      await endpoints.planning.inceptionStatus("p1");
      await endpoints.planning.answerInception("p1", {
        fork_id: "f1",
        option_id: "o1",
      });
      await endpoints.planning.decompose("p1");
      await endpoints.planning.getPlan("p1");
      await endpoints.planning.putModule("p1", "m1", { title: "updated" });
      await endpoints.planning.approvePlan("p1");
      await endpoints.planning.listArrs("p1", "OPEN");
      await endpoints.planning.createArr("p1", {
        title: "arr1",
        kind: "adr",
        target: "docs",
        justification: "test",
        proposed_diff: "diff",
      });
      await endpoints.planning.approveArr("p1", "a1", { note: "ok" });
      await endpoints.planning.rejectArr("p1", "a1", { note: "no" });
      await endpoints.planning.proposeSlice("p1", "m1", { reason: "slice" });
      await endpoints.planning.applySlice("p1", "m1", {
        children: [],
        reasons: [],
      });
      await endpoints.planning.previewPrompt("p1", "m1", 1, 1);
      await endpoints.planning.contractTests("p1", "m1");
      await endpoints.planning.generateContractTests("p1", "m1", {
        stack: "python-pytest",
      });

      // Memory
      await endpoints.memory.brainTree("p1");
      await endpoints.memory.brainFile("p1", "README.md");
      await endpoints.memory.listProposals("p1", "PENDING", "RULE");
      await endpoints.memory.approveProposal("p1", "prop1", {});
      await endpoints.memory.rejectProposal("p1", "prop1", {});
      await endpoints.memory.rules("p1");
      await endpoints.memory.createRule("p1", { text: "rule text" });
      await endpoints.memory.corrections("p1", { count: 1 });
      await endpoints.memory.adrs("p1", "ACCEPTED");
      await endpoints.memory.adr("p1", "ADR-001");
      await endpoints.memory.acceptAdr("p1", "ADR-001");
      await endpoints.memory.rejectAdr("p1", "ADR-001");
      await endpoints.memory.context("p1", "m1", "exec", 1000);

      // Codemap
      await endpoints.codemap.status("p1");
      await endpoints.codemap.query("p1", { question: "how to run?" });
      await endpoints.codemap.path("p1", { source: "A", target: "B" });
      await endpoints.codemap.explain("p1", { symbol: "MyClass" });
      await endpoints.codemap.report("p1");
      await endpoints.codemap.refresh("p1");

      // Techintel
      await endpoints.techintel.lock("p1");
      await endpoints.techintel.components("p1");
      await endpoints.techintel.refresh({ force: true });
      await endpoints.techintel.profiles("p1");
      await endpoints.techintel.propose({
        ecosystem: "npm",
        name: "foo",
        purpose: "bar",
      });
      await endpoints.techintel.maint({
        project_id: "p1",
        update_proposal_id: "up1",
      });
      await endpoints.techintel.updates("p1", "PENDING");

      // LLM
      await endpoints.llm.models("openai", "prod");
      await endpoints.llm.refresh({ force: true });
      await endpoints.llm.routes("p1");
      await endpoints.llm.putRoutes("p1", { routes: {} });
      await endpoints.llm.getPrivacy("p1");
      await endpoints.llm.putPrivacy("p1", { local_only: true });
      await endpoints.llm.test({ provider: "openai", model: "gpt-4" });
      await endpoints.llm.budget("p1");

      // Vault
      await endpoints.vault.list();
      await endpoints.vault.put("SECRET_KEY", { value: "val" });
      await endpoints.vault.delete("SECRET_KEY");

      // Workers
      await endpoints.workers.probe();
      await endpoints.workers.priority();
      await endpoints.workers.putPriority({ priority: ["p1"] });
      await endpoints.workers.catalog();
      await endpoints.workers.verifyTool("antigravity");
      await endpoints.workers.syncModels("antigravity");
      await endpoints.workers.getProjectConfig("p1");
      await endpoints.workers.updateProjectConfig("p1", {
        active_tool_id: "antigravity",
        active_model_id: "gemini-3.8-flash-high",
        auto_sync_models: true,
        reviewer_tool_id: "antigravity",
        reviewer_model_id: "claude-sonnet-5-5-high",
      });
      await endpoints.workers.hooksStatus("p1");
      await endpoints.workers.installHooks("p1");
      await endpoints.workers.uninstallHooks("p1");

      // Verification
      await endpoints.verification.attempts("p1", "m1");
      await endpoints.verification.gates("att1");
      await endpoints.verification.report("att1");

      // Doctor (guarded if not present)
      await endpoints.doctor.diagnose();

      expect(recordedCalls.length).toBeGreaterThan(50);

      // 4. Helper to match an actual path to an openapi path template
      function findMatchingTemplate(actualPath: string): string | null {
        for (const template of Object.keys(openapi.paths)) {
          const pattern = "^" + template.replace(/\{[^}]+\}/g, "[^/]+") + "$";
          if (new RegExp(pattern).test(actualPath)) {
            return template;
          }
        }
        return null;
      }

      // 5. Assert every recorded call matches a path template and method in openapi.json
      for (const call of recordedCalls) {
        if (call.path === "/api/doctor" && !openapi.paths["/api/doctor"]) {
          // As stated in prompt: (for /api/doctor, guard call if not yet present in docs/openapi.json before M12.4)
          continue;
        }

        const template = findMatchingTemplate(call.path);
        expect(
          template,
          `Path '${call.path}' (${call.method}) did not match any OpenAPI path template`,
        ).not.toBeNull();

        const pathItem = openapi.paths[template!];
        expect(
          pathItem,
          `OpenAPI definition missing for path template '${template}'`,
        ).toBeDefined();
        if (!pathItem) {
          continue;
        }

        const methodKey = call.method.toLowerCase();
        expect(
          pathItem[methodKey],
          `HTTP method '${call.method}' not allowed on OpenAPI path template '${template}'`,
        ).toBeDefined();
      }
    });
  });

  describe("M14 Endpoint Bindings", () => {
    interface RecordedCall {
      method: string;
      path: string;
      body: unknown;
    }

    function stubRecordingFetch(
      responseBody: unknown = {},
      status = 200,
    ): RecordedCall[] {
      const calls: RecordedCall[] = [];
      vi.stubGlobal(
        "fetch",
        vi.fn((url: string | URL | Request, init?: RequestInit) => {
          const rawUrl =
            typeof url === "string"
              ? url
              : url instanceof URL
                ? url.toString()
                : url.url;
          const rawBody = init?.body;
          calls.push({
            method: (init?.method ?? "GET").toUpperCase(),
            path: rawUrl,
            body:
              typeof rawBody === "string"
                ? (JSON.parse(rawBody) as unknown)
                : (rawBody ?? null),
          });
          return Promise.resolve(
            new Response(JSON.stringify(responseBody), {
              status,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }),
      );
      return calls;
    }

    it("hits exact methods and paths for brands, catalog, and usage", async () => {
      const calls = stubRecordingFetch([]);

      await endpoints.llm.brands();
      await endpoints.llm.catalog();
      await endpoints.llm.usage("p 1");

      expect(calls).toEqual([
        { method: "GET", path: "/api/llm/brands", body: null },
        { method: "GET", path: "/api/llm/catalog", body: null },
        { method: "GET", path: "/api/projects/p%201/llm/usage", body: null },
      ]);
    });

    it("hits exact methods, paths, and bodies for workspace calls", async () => {
      const calls = stubRecordingFetch({});

      await endpoints.workspace.pickFolder();
      await endpoints.workspace.inspect("C:\\work\\repo");
      await endpoints.workspace.addRoot("C:\\work\\repo");

      expect(calls).toEqual([
        { method: "POST", path: "/api/workspace/pick-folder", body: null },
        {
          method: "POST",
          path: "/api/workspace/inspect",
          body: { path: "C:\\work\\repo" },
        },
        {
          method: "POST",
          path: "/api/workspace/roots",
          body: { path: "C:\\work\\repo" },
        },
      ]);
    });

    it("hits exact methods, paths, and bodies for analysis calls", async () => {
      const calls = stubRecordingFetch({});

      await endpoints.analysis.get("p1");
      await endpoints.analysis.approve("p1", {
        init_git: true,
        initial_commit: false,
      });

      expect(calls).toEqual([
        { method: "GET", path: "/api/projects/p1/analysis", body: null },
        {
          method: "POST",
          path: "/api/projects/p1/analysis/approve",
          body: { init_git: true, initial_commit: false },
        },
      ]);
    });

    it("hits exact methods, paths, query strings, and bodies for chat calls", async () => {
      const calls = stubRecordingFetch([]);

      await endpoints.chats.list("p1");
      await endpoints.chats.create("p1", { title: "Planning" });
      await endpoints.chats.create("p1");
      await endpoints.chats.rename("p1", "c1", "Renamed");
      await endpoints.chats.remove("p1", "c1");
      await endpoints.chats.messages("p1", "c1", { before: "m9", limit: 25 });
      await endpoints.chats.messages("p1", "c1");
      await endpoints.chats.send("p1", "c1", "hello");

      expect(calls).toEqual([
        { method: "GET", path: "/api/projects/p1/chats", body: null },
        {
          method: "POST",
          path: "/api/projects/p1/chats",
          body: { title: "Planning" },
        },
        { method: "POST", path: "/api/projects/p1/chats", body: null },
        {
          method: "PATCH",
          path: "/api/projects/p1/chats/c1",
          body: { title: "Renamed" },
        },
        { method: "DELETE", path: "/api/projects/p1/chats/c1", body: null },
        {
          method: "GET",
          path: "/api/projects/p1/chats/c1/messages?before=m9&limit=25",
          body: null,
        },
        {
          method: "GET",
          path: "/api/projects/p1/chats/c1/messages",
          body: null,
        },
        {
          method: "POST",
          path: "/api/projects/p1/chats/c1/messages",
          body: { content: "hello", mode: "agent" },
        },
      ]);
    });

    it("always derives llm.<provider> vault keys for provider secrets", async () => {
      const calls = stubRecordingFetch({});

      for (const provider of ["anthropic", "openai", "deepseek", "ollama"]) {
        expect(endpoints.vaultKeyFor(provider)).toBe(`llm.${provider}`);
      }

      await endpoints.vault.put(endpoints.vaultKeyFor("deepseek"), {
        value: "sk-test-value",
      });

      expect(calls).toEqual([
        {
          method: "PUT",
          path: "/api/vault/llm.deepseek",
          body: { value: "sk-test-value" },
        },
      ]);
    });

    it("maps new endpoint errors to the typed ApiError", async () => {
      stubRecordingFetch(
        { error: { code: "VALIDATION_FAILURE", message: "folder path is empty" } },
        400,
      );

      try {
        await endpoints.workspace.inspect("");
        expect.unreachable("should have thrown");
      } catch (err: unknown) {
        expect(err).toBeInstanceOf(ApiError);
        const apiErr = err as ApiError;
        expect(apiErr.status).toBe(400);
        expect(apiErr.code).toBe("VALIDATION_FAILURE");
        expect(apiErr.message).toBe("folder path is empty");
      }
    });

    describe("Backend Response Shape Contracts", () => {
    it("unwraps GET /api/workers/priority object shape and handles malformed responses", async () => {
      stubRecordingFetch({ priority: ["claude_code", "codex", "opencode"] });
      expect(await endpoints.workers.priority()).toEqual([
        "claude_code",
        "codex",
        "opencode",
      ]);

      stubRecordingFetch({ unexpected: true });
      expect(await endpoints.workers.priority()).toEqual([]);

      stubRecordingFetch(["aider", "codex"]);
      expect(await endpoints.workers.priority()).toEqual(["aider", "codex"]);
    });

    it("reads GET /api/projects/{id}/codemap/report as text/plain without JSON parse errors", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response("# Graph Report\nAll clear", {
              status: 200,
              headers: { "Content-Type": "text/plain; charset=utf-8" },
            }),
          ),
        ),
      );

      const res = await endpoints.codemap.report("proj-1");
      expect(res).toEqual({ report: "# Graph Report\nAll clear" });

      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response(JSON.stringify({ report: "JSON fallback report" }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          ),
        ),
      );
      const jsonRes = await endpoints.codemap.report("proj-1");
      expect(jsonRes).toEqual({ report: "JSON fallback report" });
    });

    it("preserves exact hooks array and git_initialized fields from GET hooks/status", async () => {
      stubRecordingFetch({
        hooks: [
          { name: "pre-commit", installed: true, managed: true, has_backup: false },
          { name: "post-checkout", installed: false, managed: false, has_backup: false },
        ],
        git_initialized: true,
      });

      const status = await endpoints.workers.hooksStatus("proj-1");
      expect(status).toEqual({
        hooks: [
          { name: "pre-commit", installed: true, managed: true, has_backup: false },
          { name: "post-checkout", installed: false, managed: false, has_backup: false },
        ],
        git_initialized: true,
      });
    });

    it("unwraps GET /api/projects/{id}/llm/routes envelope and effective_routes fallback", async () => {
      const effective = {
        plan: { provider: "antigravity_cli", model: "gemini-3.8-flash-high" },
        red_team: { provider: "antigravity_cli", model: "claude-sonnet-5-5-high" },
      };
      stubRecordingFetch({
        routes: {},
        effective_routes: effective,
        default_source: "antigravity_cli",
      });
      expect(await endpoints.llm.routes("proj-1")).toEqual(effective);

      const explicit = {
        plan: { provider: "openai", model: "gpt-4o" },
      };
      stubRecordingFetch({ routes: explicit, effective_routes: explicit });
      expect(await endpoints.llm.routes("proj-1")).toEqual(explicit);

      stubRecordingFetch(explicit);
      expect(await endpoints.llm.routes("proj-1")).toEqual(explicit);
    });

    it("posts POST /api/workers/{tool_id}/sync-models and returns typed response", async () => {
      const payload = {
        tool_id: "antigravity",
        sync_source: "live_cli",
        models: [
          {
            id: "gemini-3.8-flash-high",
            display_name: "Gemini 3.8 Flash (High)",
            provider: "antigravity_cli",
            brand: "antigravity_cli",
            context_window: 1000000,
            input_price_per_mtok: 0,
            output_price_per_mtok: 0,
            recommended: true,
          },
        ],
        synced_at: "2026-11-15T00:00:00Z",
      };
      stubRecordingFetch(payload);
      expect(await endpoints.workers.syncModels("antigravity")).toEqual(payload);
    });

    it("supports execution-mode global/project/preflight and custom-cli endpoints", async () => {
      const globalModePayload = {
        mode: "cli" as const,
        available_modes: ["cli", "direct_api", "hybrid"] as const,
        configured_api_providers: [],
        available_cli_providers: ["antigravity_cli"],
      };
      const calls1 = stubRecordingFetch(globalModePayload);
      expect(await endpoints.llm.globalExecutionMode()).toEqual(globalModePayload);
      expect(await endpoints.llm.setGlobalExecutionMode("cli")).toEqual(globalModePayload);
      expect(calls1.map((c) => `${c.method} ${c.path}`)).toEqual([
        "GET /api/llm/execution-mode",
        "PUT /api/llm/execution-mode",
      ]);

      const preflight = {
        mode: "cli" as const,
        global_mode: "hybrid" as const,
        source: "project" as const,
        ready: true,
        status: "ready" as const,
        summary: "CLI mode ready via antigravity_cli (zero paid API keys required).",
        missing_requirements: [],
        configured_api_providers: [],
        available_cli_providers: ["antigravity_cli"],
        available_worker_adapters: ["agy_headless"],
        active_cli_provider: "antigravity_cli",
        active_coder_tool: "antigravity",
        active_reviewer_tool: "antigravity",
      };
      const projectModePayload = {
        project_id: "proj-1",
        mode: "cli" as const,
        global_mode: "hybrid" as const,
        source: "project" as const,
        cli_provider: "antigravity_cli",
        preflight,
      };
      const calls2 = stubRecordingFetch(projectModePayload);
      expect(await endpoints.llm.projectExecutionMode("proj-1")).toEqual(projectModePayload);
      expect(
        await endpoints.llm.setProjectExecutionMode("proj-1", { use_global: true }),
      ).toEqual(projectModePayload);
      expect(calls2.map((c) => `${c.method} ${c.path}`)).toEqual([
        "GET /api/projects/proj-1/execution-mode",
        "PUT /api/projects/proj-1/execution-mode",
      ]);

      stubRecordingFetch(preflight);
      expect(await endpoints.llm.executionModePreflight("proj-1")).toEqual(preflight);

      const customList = { items: [], errors: [] };
      const calls3 = stubRecordingFetch(customList);
      expect(await endpoints.workers.customClis.list()).toEqual(customList);
      await endpoints.workers.customClis.create({
        name: "my_cli",
        command: ["my-cli", "--prompt", "{prompt_file}"],
      });
      await endpoints.workers.customClis.test("my_cli");
      await endpoints.workers.customClis.remove("my_cli");
      expect(calls3.map((c) => `${c.method} ${c.path}`)).toEqual([
        "GET /api/workers/custom-clis",
        "POST /api/workers/custom-clis",
        "POST /api/workers/custom-clis/my_cli/test",
        "DELETE /api/workers/custom-clis/my_cli",
      ]);
    });

    it("uses 30s default timeout, uncapped timeout on agent chat sends, and 300s long timeout on ask/analysis/planning/workers", async () => {
      const timeoutSpy = vi.spyOn(AbortSignal, "timeout");
      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response(JSON.stringify({ ok: true }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          ),
        ),
      );

      await request("GET", "/api/health");
      expect(timeoutSpy).toHaveBeenLastCalledWith(30_000);
      const countBeforeAgent = timeoutSpy.mock.calls.length;

      await endpoints.chats.send("p1", "c1", "hello agent", "agent");
      expect(timeoutSpy.mock.calls.length).toBe(countBeforeAgent);

      await endpoints.chats.send("p1", "c1", "hello ask", "ask");
      expect(timeoutSpy).toHaveBeenLastCalledWith(300_000);

      await endpoints.analysis.approve("p1", { init_git: false, initial_commit: false });
      expect(timeoutSpy).toHaveBeenLastCalledWith(300_000);

      await endpoints.planning.decompose("p1");
      expect(timeoutSpy).toHaveBeenLastCalledWith(300_000);

      await endpoints.workers.syncModels("antigravity");
      expect(timeoutSpy).toHaveBeenLastCalledWith(300_000);

      await endpoints.codemap.refresh("p1");
      expect(timeoutSpy).toHaveBeenLastCalledWith(300_000);
    });

    it("calls pause, emergencyStop, and chats.cancel endpoints cleanly", async () => {
      const calls: Array<{ method: string; path: string }> = [];
      vi.stubGlobal(
        "fetch",
        vi.fn((url: string | URL | Request, init?: RequestInit) => {
          const urlStr = typeof url === "string" ? url : url instanceof URL ? url.toString() : url.url;
          calls.push({ method: init?.method ?? "GET", path: urlStr });
          const payload = urlStr.endsWith("/cancel")
            ? { cancelled: 1 }
            : { ok: true, state: "IDLE", message: "Stopped" };
          return Promise.resolve(
            new Response(JSON.stringify(payload), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }),
      );

      const pauseRes = await endpoints.control.pause("p1");
      const stopRes = await endpoints.control.emergencyStop("p1");
      const cancelRes = await endpoints.chats.cancel("p1", "c1");

      expect(pauseRes.ok).toBe(true);
      expect(stopRes.ok).toBe(true);
      expect(cancelRes.cancelled).toBe(1);
      expect(calls).toEqual([
        { method: "POST", path: "/api/projects/p1/pause" },
        { method: "POST", path: "/api/projects/p1/emergency-stop" },
        { method: "POST", path: "/api/projects/p1/chats/c1/cancel" },
      ]);
    });

    it("normalizes GET /api/doctor and POST /api/doctor/fix payloads while staying compatible with legacy mocks", async () => {
      stubRecordingFetch({
        overall: "WARN",
        counts: { ok: 1, warn: 1, fail: 0 },
        results: [
          {
            id: "os.version",
            title: "Windows 11 Build",
            group: "os",
            status: "OK",
            cause: "",
            fix_command: null,
          },
          {
            id: "workspace.dirs",
            title: "Workspace Directories",
            group: "dirs",
            status: "WARN",
            cause: "Missing data folder",
            fix_command: "mkdir data",
          },
        ],
      });

      const normalized = await endpoints.doctor.diagnose();
      expect(normalized.ok).toBe(true);
      expect(normalized.overall).toBe("WARN");
      expect(normalized.checks).toEqual([
        {
          id: "os.version",
          group: "os",
          check: "Windows 11 Build",
          status: "OK",
          cause: "",
        },
        {
          id: "workspace.dirs",
          group: "dirs",
          check: "Workspace Directories",
          status: "WARN",
          cause: "Missing data folder",
          fix_command: "mkdir data",
        },
      ]);

      stubRecordingFetch({
        ok: false,
        checks: [{ check: "python_runtime", status: "FAIL", cause: "missing" }],
      });
      const legacy = await endpoints.doctor.diagnose();
      expect(legacy.ok).toBe(false);
      expect(legacy.checks).toEqual([
        { check: "python_runtime", status: "FAIL", cause: "missing" },
      ]);

      const fixCalls = stubRecordingFetch({
        overall: "OK",
        counts: { ok: 2, warn: 0, fail: 0 },
        results: [
          {
            id: "workspace.dirs",
            title: "Workspace Directories",
            group: "dirs",
            status: "OK",
            cause: "",
            fix_command: null,
          },
        ],
        outcomes: [
          { check_id: "workspace.dirs", applied: true, message: "Created directory" },
        ],
      });
      const fixed = await endpoints.doctor.fixSafe();
      expect(fixCalls.map((c) => `${c.method} ${c.path}`)).toEqual(["POST /api/doctor/fix"]);
      expect(fixed.ok).toBe(true);
      expect(fixed.outcomes).toEqual([
        { check_id: "workspace.dirs", applied: true, message: "Created directory" },
      ]);
    });

    it("sends PATCH /api/projects/{pid} with permissions and per-stage model routing", async () => {
      const patchCalls = stubRecordingFetch({
        id: "p1",
        name: "My App",
        repo_path: "C:/repo",
        base_branch: "main",
        created_at: "2026-11-15T00:00:00Z",
        auto_pilot: true,
        execution_policy: "turbo",
        stage_models: { coder: "cli:antigravity:claude-sonnet-5-5-high" },
      });
      const updated = await endpoints.projects.update("p1", {
        execution_policy: "turbo",
        auto_pilot: true,
        stage_models: { coder: "cli:antigravity:claude-sonnet-5-5-high" },
      });
      expect(updated.execution_policy).toBe("turbo");
      expect(patchCalls.map((c) => `${c.method} ${c.path}`)).toEqual(["PATCH /api/projects/p1"]);
    });

    it("records API traffic ring buffer and forwards >=500 errors to POST /api/logs/error-event without recursion", async () => {
      const {
        request,
        setToken,
        clearRecentApiTraffic,
        getRecentApiTraffic,
      } = await import("./client");
      clearRecentApiTraffic();
      setToken("tok-test");

      const recorded: Array<{ url: string; method: string }> = [];
      let failErrorEvent = false;
      vi.stubGlobal(
        "fetch",
        vi.fn((input: string | URL | Request, init?: RequestInit) => {
          const url =
            typeof input === "string"
              ? input
              : input instanceof URL
                ? input.toString()
                : input.url;
          const method = init?.method ?? "GET";
          recorded.push({ url, method });
          if (url.includes("/api/logs/error-event")) {
            if (failErrorEvent) {
              return Promise.resolve(
                new Response(JSON.stringify({ detail: "Logger down", error_code: "INTERNAL" }), {
                  status: 500,
                  headers: { "Content-Type": "application/json" },
                }),
              );
            }
            return Promise.resolve(
              new Response(JSON.stringify({ id: "e1", resolved: false }), {
                status: 200,
                headers: { "Content-Type": "application/json" },
              }),
            );
          }
          return Promise.resolve(
            new Response(
              JSON.stringify({ detail: "Boom", error_code: "INTERNAL" }),
              {
                status: 500,
                headers: { "Content-Type": "application/json" },
              },
            ),
          );
        }),
      );

      try {
        await expect(request("POST", "/api/projects/p1/prepare")).rejects.toThrow();

        await Promise.resolve();
        await Promise.resolve();
        const traffic = getRecentApiTraffic();
        expect(traffic.some((t) => t.path === "/api/projects/p1/prepare" && t.status === 500)).toBe(
          true,
        );
        expect(
          recorded.filter((r) => r.method === "POST" && r.url.includes("/api/logs/error-event")),
        ).toHaveLength(1);

        failErrorEvent = true;
        await expect(
          request("POST", "/api/logs/error-event", { body: { message: "test" } }),
        ).rejects.toThrow();
        await Promise.resolve();
        expect(
          recorded.filter((r) => r.method === "POST" && r.url.includes("/api/logs/error-event")),
        ).toHaveLength(2);
      } finally {
        setToken(null);
      }
    });

    it("triggers POST /api/system/self-update and decodes 202 response", async () => {
      const { setToken } = await import("./client");
      const { system } = await import("./endpoints");
      setToken("tok-test");

      const calls: Array<{ url: string; method: string; body: string | null }> = [];
      vi.stubGlobal(
        "fetch",
        vi.fn((input: string | URL | Request, init?: RequestInit) => {
          const url =
            typeof input === "string"
              ? input
              : input instanceof URL
                ? input.toString()
                : input.url;
          calls.push({
            url,
            method: init?.method ?? "GET",
            body: typeof init?.body === "string" ? init.body : null,
          });
          return Promise.resolve(
            new Response(
              JSON.stringify({
                accepted: true,
                pid: 4321,
                log_path: "logs/self_update.log",
                script: "scripts/build_exe.ps1",
                message: "Detached Gladron Core rebuild and restart scheduled.",
              }),
              {
                status: 202,
                headers: { "Content-Type": "application/json" },
              },
            ),
          );
        }),
      );

      try {
        const res = await system.selfUpdate({ auto_restart: true });
        expect(res.accepted).toBe(true);
        expect(res.pid).toBe(4321);
        expect(calls).toHaveLength(1);
        expect(calls[0]?.method).toBe("POST");
        expect(calls[0]?.url).toContain("/api/system/self-update");
        expect(calls[0]?.body).toBe(JSON.stringify({ auto_restart: true }));
      } finally {
        setToken(null);
      }
    });

    it("uses LONG_LLM_TIMEOUT_MS (300_000ms) for techintel.refresh and techintel.maint", async () => {
      const { LONG_LLM_TIMEOUT_MS, setToken } = await import("./client");
      const { techintel } = await import("./endpoints");
      setToken("tok-radar");

      const timeoutSpy = vi.spyOn(AbortSignal, "timeout");
      vi.stubGlobal(
        "fetch",
        vi.fn(() =>
          Promise.resolve(
            new Response(JSON.stringify({ ok: true }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          ),
        ),
      );

      try {
        await techintel.refresh({ project_id: "p1", force: true });
        await techintel.maint({ project_id: "p1", update_proposal_id: "prop-1" });
        expect(timeoutSpy).toHaveBeenCalledWith(LONG_LLM_TIMEOUT_MS);
        expect(timeoutSpy).toHaveBeenCalledTimes(2);
      } finally {
        timeoutSpy.mockRestore();
        setToken(null);
      }
    });

    it("suppresses persistent NETWORK_ERROR telemetry during teardown or self-update window", async () => {
      const {
        resetNetworkErrorSuppressionForTest,
        setToken,
        suppressNetworkErrorReporting,
      } = await import("./client");
      setToken("tok-teardown");
      const errorPosts: string[] = [];

      vi.stubGlobal(
        "fetch",
        vi.fn((input: string | URL | Request) => {
          const url =
            typeof input === "string"
              ? input
              : input instanceof URL
                ? input.toString()
                : input.url;
          if (url.includes("/api/logs/error-event")) {
            errorPosts.push(url);
            return Promise.resolve(new Response("{}", { status: 200 }));
          }
          return Promise.reject(new TypeError("Failed to fetch"));
        }),
      );

      try {
        suppressNetworkErrorReporting(30_000);
        await expect(
          request("POST", "/api/projects/p1/chats/c1/messages", { body: { content: "hi" } }),
        ).rejects.toThrow("Failed to fetch");
        expect(errorPosts).toHaveLength(0);
      } finally {
        resetNetworkErrorSuppressionForTest();
        setToken(null);
      }
    });
  });
  });
});
