import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  analysis as analysisApi,
  chats as chatsApi,
  llm as llmApi,
  vault as vaultApi,
  workspace as workspaceApi,
} from "../api/endpoints";
import type {
  AnalysisState,
  ChatMessage,
  ChatRole,
  ChatSession,
  FolderInspection,
  SendMessageResponse,
} from "../api/types";
import { useChatsStore } from "./chats";
import { ANALYSIS_POLL_INTERVAL_MS, useProjectsStore } from "./projects";
import { useSettingsStore } from "./settings";

const LOADING = {
  vault: false,
  models: false,
  routes: false,
  privacy: false,
  budget: false,
  workers: false,
  hooks: false,
  doctor: false,
};

const ERRORS = {
  vault: null,
  models: null,
  routes: null,
  privacy: null,
  budget: null,
  workers: null,
  hooks: null,
  doctor: null,
};

function chatSession(id: string, title = "Chat"): ChatSession {
  return {
    id,
    title,
    provider: null,
    model: null,
    created_at: "2026-11-10T00:00:00.000Z",
    updated_at: "2026-11-10T00:00:00.000Z",
  };
}

function chatMessage(id: string, role: ChatRole, content: string): ChatMessage {
  return {
    id,
    role,
    content,
    provider: null,
    model: null,
    used_fallback: false,
    tokens_in: 0,
    tokens_out: 0,
    created_at: "2026-11-10T00:00:00.000Z",
  };
}

function inspection(overrides: Partial<FolderInspection> = {}): FolderInspection {
  return {
    exists: true,
    is_empty: false,
    file_count: 1,
    truncated: false,
    has_git: false,
    languages: { Python: 1 },
    manifests: [],
    size_bytes: 10,
    requires_approval: true,
    ...overrides,
  };
}

function analysisState(status: AnalysisState["status"]): AnalysisState {
  return {
    status,
    inspection: inspection(),
    summary_markdown: null,
    error_code: null,
  };
}

beforeEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  useProjectsStore.getState().stopAnalysisPolling();
  useProjectsStore.setState({
    projects: [],
    activeProjectId: null,
    analysis: {},
    loading: false,
    error: null,
  });
  useChatsStore.setState({ byProject: {} });
  useSettingsStore.setState({
    vaultKeys: [],
    models: [],
    catalog: null,
    routes: {},
    routesByProject: {},
    usageByProject: {},
    privacy: null,
    budget: null,
    workersProbe: null,
    workersPriority: [],
    hooksStatus: null,
    doctorResults: null,
    loading: { ...LOADING },
    error: { ...ERRORS },
  });
});

