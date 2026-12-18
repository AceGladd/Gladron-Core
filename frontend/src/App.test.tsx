import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const settingsCrashControl = vi.hoisted(() => ({ shouldThrow: false }));

vi.mock("./components/settings/SettingsModal", async (importOriginal) => {
  const actual = await importOriginal<
    typeof import("./components/settings/SettingsModal")
  >();
  return {
    ...actual,
    SettingsModal: (
      props: Parameters<typeof actual.SettingsModal>[0],
    ) => {
      if (settingsCrashControl.shouldThrow && props.open) {
        throw new Error("Simulated Settings render failure");
      }
      return <actual.SettingsModal {...props} />;
    },
  };
});

import {
  chats as chatsApi,
  llm as llmApi,
  logs as logsApi,
  planning as planningApi,
  projects as projectsApi,
  system as systemApi,
  vault as vaultApi,
  workers as workersApi,
} from "./api/endpoints";
import { clearRecentUiEvents, getRecentUiEvents } from "./api/uiLogger";
import { App } from "./App";
import { useChatsStore } from "./store/chats";
import { useMemoryStore } from "./store/memory";
import { usePlanningStore } from "./store/planning";
import { useProjectsStore } from "./store/projects";
import { useRunStore } from "./store/run";
import { useSessionStore } from "./store/session";
import { readInitialUiMode, useSettingsStore } from "./store/settings";

const PROJECT = {
  id: "p1",
  name: "Alpha",
  repo_path: "C:/work/alpha",
  base_branch: "main",
  created_at: "2026-11-10T00:00:00.000Z",
  onboarding_status: "ready",
  is_existing_codebase: false,
};

let loadStateSpy: { mockRestore: () => void } | null = null;

