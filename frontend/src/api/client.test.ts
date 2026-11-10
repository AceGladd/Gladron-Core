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
          body: { content: "hello" },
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
  });
});