afterEach(() => {
  useProjectsStore.getState().stopAnalysisPolling();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("Per-project stores (M14)", () => {
  describe("Chats", () => {
    it("keeps sessions, messages, and active chats isolated per project", async () => {
      vi.spyOn(chatsApi, "list").mockImplementation((pid: string) =>
        Promise.resolve([
          chatSession(pid === "p1" ? "c1" : "c2", pid === "p1" ? "One" : "Two"),
        ]),
      );
      vi.spyOn(chatsApi, "messages").mockImplementation(
        (pid: string, chatId: string) =>
          Promise.resolve([
            chatMessage(`${chatId}-m1`, "user", `${pid}:${chatId}:hello`),
          ]),
      );

      await useChatsStore.getState().load("p1");
      await useChatsStore.getState().load("p2");

      const byProject = useChatsStore.getState().byProject;
      expect(byProject["p1"]?.sessions.map((s) => s.id)).toEqual(["c1"]);
      expect(byProject["p1"]?.activeId).toBe("c1");
      expect(byProject["p1"]?.messages["c1"]?.[0]?.content).toBe("p1:c1:hello");
      expect(byProject["p2"]?.sessions.map((s) => s.id)).toEqual(["c2"]);
      expect(byProject["p2"]?.activeId).toBe("c2");
      expect(byProject["p2"]?.messages["c2"]?.[0]?.content).toBe("p2:c2:hello");

      vi.spyOn(chatsApi, "create").mockResolvedValueOnce(chatSession("c3", "New"));
      await useChatsStore.getState().create("p2", { title: "New" });

      expect(useChatsStore.getState().byProject["p1"]?.sessions).toHaveLength(1);
      expect(
        useChatsStore.getState().byProject["p2"]?.sessions.map((s) => s.id),
      ).toEqual(["c2", "c3"]);
      expect(useChatsStore.getState().byProject["p2"]?.activeId).toBe("c3");
    });

    it("marks history pages and loads older messages with the before cursor", async () => {
      useChatsStore.setState({
        byProject: {
          p1: {
            sessions: [chatSession("c1")],
            activeId: "c1",
            messages: {
              c1: Array.from({ length: 50 }, (_, index) =>
                chatMessage(`m${index + 50}`, "user", `message-${index + 50}`),
              ),
            },
            hasMore: { c1: true },
            sending: false,
            error: null,
          },
        },
      });
      const messagesSpy = vi.spyOn(chatsApi, "messages").mockResolvedValueOnce([
        chatMessage("m0", "user", "message-0"),
      ]);

      await useChatsStore.getState().loadMore("p1", "c1");

      expect(messagesSpy).toHaveBeenCalledWith("p1", "c1", {
        before: "m50",
        limit: 50,
      });
      const bucket = useChatsStore.getState().byProject["p1"];
      expect(bucket?.messages["c1"]?.[0]?.id).toBe("m0");
      expect(bucket?.messages["c1"]).toHaveLength(51);
      expect(bucket?.hasMore["c1"]).toBe(false);
    });

    it("shows an optimistic user message and rolls it back when send fails", async () => {
      useChatsStore.setState({
        byProject: {
          p1: {
            sessions: [chatSession("c1")],
            activeId: "c1",
            messages: { c1: [] },
            hasMore: { c1: false },
            sending: false,
            error: null,
          },
        },
      });

      let rejectSend!: (reason: unknown) => void;
      vi.spyOn(chatsApi, "send").mockReturnValueOnce(
        new Promise<SendMessageResponse>((_resolve, reject) => {
          rejectSend = reject;
        }),
      );

      const pending = useChatsStore.getState().send("p1", "c1", "hello world");
      const optimistic = useChatsStore.getState().byProject["p1"];
      expect(optimistic?.sending).toBe(true);
      expect(optimistic?.messages["c1"]).toHaveLength(1);
      expect(optimistic?.messages["c1"]?.[0]?.content).toBe("hello world");
      expect(optimistic?.messages["c1"]?.[0]?.id).toMatch(/^optimistic-/);

      rejectSend(new Error("network down"));
      await expect(pending).rejects.toThrow("network down");

      const rolledBack = useChatsStore.getState().byProject["p1"];
      expect(rolledBack?.sending).toBe(false);
      expect(rolledBack?.messages["c1"]).toEqual([]);
    });

    it("replaces the optimistic message with server messages on success", async () => {
      useChatsStore.setState({
        byProject: {
          p1: {
            sessions: [chatSession("c1")],
            activeId: "c1",
            messages: { c1: [] },
            hasMore: { c1: false },
            sending: false,
            error: null,
          },
        },
      });
      vi.spyOn(chatsApi, "send").mockResolvedValueOnce({
        user_message: chatMessage("u1", "user", "hi"),
        assistant_message: chatMessage("a1", "assistant", "hello"),
        system_message: null,
      });

      await useChatsStore.getState().send("p1", "c1", "hi");

      const bucket = useChatsStore.getState().byProject["p1"];
      expect(bucket?.sending).toBe(false);
      expect(bucket?.messages["c1"]?.map((message) => message.id)).toEqual([
        "u1",
        "a1",
      ]);
    });
  });

  describe("Settings project isolation", () => {
    it("keeps routes per project and exposes the selected project view", async () => {
      vi.spyOn(llmApi, "routes").mockImplementation((pid: string) =>
        Promise.resolve({
          chat: { provider: pid === "p1" ? "anthropic" : "openai", model: "m" },
        }),
      );

      await useSettingsStore.getState().loadRoutes("p1");
      await useSettingsStore.getState().loadRoutes("p2");

      const state = useSettingsStore.getState();
      expect(state.routesByProject["p1"]?.chat?.provider).toBe("anthropic");
      expect(state.routesByProject["p2"]?.chat?.provider).toBe("openai");
      expect(state.routes.chat?.provider).toBe("openai");
    });

    it("keeps token usage per project", async () => {
      vi.spyOn(llmApi, "usage").mockImplementation((pid: string) =>
        Promise.resolve({
          by_model: [],
          items: [],
          totals: {
            tokens_in: pid === "p1" ? 10 : 20,
            tokens_out: 0,
            calls: 1,
            cost_usd: 0,
          },
          spent_today_usd: 0,
          daily_budget_usd: null,
        }),
      );

      await useSettingsStore.getState().loadUsage("p1");
      await useSettingsStore.getState().loadUsage("p2");

      const state = useSettingsStore.getState();
      expect(state.usageByProject["p1"]?.totals.tokens_in).toBe(10);
      expect(state.usageByProject["p2"]?.totals.tokens_in).toBe(20);
    });
  });

  describe("Analysis polling", () => {
    it("polls only while analyzing and stops on ready", async () => {
      vi.useFakeTimers();
      const sequence = [
        analysisState("analyzing"),
        analysisState("analyzing"),
        analysisState("ready"),
      ];
      vi.spyOn(analysisApi, "approve").mockResolvedValue({ status: "analyzing" });
      const getSpy = vi
        .spyOn(analysisApi, "get")
        .mockImplementation(() =>
          Promise.resolve(sequence.shift() ?? analysisState("ready")),
        );

      await useProjectsStore
        .getState()
        .approveAnalysis("p1", { init_git: false, initial_commit: false });

      expect(getSpy).toHaveBeenCalledTimes(1);
      expect(useProjectsStore.getState().analysis["p1"]?.status).toBe("analyzing");

      await vi.advanceTimersByTimeAsync(ANALYSIS_POLL_INTERVAL_MS);
      expect(getSpy).toHaveBeenCalledTimes(2);

      await vi.advanceTimersByTimeAsync(ANALYSIS_POLL_INTERVAL_MS);
      expect(getSpy).toHaveBeenCalledTimes(3);
      expect(useProjectsStore.getState().analysis["p1"]?.status).toBe("ready");

      await vi.advanceTimersByTimeAsync(ANALYSIS_POLL_INTERVAL_MS * 10);
      expect(getSpy).toHaveBeenCalledTimes(3);
    });

    it("stops polling on project switch or explicit unmount", async () => {
      vi.useFakeTimers();
      vi.spyOn(analysisApi, "approve").mockResolvedValue({ status: "analyzing" });
      const getSpy = vi
        .spyOn(analysisApi, "get")
        .mockResolvedValue(analysisState("analyzing"));

      await useProjectsStore
        .getState()
        .approveAnalysis("p1", { init_git: false, initial_commit: false });
      expect(getSpy).toHaveBeenCalledTimes(1);

      await vi.advanceTimersByTimeAsync(ANALYSIS_POLL_INTERVAL_MS);
      expect(getSpy).toHaveBeenCalledTimes(2);

      useProjectsStore.setState({ activeProjectId: "p2" });
      await vi.advanceTimersByTimeAsync(ANALYSIS_POLL_INTERVAL_MS * 5);
      expect(getSpy).toHaveBeenCalledTimes(2);

      useProjectsStore.setState({ activeProjectId: null });
      await useProjectsStore
        .getState()
        .approveAnalysis("p1", { init_git: false, initial_commit: false });
      const afterRestart = getSpy.mock.calls.length;
      useProjectsStore.getState().stopAnalysisPolling();
      await vi.advanceTimersByTimeAsync(ANALYSIS_POLL_INTERVAL_MS * 5);
      expect(getSpy).toHaveBeenCalledTimes(afterRestart);
    });

    it("does not poll when approval does not return analyzing", async () => {
      vi.useFakeTimers();
      vi.spyOn(analysisApi, "approve").mockResolvedValue({ status: "ready" });
      const getSpy = vi
        .spyOn(analysisApi, "get")
        .mockResolvedValue(analysisState("ready"));

      await useProjectsStore
        .getState()
        .approveAnalysis("p1", { init_git: true, initial_commit: false });

      expect(getSpy).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(ANALYSIS_POLL_INTERVAL_MS * 5);
      expect(getSpy).toHaveBeenCalledTimes(1);
    });
  });

  describe("Workspace onboarding actions", () => {
    it("delegates inspect, pickFolder, and addRoot to the workspace endpoints", async () => {
      const inspectSpy = vi
        .spyOn(workspaceApi, "inspect")
        .mockResolvedValue(inspection());
      const pickSpy = vi
        .spyOn(workspaceApi, "pickFolder")
        .mockResolvedValue({ cancelled: false, path: "C:\\work" });
      const addSpy = vi
        .spyOn(workspaceApi, "addRoot")
        .mockResolvedValue({ added: "C:\\work", roots: ["C:\\work"] });

      const store = useProjectsStore.getState();
      expect(await store.inspect("C:\\work")).toEqual(inspection());
      expect(await store.pickFolder()).toEqual({
        cancelled: false,
        path: "C:\\work",
      });
      expect(await store.addRoot("C:\\work")).toEqual({
        added: "C:\\work",
        roots: ["C:\\work"],
      });
      expect(inspectSpy).toHaveBeenCalledWith("C:\\work");
      expect(pickSpy).toHaveBeenCalledTimes(1);
      expect(addSpy).toHaveBeenCalledWith("C:\\work");
    });
  });

  describe("Model catalog and vault keys", () => {
    it("derives the model list from the live catalog and refreshes it", async () => {
      const catalog = {
        brands: [
          {
            id: "anthropic",
            label: "Anthropic",
            keyless: false,
            local: false,
            key_set: true,
            models: 1,
            status: "ok",
            fetched_at: null,
          },
        ],
        models: [
          {
            id: "claude-live",
            provider: "anthropic",
            context_window: 1000,
            input_price_per_mtok: 1,
            output_price_per_mtok: 2,
            tags: ["coding"],
          },
        ],
      };
      const catalogSpy = vi.spyOn(llmApi, "catalog").mockResolvedValue(catalog);
      const refreshSpy = vi
        .spyOn(llmApi, "refresh")
        .mockResolvedValue({ ok: true });

      await useSettingsStore.getState().syncModels("anthropic");

      expect(refreshSpy).toHaveBeenCalledWith({
        provider: "anthropic",
        force: true,
      });
      expect(catalogSpy).toHaveBeenCalled();
      expect(useSettingsStore.getState().models).toEqual(["claude-live"]);
      expect(useSettingsStore.getState().catalog?.brands[0]?.id).toBe(
        "anthropic",
      );
    });

    it("writes llm.<provider> vault keys and never stores the secret value", async () => {
      const putSpy = vi.spyOn(vaultApi, "put").mockResolvedValue({ ok: true });
      const secret = "sk-ant-super-secret-0123456789";

      await useSettingsStore.getState().putKey("anthropic", secret);

      expect(putSpy).toHaveBeenCalledWith("llm.anthropic", { value: secret });
      expect(useSettingsStore.getState().vaultKeys).toEqual([
        { name: "llm.anthropic", hasValue: true },
      ]);

      const allState = JSON.stringify({
        settings: useSettingsStore.getState(),
        projects: useProjectsStore.getState(),
        chats: useChatsStore.getState(),
      });
      expect(allState).not.toContain(secret);
    });
  });
});