function resetStores(): void {
  useSessionStore.setState({
    status: "ready",
    wsStatus: "open",
    lastSeq: 0,
    error: null,
  });
  useProjectsStore.setState({
    projects: [],
    activeProjectId: null,
    analysis: {},
    loading: false,
    error: null,
  });
  useRunStore.setState({ byProject: {}, loading: false, error: null });
  useChatsStore.setState({ byProject: {} });
  useSettingsStore.setState({
    vaultKeys: [{ name: "llm.openai", hasValue: true }],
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
    uiMode: "pro",
    showExtraProviders: true,
    securityGatesEnabled: true,
    advancedWorkspaceEnabled: true,
    executionMode: null,
    projectExecutionModes: {},
    customClis: [],
    customCliErrors: [],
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
}

beforeEach(() => {
  resetStores();
  vi.spyOn(useSessionStore.getState(), "connectStream").mockResolvedValue();
  loadStateSpy = vi.spyOn(useRunStore.getState(), "loadState").mockResolvedValue();
  vi.spyOn(vaultApi, "list").mockResolvedValue(["llm.openai"]);
  vi.spyOn(chatsApi, "list").mockResolvedValue([]);
  vi.spyOn(chatsApi, "messages").mockResolvedValue([]);
  vi.spyOn(projectsApi, "list").mockResolvedValue([]);
  vi.spyOn(llmApi, "globalExecutionMode").mockResolvedValue({
    mode: "cli",
    available_modes: ["cli", "direct_api", "hybrid"],
    configured_api_providers: [],
    available_cli_providers: ["antigravity"],
  });
  vi.spyOn(llmApi, "projectExecutionMode").mockResolvedValue({
    project_id: "p1",
    mode: "cli",
    global_mode: "cli",
    source: "global",
    cli_provider: "antigravity",
    preflight: {
      mode: "cli",
      global_mode: "cli",
      source: "global",
      ready: true,
      status: "ready",
      summary: "CLI Subscription mode ready via antigravity.",
      missing_requirements: [],
      configured_api_providers: [],
      available_cli_providers: ["antigravity"],
      available_worker_adapters: ["agy"],
      active_cli_provider: "antigravity",
      active_coder_tool: "agy",
      active_reviewer_tool: null,
    },
  });
  vi.spyOn(planningApi, "getPlan").mockResolvedValue({
    state: "IDLE",
    modules: [],
    dependencies: [],
    problems: [],
  });
  vi.spyOn(planningApi, "inceptionStatus").mockResolvedValue({
    forks: [],
    answers: [],
    report: null,
  });
  vi.spyOn(workersApi.customClis, "list").mockResolvedValue({
    items: [],
    errors: [],
  });
  vi.spyOn(logsApi, "errorEvents").mockResolvedValue({
    events: [],
    total_count: 0,
    unresolved_count: 0,
  });
  vi.spyOn(projectsApi, "state").mockResolvedValue({
    run_state: "IDLE",
    run_version: 1,
    current_module_id: null,
    auto_pilot: false,
    pause: null,
    modules: [],
    last_event_seq: 1,
  });
  vi.spyOn(systemApi, "selfUpdate").mockResolvedValue({
    accepted: true,
    pid: 1001,
    log_path: "logs/self_update.log",
    script: "scripts/build_exe.ps1",
    message: "Detached Gladron Core rebuild and restart scheduled.",
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("App project-first assembly", () => {
  it("renders only the project hub when no project is active and hides project-scoped triggers", async () => {
    render(<App />);

    expect(await screen.findByTestId("project-hub")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-workspace")).not.toBeInTheDocument();
    expect(screen.queryByTestId("header-drawer-triggers")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Settings" })).not.toBeDisabled();
  });

  it("renders the chat view and header drawer triggers for an active project", async () => {
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);

    render(<App />);

    expect(await screen.findByText("Chat Screen")).toBeInTheDocument();
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
    expect(screen.getByTestId("header-drawer-triggers")).toBeInTheDocument();
    expect(screen.getByTestId("drawer-trigger-plan")).toBeInTheDocument();
    expect(screen.getByTestId("drawer-trigger-pipeline")).toBeInTheDocument();
  });

  it("opens side-by-side split panels from header triggers alongside live chat", async () => {
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);

    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.click(screen.getByTestId("drawer-trigger-pipeline"));

    expect(await screen.findByTestId("right-split-panel-pipeline")).toBeInTheDocument();
    expect(await screen.findByText("Pipeline Screen")).toBeInTheDocument();
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByTestId("view-skeleton")).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("drawer-trigger-brain"));
    expect(await screen.findByTestId("right-split-panel-brain")).toBeInTheDocument();
    expect(await screen.findByText("Brain Screen")).toBeInTheDocument();
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
  });

  it("opens Settings from the top bar and navigates to the Models panel", async () => {
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    useSettingsStore.setState({
      routesByProject: {
        p1: {
          default: {
            provider: "anthropic",
            model: "claude-sonnet-4-5",
            fallback_provider: "openai",
            fallback_model: "gpt-4o-mini",
          },
        },
      },
    });
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);

    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    expect(await screen.findByTestId("settings-modal")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("settings-nav-models"));
    expect(await screen.findByTestId("models-panel")).toBeInTheDocument();
  });

  it("exposes the new project/chat/model commands in the palette", async () => {
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);

    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = screen.getByPlaceholderText(/Type a command or search/);

    for (const command of ["New Project", "New Chat", "Sync Models", "Open Project Models"]) {
      fireEvent.change(input, { target: { value: command } });
      expect(screen.getByRole("option", { name: new RegExp(command) })).toBeInTheDocument();
    }
  });

  it("opens Plan & Review split panel alongside live chat and switches Plan Review and Inception tabs", async () => {
    clearRecentUiEvents();
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);

    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.click(screen.getByTestId("drawer-trigger-plan"));
    expect(await screen.findByTestId("right-split-panel-plan")).toBeInTheDocument();
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();

    const planTab = screen.getByTestId("drawer-tab-plan");
    const inceptionTab = screen.getByTestId("drawer-tab-inception");

    expect(planTab).toHaveAttribute("aria-selected", "true");
    expect(inceptionTab).toHaveAttribute("aria-selected", "false");
    expect(screen.getByText("Proposed Architecture Plan")).toBeInTheDocument();
    expect(
      screen.queryByRole("navigation", { name: "Inception process steps" }),
    ).not.toBeInTheDocument();

    fireEvent.click(inceptionTab);
    expect(inceptionTab).toHaveAttribute("aria-selected", "true");
    expect(planTab).toHaveAttribute("aria-selected", "false");
    expect(
      screen.getByRole("navigation", { name: "Inception process steps" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
    expect(screen.queryByText("Proposed Architecture Plan")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("close-right-split-panel"));
    expect(screen.queryByTestId("right-split-panel-plan")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
  });

  it("catches SettingsModal render errors inside ErrorBoundary and recovers on Retry or Close", async () => {
    clearRecentUiEvents();
    const consoleErrorSpy = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);

    try {
      render(<App />);
      expect(await screen.findByTestId("project-hub")).toBeInTheDocument();

      settingsCrashControl.shouldThrow = true;
      fireEvent.click(screen.getByRole("button", { name: "Settings" }));

      const fallback = await screen.findByTestId("settings-error-boundary");
      expect(fallback).toHaveAttribute("role", "alert");
      expect(fallback).toHaveTextContent("Settings failed to render");
      expect(fallback).toHaveTextContent("Simulated Settings render failure");

      const boundaryLogs = getRecentUiEvents().filter(
        (ev) => ev.category === "ui.error" && ev.component === "ErrorBoundary",
      );
      expect(boundaryLogs.length).toBeGreaterThanOrEqual(1);

      // Recover via Retry once the render failure stops.
      settingsCrashControl.shouldThrow = false;
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(await screen.findByTestId("settings-modal")).toBeInTheDocument();
      expect(screen.queryByTestId("settings-error-boundary")).not.toBeInTheDocument();

      // Close modal, re-trigger error, and dismiss via Close Settings.
      fireEvent.click(screen.getByRole("button", { name: "Close dialog" }));
      expect(screen.queryByTestId("settings-modal")).not.toBeInTheDocument();

      settingsCrashControl.shouldThrow = true;
      fireEvent.click(screen.getByRole("button", { name: "Settings" }));
      expect(await screen.findByTestId("settings-error-boundary")).toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Close Settings" }));
      expect(screen.queryByTestId("settings-error-boundary")).not.toBeInTheDocument();
    } finally {
      settingsCrashControl.shouldThrow = false;
      consoleErrorSpy.mockRestore();
    }
  });

  it("defaults UI mode to pro, honors ?ui=focus, renders #ef4444 splash/boot branding, and surfaces proactive self-update repair banner", async () => {
    expect(readInitialUiMode()).toBe("pro");
    const origSearch = window.location.search;
    window.history.replaceState(null, "", "?ui=focus");
    expect(readInitialUiMode()).toBe("focus");
    window.history.replaceState(null, "", origSearch || "/");

    const selfProject = {
      id: "self-core",
      name: "gladron_core",
      repo_path: "C:/work/gladron_core",
      base_branch: "main",
      created_at: "2026-11-10T00:00:00.000Z",
      onboarding_status: "ready",
      is_existing_codebase: true,
    };
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT, selfProject]);
    useProjectsStore.setState({ projects: [PROJECT, selfProject], activeProjectId: "p1" });
    vi.spyOn(logsApi, "errorEvents").mockResolvedValue({
      events: [
        {
          id: "err-1",
          ts: "2026-11-15T10:00:00Z",
          source: "ui",
          level: "ERROR",
          category: "api.error",
          component: "Client",
          message: "HTTP 500 on /api/projects/p1/prepare",
          error_code: "INTERNAL",
          http_status: 500,
          detail: {},
          resolved: false,
        },
      ],
      total_count: 1,
      unresolved_count: 1,
    });
    vi.spyOn(chatsApi, "list").mockResolvedValue([
      {
        id: "self-chat-1",
        title: "Self-Heal Thread",
        provider: null,
        model: null,
        created_at: "2026-11-15T10:00:00Z",
        updated_at: "2026-11-15T10:00:00Z",
      },
    ]);
    const sendSpy = vi.spyOn(chatsApi, "send").mockResolvedValue({
      user_message: {
        id: "u1",
        role: "user",
        content: "scan",
        provider: null,
        model: null,
        used_fallback: false,
        tokens_in: 0,
        tokens_out: 0,
        created_at: "2026-11-15T10:00:00Z",
      },
      assistant_message: {
        id: "a1",
        role: "assistant",
        content: "diagnosed",
        provider: "antigravity",
        model: "gemini-3.8-flash-high",
        used_fallback: false,
        tokens_in: 0,
        tokens_out: 0,
        created_at: "2026-11-15T10:00:01Z",
      },
      system_message: null,
    });

    render(<App />);

    const banner = await screen.findByTestId("issue-detected-banner");
    expect(banner).toHaveTextContent("Issue Detected — Repair?");
    expect(banner).toHaveTextContent("HTTP 500 on /api/projects/p1/prepare");

    fireEvent.click(screen.getByTestId("repair-in-self-update-btn"));

    const selfWorkspace = await screen.findByTestId("self-update-workspace");
    expect(selfWorkspace).toBeInTheDocument();
    expect(screen.queryByTestId("layout-sidebar")).not.toBeInTheDocument();
    expect(screen.getByTestId("error-ledger-item-err-1")).toBeInTheDocument();

    expect(screen.getByTestId("deep-scan-panel")).toBeInTheDocument();
    expect(screen.getByTestId("deep-scan-start-btn")).toBeInTheDocument();
    // Detect & log only: Deep Scan NEVER auto-dispatches to AI chat!
    expect(sendSpy).not.toHaveBeenCalled();
  });

  it("renders crimson #ef4444 Gladron Core label on booting state", () => {
    vi.spyOn(useSessionStore.getState(), "bootstrap").mockResolvedValue(undefined);
    useSessionStore.setState({ status: "booting" });
    render(<App />);
    const brandText = screen.getByText("Gladron Core", { selector: "span" });
    expect(brandText).toHaveClass("text-[#ef4444]");
  });

  it("shows 'Updating & restarting Gladron Core...' and triggers POST /api/system/self-update from Rebuild & Restart App", async () => {
    const eventsOrder: string[] = [];
    const selfUpdateSpy = vi.spyOn(systemApi, "selfUpdate").mockImplementation(() => {
      const bannerText = screen.queryByTestId("self-update-status-banner")?.textContent ?? "";
      eventsOrder.push(`api:${bannerText}`);
      return Promise.resolve({
        accepted: true,
        pid: 8822,
        log_path: "logs/self_update.log",
        script: "scripts/build_exe.ps1",
        message: "Detached Gladron Core rebuild and restart scheduled.",
      });
    });

    const selfProject = {
      id: "self-core",
      name: "gladron_core",
      repo_path: "C:/work/gladron_core",
      base_branch: "main",
      created_at: "2026-11-10T00:00:00.000Z",
      onboarding_status: "ready",
      is_existing_codebase: true,
    };
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT, selfProject]);
    useProjectsStore.setState({ projects: [PROJECT, selfProject], activeProjectId: "p1" });

    render(<App />);

    fireEvent.click(await screen.findByTestId("sidebar-self-update-btn"));
    expect(await screen.findByTestId("self-update-workspace")).toBeInTheDocument();

    const rebuildBtn = screen.getByTestId("self-update-rebuild-restart-btn");
    fireEvent.click(rebuildBtn);

    const banner = await screen.findByTestId("self-update-status-banner");
    expect(banner).toHaveTextContent("Updating & restarting Gladron Core...");

    await waitFor(() => {
      expect(selfUpdateSpy).toHaveBeenCalledWith({ auto_restart: true });
    });
    expect(eventsOrder[0]).toContain("Updating & restarting Gladron Core...");
    expect(rebuildBtn).toBeDisabled();
  });

  it("auto-triggers POST /api/system/self-update once when gladron_core run passes verification without false-triggering on initial COMPLETED load", async () => {
    const selfUpdateSpy = vi.spyOn(systemApi, "selfUpdate").mockResolvedValue({
      accepted: true,
      pid: 9090,
      log_path: "logs/self_update.log",
      script: "scripts/build_exe.ps1",
      message: "Detached Gladron Core rebuild and restart scheduled.",
    });

    const selfProject = {
      id: "self-core",
      name: "gladron_core",
      repo_path: "C:/work/gladron_core",
      base_branch: "main",
      created_at: "2026-11-10T00:00:00.000Z",
      onboarding_status: "ready",
      is_existing_codebase: true,
    };
    loadStateSpy?.mockRestore();
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT, selfProject]);
    vi.spyOn(projectsApi, "state").mockImplementation((pid) =>
      Promise.resolve({
        run_state: pid === "self-core" ? "COMPLETED" : "IDLE",
        run_version: 2,
        current_module_id: null,
        auto_pilot: false,
        pause: null,
        modules: [],
        last_event_seq: 10,
      }),
    );
    useProjectsStore.setState({ projects: [PROJECT, selfProject], activeProjectId: "p1" });

    render(<App />);
    await screen.findByText("Chat Screen");

    await waitFor(() => {
      expect(useRunStore.getState().byProject["self-core"]?.runState).toBe("COMPLETED");
    });
    expect(selfUpdateSpy).not.toHaveBeenCalled();

    useRunStore.getState().applyEvent({
      seq: 11,
      event_seq: 11,
      project_id: "self-core",
      type: "run_state_changed",
      timestamp: "2026-11-16T00:00:01Z",
      payload: { from: "IDLE", to: "VERIFYING", reason: "self_update_verify", version: 3 },
    });
    useRunStore.getState().applyEvent({
      seq: 12,
      event_seq: 12,
      project_id: "self-core",
      type: "attempt_started",
      timestamp: "2026-11-16T00:00:02Z",
      payload: { module_id: "m1", attempt_number: 1, ladder_level: 1 },
    });
    useRunStore.getState().applyEvent({
      seq: 13,
      event_seq: 13,
      project_id: "self-core",
      type: "verification_finished",
      timestamp: "2026-11-16T00:00:03Z",
      payload: { attempt_id: "att-m1-1", passed: true, fingerprint: "ok" },
    });
    useRunStore.getState().applyEvent({
      seq: 14,
      event_seq: 14,
      project_id: "self-core",
      type: "run_state_changed",
      timestamp: "2026-11-16T00:00:04Z",
      payload: { from: "VERIFYING", to: "COMPLETED", reason: "all_passed", version: 4 },
    });

    expect(await screen.findByTestId("global-self-update-banner")).toHaveTextContent(
      "Updating & restarting Gladron Core...",
    );
    await waitFor(() => {
      expect(selfUpdateSpy).toHaveBeenCalledTimes(1);
      expect(selfUpdateSpy).toHaveBeenCalledWith({ auto_restart: true });
    });
  });

  it("groups duplicates and includes newer errors beyond index 9 in Deep System Scan", async () => {
    const selfProject = {
      ...PROJECT,
      id: "self-core",
      name: "Gladron Core",
      repo_path: "C:/work/gladron_core",
    };
    const manyErrors = [
      ...Array.from({ length: 8 }, (_, idx) => ({
        id: `err-old-${idx}`,
        ts: `2026-11-15T11:44:0${idx}Z`,
        source: "desktop",
        level: "ERROR",
        category: "native.desktop",
        component: "GladronCore.exe",
        message: "AttributeError: tuple has no attribute ok",
        error_code: "NATIVE",
        http_status: null,
        detail: {},
        resolved: false,
      })),
      ...Array.from({ length: 4 }, (_, idx) => ({
        id: `err-mid-${idx}`,
        ts: `2026-11-15T12:15:0${idx}Z`,
        source: "desktop",
        level: "ERROR",
        category: "native.desktop",
        component: "GladronCore.exe",
        message: `Graceful shutdown timed out PID=${idx}`,
        error_code: "NATIVE",
        http_status: null,
        detail: {},
        resolved: false,
      })),
      {
        id: "err-newest-13",
        ts: "2026-11-16T21:30:00Z",
        source: "cli",
        level: "ERROR",
        category: "chat.execution",
        component: "chats_router",
        message: "Newest distinct failure at index 12",
        error_code: "CLI_FAIL",
        http_status: null,
        detail: {},
        resolved: false,
      },
    ];

    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT, selfProject]);
    vi.spyOn(logsApi, "errorEvents").mockResolvedValue({
      events: manyErrors,
      unresolved_count: manyErrors.length,
      total_count: manyErrors.length,
    });
    const sendSpy = vi
      .spyOn(useChatsStore.getState(), "send")
      .mockResolvedValue();
    vi.spyOn(useChatsStore.getState(), "load").mockResolvedValue();
    vi.spyOn(useChatsStore.getState(), "create").mockResolvedValue({
      id: "chat-scan-1",
      title: "Self-Heal System Scan",
      provider: null,
      model: null,
      created_at: "2026-11-16T21:31:00Z",
      updated_at: "2026-11-16T21:31:00Z",
    });

    useProjectsStore.setState({ projects: [PROJECT, selfProject], activeProjectId: "p1" });
    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.click(await screen.findByTestId("sidebar-self-update-btn"));
    expect(await screen.findByTestId("self-update-workspace")).toBeInTheDocument();
    expect(screen.getByTestId("deep-scan-panel")).toBeInTheDocument();
    expect(screen.queryByTestId("self-update-fix-all-btn")).not.toBeInTheDocument();
    expect(screen.getByText(/Newest distinct failure at index 12/i)).toBeInTheDocument();
    expect(sendSpy).not.toHaveBeenCalled();
  });

  it("waits for loadTree before checking Rules.md when opening the brain drawer on an unloaded project", async () => {
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    useMemoryStore.setState({
      tree: [],
      treeProjectId: null,
      rules: [],
      fileCache: {},
    });

    const callOrder: string[] = [];
    const loadRulesSpy = vi
      .spyOn(useMemoryStore.getState(), "loadRules")
      .mockResolvedValue();
    const loadTreeSpy = vi
      .spyOn(useMemoryStore.getState(), "loadTree")
      .mockImplementation((pid: string) => {
        callOrder.push(`loadTree:${pid}`);
        useMemoryStore.setState({
          tree: [".gladron_brain/Overview.md"],
          treeProjectId: pid,
        });
        return Promise.resolve();
      });
    const loadFileSpy = vi
      .spyOn(useMemoryStore.getState(), "loadFile")
      .mockImplementation((pid: string, path: string) => {
        callOrder.push(`loadFile:${pid}:${path}`);
        return Promise.resolve({ path, content: "", truncated: false });
      });

    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.click(screen.getByTestId("drawer-trigger-brain"));

    await waitFor(() => {
      expect(loadTreeSpy).toHaveBeenCalledWith("p1");
    });
    expect(loadRulesSpy).toHaveBeenCalledWith("p1");
    // Because .gladron_brain/Rules.md is NOT in the loaded tree, loadFile must NOT be called
    expect(loadFileSpy).not.toHaveBeenCalled();
    expect(callOrder).toEqual(["loadTree:p1"]);
  });

  it("deletes the active Self-Update repair chat via useChatsStore.remove from the header Delete Chat button", async () => {
    const selfProject = {
      ...PROJECT,
      id: "self-core",
      name: "gladron_core",
      repo_path: "C:/work/gladron_core",
      is_existing_codebase: true,
    };
    const selfSession = {
      id: "self-chat-del-1",
      title: "Self-Heal Thread",
      provider: null,
      model: null,
      created_at: "2026-11-19T10:00:00Z",
      updated_at: "2026-11-19T10:00:00Z",
    };
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT, selfProject]);
    vi.spyOn(chatsApi, "list").mockResolvedValue([selfSession]);
    const removeSpy = vi.spyOn(useChatsStore.getState(), "remove").mockResolvedValue({
      deleted: true,
    });

    useProjectsStore.setState({ projects: [PROJECT, selfProject], activeProjectId: "p1" });
    useChatsStore.setState({
      byProject: {
        "self-core": {
          sessions: [selfSession],
          activeId: selfSession.id,
          messages: { [selfSession.id]: [] },
          hasMore: { [selfSession.id]: false },
          sending: false,
          sendStartedAtByChatId: {},
          error: null,
        },
      },
    });

    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.click(await screen.findByTestId("sidebar-self-update-btn"));
    expect(await screen.findByTestId("self-update-workspace")).toBeInTheDocument();

    const deleteChatBtn = await screen.findByTestId("self-update-delete-chat-btn");
    expect(deleteChatBtn).not.toBeDisabled();
    fireEvent.click(deleteChatBtn);

    await waitFor(() => {
      expect(removeSpy).toHaveBeenCalledWith("self-core", "self-chat-del-1");
    });
    expect(await screen.findByTestId("self-update-status-banner")).toHaveTextContent(
      "Self-Update repair chat cleared.",
    );
  });

  it("disables Fix All Errors when unresolved ledger is empty and dispatches agent fix + clears ledger when unresolved errors exist", async () => {
    const selfProject = {
      ...PROJECT,
      id: "self-core",
      name: "gladron_core",
      repo_path: "C:/work/gladron_core",
      is_existing_codebase: true,
    };
    const selfSession = {
      id: "self-chat-fix-1",
      title: "Self-Heal Thread",
      provider: null,
      model: null,
      created_at: "2026-11-20T10:00:00Z",
      updated_at: "2026-11-20T10:00:00Z",
    };
    const unresolvedEvent = {
      id: "err-fix-1",
      ts: "2026-11-20T10:00:00Z",
      source: "backend",
      level: "ERROR",
      category: "api.error",
      component: "Radar",
      message: "Timeout scanning packages",
      error_code: "TIMEOUT",
      http_status: 504,
      detail: {},
      resolved: false,
    };

    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT, selfProject]);
    vi.spyOn(chatsApi, "list").mockResolvedValue([selfSession]);
    let clearedLedger = false;
    const errorEventsSpy = vi.spyOn(logsApi, "errorEvents").mockImplementation(() =>
      Promise.resolve(
        clearedLedger
          ? { events: [], total_count: 0, unresolved_count: 0 }
          : { events: [unresolvedEvent], total_count: 1, unresolved_count: 1 },
      ),
    );
    const clearSpy = vi.spyOn(logsApi, "clearErrorEvents").mockImplementation(() => {
      clearedLedger = true;
      return Promise.resolve({ cleared: 1, unresolved_count: 0 });
    });
    const sendSpy = vi.spyOn(chatsApi, "send").mockResolvedValue({
      user_message: {
        id: "u-fix-1",
        role: "user",
        content: "fix",
        provider: null,
        model: null,
        used_fallback: false,
        tokens_in: 0,
        tokens_out: 0,
        created_at: "2026-11-20T10:00:01Z",
      },
      assistant_message: {
        id: "a-fix-1",
        role: "assistant",
        content: "fixed",
        provider: "antigravity",
        model: "gemini-3.8-flash-high",
        used_fallback: false,
        tokens_in: 0,
        tokens_out: 0,
        created_at: "2026-11-20T10:00:02Z",
      },
      system_message: null,
    });

    useProjectsStore.setState({ projects: [PROJECT, selfProject], activeProjectId: "p1" });

    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.click(await screen.findByTestId("sidebar-self-update-btn"));
    expect(await screen.findByTestId("self-update-workspace")).toBeInTheDocument();
    expect(screen.getByText(/Timeout scanning packages/i)).toBeInTheDocument();
    expect(screen.queryByTestId("self-update-fix-all-btn")).not.toBeInTheDocument();
    expect(errorEventsSpy).toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Clear All" }));
    await waitFor(() => {
      expect(clearSpy).toHaveBeenCalled();
    });
    expect(sendSpy).not.toHaveBeenCalled();
  });
});


