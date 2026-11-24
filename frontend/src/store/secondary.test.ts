import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  llm as llmApi,
  memory as memoryApi,
  planning as planningApi,
  techintel as techintelApi,
  vault as vaultApi,
} from "../api/endpoints";
import type { StreamEvent } from "../api/events";
import { brainCacheKey, useMemoryStore } from "./memory";
import { usePlanningStore } from "./planning";
import { useSettingsStore } from "./settings";
import { useTechIntelStore } from "./techintel";
import {
  formatEventToLine,
  selectFiltered,
  useTelemetryStore,
} from "./telemetry";

describe("Secondary Zustand Stores", () => {
  beforeEach(() => {
    vi.restoreAllMocks();

    useTelemetryStore.setState({
      byProject: {},
      filters: { levels: [], sources: [], text: "" },
    });

    usePlanningStore.setState({
      inception: null,
      plan: null,
      arrs: [],
      sliceProposals: {},
      draftModules: {},
      loading: false,
      error: null,
    });

    useMemoryStore.setState({
      tree: [],
      fileCache: {},
      cacheOrder: [],
      proposals: [],
      adrs: [],
      rules: [],
      loading: false,
      error: null,
    });

    useTechIntelStore.setState({
      lock: null,
      components: null,
      profiles: null,
      updates: [],
      loading: false,
      error: null,
    });

    useSettingsStore.setState({
      vaultKeys: [],
      models: [],
      routes: {},
      privacy: null,
      budget: null,
      workersProbe: null,
      workersPriority: [],
      hooksStatus: null,
      doctorResults: null,
      loading: {
        vault: false,
        models: false,
        routes: false,
        privacy: false,
        budget: false,
        workers: false,
        hooks: false,
        doctor: false,
      },
      error: {
        vault: null,
        models: null,
        routes: null,
        privacy: null,
        budget: null,
        workers: null,
        hooks: null,
        doctor: null,
      },
    });
  });

  describe("Telemetry Store", () => {
    it("enforces ring buffer eviction at 5000 lines and preserves ordering", () => {
      const store = useTelemetryStore.getState();

      for (let i = 1; i <= 5005; i++) {
        const ev: StreamEvent = {
          seq: i,
          event_seq: i,
          project_id: "p1",
          type: "worker_output",
          timestamp: "2026-11-08T12:00:00Z",
          payload: {
            module_id: "m1",
            attempt_number: 1,
            text: `Line ${i}`,
          },
        };
        store.applyEvent(ev);
      }

      const proj = useTelemetryStore.getState().byProject["p1"];
      expect(proj).toBeDefined();
      expect(proj?.lines.length).toBe(5000);

      // Oldest 5 lines (1..5) evicted, 6..5005 remain
      expect(proj?.lines[0]?.text).toBe("Line 6");
      expect(proj?.lines[4999]?.text).toBe("Line 5005");
      expect(proj?.counters.info).toBe(5005);
    });

    it("correctly filters lines by levels, sources, and text", () => {
      const store = useTelemetryStore.getState();

      store.applyEvent({
        seq: 1,
        event_seq: 1,
        project_id: "p1",
        type: "gate_started",
        timestamp: "2026-11-08T12:00:00Z",
        payload: { gate: "G1" },
      });

      store.applyEvent({
        seq: 2,
        event_seq: 2,
        project_id: "p1",
        type: "finding",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          gate: "G3",
          severity: "HIGH",
          rule_id: "SEMGREP_RULE",
          file: "backend/auth.py",
          line: 42,
          message: "Potential SQL injection vulnerability",
        },
      });

      store.applyEvent({
        seq: 3,
        event_seq: 3,
        project_id: "p1",
        type: "worker_output",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          module_id: "m1",
          attempt_number: 1,
          text: "Ordinary worker line",
        },
      });

      // Filter by level 'error'
      store.setFilters({ levels: ["error"] });
      let filtered = selectFiltered(useTelemetryStore.getState(), "p1");
      expect(filtered.length).toBe(1);
      expect(filtered[0]?.source).toBe("finding");

      // Filter by source 'worker'
      store.setFilters({ levels: [], sources: ["worker"] });
      filtered = selectFiltered(useTelemetryStore.getState(), "p1");
      expect(filtered.length).toBe(1);
      expect(filtered[0]?.text).toContain("Ordinary worker");

      // Filter by text search 'SQL injection'
      store.setFilters({ levels: [], sources: [], text: "SQL injection" });
      filtered = selectFiltered(useTelemetryStore.getState(), "p1");
      expect(filtered.length).toBe(1);
      expect(filtered[0]?.text).toContain("SEMGREP_RULE");
    });

    it("handles pause, queueing, and flushing on resume", () => {
      const store = useTelemetryStore.getState();

      // Pause telemetry stream
      store.setPaused("p1", true);

      store.applyEvent({
        seq: 1,
        event_seq: 1,
        project_id: "p1",
        type: "command",
        timestamp: "2026-11-08T12:00:00Z",
        payload: { name: "start", actor: "alice" },
      });

      store.applyEvent({
        seq: 2,
        event_seq: 2,
        project_id: "p1",
        type: "command",
        timestamp: "2026-11-08T12:00:00Z",
        payload: { name: "pause", actor: "bob" },
      });

      let proj = useTelemetryStore.getState().byProject["p1"];
      expect(proj?.lines.length).toBe(0);
      expect(proj?.queue.length).toBe(2);

      // Resume: flush queue into active lines
      store.setPaused("p1", false);
      proj = useTelemetryStore.getState().byProject["p1"];
      expect(proj?.lines.length).toBe(2);
      expect(proj?.queue.length).toBe(0);
      expect(proj?.lines[0]?.text).toContain("alice");
      expect(proj?.lines[1]?.text).toContain("bob");
    });

    it("formats lines deterministically for each source", () => {
      const findingEvent: StreamEvent = {
        seq: 1,
        event_seq: 1,
        project_id: "p1",
        type: "finding",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          gate: "G3",
          severity: "HIGH",
          rule_id: "SEMGREP_xxx",
          file: "path",
          line: 12,
          message: "message",
        },
      };

      const line = formatEventToLine(findingEvent);
      expect(line?.text).toBe("[G3 HIGH] SEMGREP_xxx at path:12 — message");
      expect(line?.source).toBe("finding");
      expect(line?.level).toBe("error");
    });
  });

  describe("Planning Store", () => {
    it("separates local drafts from server data, updates on saveDraft, and supports approve flow", async () => {
      const store = usePlanningStore.getState();

      usePlanningStore.setState({
        plan: {
          state: "PROPOSED",
          modules: [
            {
              id: "mod-1",
              order_index: 1,
              title: "Original Title",
              kind: "CODE",
              status: "PENDING",
              description: "original desc",
            },
          ],
        },
      });

      // Set local edit draft
      store.setModuleDraft("mod-1", { title: "Draft Modified Title" });

      // Verify server data is untouched
      expect(
        usePlanningStore.getState().plan?.modules?.[0]?.title,
      ).toBe("Original Title");
      expect(
        usePlanningStore.getState().draftModules["mod-1"]?.title,
      ).toBe("Draft Modified Title");

      // Mock saveDraft
      vi.spyOn(planningApi, "putModule").mockResolvedValueOnce({
        id: "mod-1",
        order_index: 1,
        title: "Draft Modified Title",
        kind: "CODE",
        status: "PENDING",
        description: "original desc",
      });

      await store.saveDraft("p1", "mod-1");

      // Verify draft cleared and server module updated
      expect(
        usePlanningStore.getState().plan?.modules?.[0]?.title,
      ).toBe("Draft Modified Title");
      expect(
        usePlanningStore.getState().draftModules["mod-1"],
      ).toBeUndefined();

      // Approve plan flow
      vi.spyOn(planningApi, "approvePlan").mockResolvedValueOnce({
        ok: true,
        status: "APPROVED",
      });

      await store.approvePlan("p1");
      expect(usePlanningStore.getState().plan?.state).toBe("APPROVED");
    });
  });

  describe("Memory Store", () => {
    it("enforces LRU cache eviction when loading 31 files", async () => {
      const store = useMemoryStore.getState();

      vi.spyOn(memoryApi, "brainFile").mockImplementation((_pid, filePath) =>
        Promise.resolve({
          path: filePath,
          content: `Content of ${filePath}`,
          truncated: false,
        }),
      );

      for (let i = 1; i <= 31; i++) {
        await store.loadFile("p1", `doc-${i}.md`);
      }

      const cache = useMemoryStore.getState().fileCache;
      const order = useMemoryStore.getState().cacheOrder;

      expect(Object.keys(cache).length).toBe(30);
      expect(order.length).toBe(30);

      // doc-1.md was evicted
      expect(cache[brainCacheKey("p1", "doc-1.md")]).toBeUndefined();
      // doc-31.md is present
      expect(cache[brainCacheKey("p1", "doc-31.md")]).toBeDefined();
      expect(order[order.length - 1]).toBe(brainCacheKey("p1", "doc-31.md"));
    });

    it("scopes fileCache entries by (projectId, filePath) across project switches", async () => {
      const store = useMemoryStore.getState();

      const brainSpy = vi
        .spyOn(memoryApi, "brainFile")
        .mockImplementation((pid, filePath) =>
          Promise.resolve({
            path: filePath,
            content: `${pid}:${filePath}`,
            truncated: false,
          }),
        );

      const first = await store.loadFile("p1", ".gladron_brain/Rules.md");
      const second = await store.loadFile("p2", ".gladron_brain/Rules.md");

      expect(first.content).toBe("p1:.gladron_brain/Rules.md");
      expect(second.content).toBe("p2:.gladron_brain/Rules.md");
      expect(brainSpy).toHaveBeenCalledTimes(2);
      expect(
        store.getCachedFile("p1", ".gladron_brain/Rules.md")?.content,
      ).toBe("p1:.gladron_brain/Rules.md");
      expect(
        store.getCachedFile("p2", ".gladron_brain/Rules.md")?.content,
      ).toBe("p2:.gladron_brain/Rules.md");
    });

    it("updates proposal in list upon approveProposal", async () => {
      const store = useMemoryStore.getState();

      useMemoryStore.setState({
        proposals: [
          {
            id: "prop-1",
            project_id: "p1",
            kind: "RULE",
            text: "Old text",
            reason: "safety",
            scope: "global",
            source_event: "ev1",
            status: "PENDING",
            payload: {},
            created_at: "2026-11-08T00:00:00Z",
          },
        ],
      });

      vi.spyOn(memoryApi, "approveProposal").mockResolvedValueOnce({
        id: "prop-1",
        project_id: "p1",
        kind: "RULE",
        text: "Approved new text",
        reason: "safety",
        scope: "global",
        source_event: "ev1",
        status: "APPROVED",
        payload: {},
        created_at: "2026-11-08T00:00:00Z",
      });

      await store.approveProposal("p1", "prop-1", "Approved new text");

      const prop = useMemoryStore.getState().proposals[0];
      expect(prop?.status).toBe("APPROVED");
      expect(prop?.text).toBe("Approved new text");
    });
  });

  describe("TechIntel Store", () => {
    it("tracks loading state during radar refresh", async () => {
      const store = useTechIntelStore.getState();

      const refreshSpy = vi
        .spyOn(techintelApi, "refresh")
        .mockResolvedValueOnce({ ok: true });

      await store.refresh(true);

      expect(refreshSpy).toHaveBeenCalledWith({ force: true });
      expect(useTechIntelStore.getState().loading).toBe(false);
      expect(useTechIntelStore.getState().error).toBeNull();
    });
  });

  describe("Settings Store", () => {
    it("NEVER stores secret values in state (JSON serialization test)", async () => {
      const store = useSettingsStore.getState();

      const putSpy = vi
        .spyOn(vaultApi, "put")
        .mockResolvedValueOnce({ ok: true });

      const secretValue = "sk-super-secret-api-token-987654";
      await store.putKey("openai", secretValue);

      expect(putSpy).toHaveBeenCalledWith("llm.openai", {
        value: secretValue,
      });

      // Key metadata stored
      expect(useSettingsStore.getState().vaultKeys).toEqual([
        { name: "llm.openai", hasValue: true },
      ]);

      // Assert secret string is NEVER present anywhere in store state
      const serialized = JSON.stringify(useSettingsStore.getState());
      expect(serialized).not.toContain(secretValue);
    });

    it("returns masked flags only from vault list", async () => {
      const store = useSettingsStore.getState();

      vi.spyOn(vaultApi, "list").mockResolvedValueOnce([
        "OPENAI_KEY",
        "ANTHROPIC_KEY",
      ]);

      await store.loadVault();

      expect(useSettingsStore.getState().vaultKeys).toEqual([
        { name: "OPENAI_KEY", hasValue: true },
        { name: "ANTHROPIC_KEY", hasValue: true },
      ]);
    });

    it("calls proper endpoints for routes and privacy updates", async () => {
      const store = useSettingsStore.getState();

      const routesSpy = vi
        .spyOn(llmApi, "putRoutes")
        .mockResolvedValueOnce({ ok: true });
      const privacySpy = vi.spyOn(llmApi, "putPrivacy").mockResolvedValueOnce({
        local_only: true,
      });

      await store.saveRoutes("p1", {
        exec: { provider: "anthropic", model: "claude-3-5-sonnet" },
      });
      expect(routesSpy).toHaveBeenCalledWith("p1", {
        routes: { exec: { provider: "anthropic", model: "claude-3-5-sonnet" } },
      });

      await store.savePrivacy("p1", { local_only: true });
      expect(privacySpy).toHaveBeenCalledWith("p1", { local_only: true });
    });

    it("sets per-slice error state without throwing into components", async () => {
      const store = useSettingsStore.getState();

      vi.spyOn(llmApi, "budget").mockRejectedValueOnce(
        new Error("Budget service unavailable (HTTP 500)"),
      );

      // Must not throw
      await expect(store.loadBudget("p1")).resolves.toBeUndefined();

      expect(useSettingsStore.getState().loading.budget).toBe(false);
      expect(useSettingsStore.getState().error.budget).toContain(
        "Budget service unavailable",
      );
    });
  });
});