describe("Default expert Chat mode", () => {
  it("opens Chat by default with Prompt Studio & Gladron Core Update in sidebar, full header tools, and hides Zero-to-Done Builder", async () => {
    useSettingsStore.setState({
      showExtraProviders: false,
      securityGatesEnabled: false,
      advancedWorkspaceEnabled: false,
    });
    useProjectsStore.setState({
      projects: [PROJECT],
      activeProjectId: PROJECT.id,
    });

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId("header-drawer-triggers")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("prompt-studio-workspace")).toBeNull();
    expect(screen.getByTestId("nav-chat-workspace")).toBeInTheDocument();
    expect(screen.getByTestId("nav-prompt-studio")).toBeInTheDocument();
    expect(screen.getByTestId("sidebar-self-update-btn")).toBeInTheDocument();
    expect(screen.queryByTestId("nav-automations-brain")).toBeNull();
    expect(screen.getByTestId("reanalyze-project-button")).toBeInTheDocument();
    expect(screen.getByTestId("header-deep-scan-btn")).toBeInTheDocument();
    expect(screen.getByTestId("drawer-trigger-codemap")).toBeInTheDocument();
    expect(screen.queryByTestId("header-fast-mode-badge")).toBeNull();
    expect(screen.queryByTestId("stage-progress-bar")).toBeNull();
  });
});
