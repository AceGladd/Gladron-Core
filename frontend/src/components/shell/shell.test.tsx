import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../../App";
import * as endpoints from "../../api/endpoints";
import { clearRecentUiEvents, getRecentUiEvents } from "../../api/uiLogger";
import { useChatsStore } from "../../store/chats";
import { brainCacheKey, useMemoryStore } from "../../store/memory";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSessionStore } from "../../store/session";
import { useSettingsStore } from "../../store/settings";
import { Layout, ProjectDrawer, Sidebar, TopBar, getProjectStatusDotTone } from "./shell";

beforeAll(() => {
  if (typeof HTMLDialogElement !== "undefined") {
    HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    };
    HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
      this.removeAttribute("open");
    };
  }
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Antigravity 2.0 Application Shell & Navigation", () => {
  beforeEach(() => {
    useSessionStore.setState({
      status: "ready",
      wsStatus: "open",
      lastSeq: 0,
      error: null,
    });
    useSettingsStore.setState({
      advancedWorkspaceEnabled: true,
      showExtraProviders: true,
      securityGatesEnabled: true,
    });

    useProjectsStore.setState({
      projects: [
        {
          id: "p1",
          name: "Project Alpha",
          repo_path: "C:/work/alpha",
          base_branch: "master",
          created_at: "2026-11-08T00:00:00Z",
          onboarding_status: "pending_approval",
          is_existing_codebase: true,
        },
        {
          id: "p2",
          name: "Project Beta",
          repo_path: "C:/work/beta",
          base_branch: "main",
          created_at: "2026-11-08T00:00:00Z",
          onboarding_status: "ready",
          is_existing_codebase: false,
        },
      ],
      activeProjectId: "p1",
      analysis: {},
      loading: false,
      error: null,
    });

    useChatsStore.setState({
      byProject: {
        p1: {
          sessions: [
            {
              id: "c1",
              title: "Main Thread",
              provider: "antigravity",
              model: "gemini-3.8-flash-high",
              created_at: "2026-11-08T00:00:00Z",
              updated_at: "2026-11-08T00:00:00Z",
            },
            {
              id: "c2",
              title: "Refactors",
              provider: "antigravity",
              model: "gemini-3.8-flash-high",
              created_at: "2026-11-08T00:00:00Z",
              updated_at: "2026-11-08T00:00:00Z",
            },
          ],
          activeId: "c1",
          messages: { c1: [], c2: [] },
          hasMore: { c1: false, c2: false },
          sending: false,
          sendStartedAtByChatId: {},
          error: null,
        },
      },
    });

    useRunStore.setState({
      byProject: {
        p1: {
          runState: "WORKING",
          runVersion: 1,
          currentModuleId: "mod-1",
          autoPilot: false,
          pause: null,
          modules: [
            {
              id: "mod-1",
              order_index: 1,
              title: "Module Alpha One",
              status: "DONE",
              code_attempts: 1,
              kind: "CODE",
            },
            {
              id: "mod-2",
              order_index: 2,
              title: "Module Alpha Two",
              status: "IDLE",
              code_attempts: 0,
              kind: "CODE",
            },
          ],
          attempts: {},
          lastEventSeq: 0,
          pendingDecisions: [],
        },
        p2: {
          runState: "IDLE",
          runVersion: 1,
          currentModuleId: null,
          autoPilot: false,
          pause: null,
          modules: [],
          attempts: {},
          lastEventSeq: 0,
          pendingDecisions: [],
        },
      },
      loading: false,
      error: null,
    });

    usePlanningStore.setState({
      inception: null,
      plan: null,
      arrs: [],
      loading: false,
      error: null,
    });

    useMemoryStore.setState({
      treeProjectId: "p1",
      tree: [".gladron_brain/Rules.md"],
      rules: [
        {
          rule_id: "R1",
          text: "Use pathlib for all filesystem operations",
          source: "user",
          scope: "backend",
          added: "2026-11-08",
        },
      ],
      fileCache: {
        [brainCacheKey("p1", ".gladron_brain/Rules.md")]: {
          path: ".gladron_brain/Rules.md",
          content: "# Rules\n- R1: Use pathlib for all filesystem operations",
          truncated: false,
        },
      },
    });

    useSettingsStore.setState({
      uiMode: "pro",
      routesByProject: {
        p1: {
          chat: {
            provider: "antigravity",
            model: "gemini-3.8-flash-high",
            fallback_provider: "openai",
            fallback_model: "gpt-4o-mini",
          },
        },
      },
      routes: {
        chat: {
          provider: "antigravity",
          model: "gemini-3.8-flash-high",
          fallback_provider: "openai",
          fallback_model: "gpt-4o-mini",
        },
      },
    });

    // Prevent background bootstrap calls in App unit tests from hitting unmocked HTTP
    vi.spyOn(useSessionStore.getState(), "connectStream").mockResolvedValue(undefined);
    vi.spyOn(useProjectsStore.getState(), "load").mockResolvedValue(undefined);
    vi.spyOn(useProjectsStore.getState(), "loadAnalysis").mockResolvedValue({
      status: "ready",
      inspection: {
        exists: true,
        is_empty: false,
        file_count: 1,
        truncated: false,
        has_git: true,
        languages: {},
        manifests: [],
        size_bytes: 0,
        requires_approval: false,
      },
      summary_markdown: null,
      error_code: null,
    });
    vi.spyOn(useSettingsStore.getState(), "loadVault").mockResolvedValue(undefined);
    vi.spyOn(useSettingsStore.getState(), "loadCatalog").mockResolvedValue(undefined);
    vi.spyOn(useSettingsStore.getState(), "loadWorkersProbe").mockResolvedValue(undefined);
    vi.spyOn(useSettingsStore.getState(), "loadRoutes").mockResolvedValue(undefined);
    vi.spyOn(useSettingsStore.getState(), "loadUsage").mockResolvedValue(undefined);
    vi.spyOn(useChatsStore.getState(), "load").mockResolvedValue(undefined);
    vi.spyOn(useRunStore.getState(), "loadState").mockResolvedValue(undefined);
    vi.spyOn(usePlanningStore.getState(), "loadPlan").mockResolvedValue(undefined);
    vi.spyOn(usePlanningStore.getState(), "loadInceptionStatus").mockResolvedValue(undefined);
    vi.spyOn(useMemoryStore.getState(), "loadRules").mockResolvedValue(undefined);
    vi.spyOn(useMemoryStore.getState(), "loadFile").mockResolvedValue({
      path: ".gladron_brain/Rules.md",
      content: "# Rules",
      truncated: false,
    });
    vi.spyOn(endpoints.logs, "errorEvents").mockResolvedValue({
      events: [],
      total_count: 0,
      unresolved_count: 0,
    });
  });

  describe("Session Boot States", () => {
    it("renders loading indicator when status is booting", () => {
      vi.spyOn(useSessionStore.getState(), "bootstrap").mockImplementation(() => Promise.resolve());
      useSessionStore.setState({ status: "booting" });
      render(<App />);

      expect(screen.getByRole("status", { name: "Loading session" })).toBeInTheDocument();
      expect(screen.getByText("Connecting to Gladron Core...")).toBeInTheDocument();
    });

    it("renders launcher instructions when status is needs_token", () => {
      useSessionStore.setState({ status: "needs_token" });
      render(<App />);

      expect(
        screen.getByText(
          "Start Gladron from the launcher; the panel receives its access token automatically.",
        ),
      ).toBeInTheDocument();
    });

    it("renders unauthorized screen when token is invalid or expired", () => {
      useSessionStore.setState({ status: "unauthorized" });
      render(<App />);

      expect(screen.getByText("Access Token Unauthorized")).toBeInTheDocument();
    });

    it("renders offline screen when backend is unreachable", () => {
      useSessionStore.setState({ status: "offline" });
      render(<App />);

      expect(screen.getByText("Backend Service Offline")).toBeInTheDocument();
    });

    it("renders flush Layout without StatusBar or ActivityBar when status is ready", () => {
      render(<App />);

      expect(screen.getByRole("main")).toBeInTheDocument();
      expect(screen.getByText("Chat Screen")).toBeInTheDocument();
      expect(screen.queryByTestId("layout-statusbar")).not.toBeInTheDocument();
      expect(screen.queryByTestId("layout-activity-bar")).not.toBeInTheDocument();
    });
  });

  describe("Sidebar Project Tree, Status Dots & Nested Conversations", () => {
    it("derives status dot tones for working, attention, and idle projects including active chat jobs", () => {
      expect(getProjectStatusDotTone("WORKING", "ready")).toBe("working");
      expect(getProjectStatusDotTone("IDLE", "ready", true, false)).toBe("working");
      expect(getProjectStatusDotTone("IDLE", "ready", false, true)).toBe("attention");
      expect(getProjectStatusDotTone("AWAITING_APPROVAL", "ready")).toBe("attention");
      expect(getProjectStatusDotTone("HALTED_POLICY", "ready")).toBe("attention");
      expect(getProjectStatusDotTone("IDLE", "pending_approval")).toBe("attention");
      expect(getProjectStatusDotTone("IDLE", "ready")).toBe("idle");
    });

    it("renders minimal project rows without repo path, branch, or model summary clutter", async () => {
      const loadChatsSpy = vi.spyOn(useChatsStore.getState(), "load").mockResolvedValue(undefined);
      const selectProjSpy = vi.spyOn(useProjectsStore.getState(), "select").mockResolvedValue(undefined);

      render(<Sidebar />);

      expect(screen.getByTestId("sidebar-new-project-btn")).toBeInTheDocument();
      expect(screen.getByTestId("sidebar-new-chat-btn")).toBeInTheDocument();
      expect(screen.getByTestId("nav-automations-brain")).toBeInTheDocument();

      // No noisy metadata in sidebar
      expect(screen.queryByTestId("sidebar-folder-path")).not.toBeInTheDocument();
      expect(screen.queryByTestId("sidebar-branch")).not.toBeInTheDocument();
      expect(screen.queryByTestId("sidebar-model-summary")).not.toBeInTheDocument();

      // Status dots reflect store state
      expect(screen.getByTestId("project-status-dot-p1")).toHaveAttribute("data-status", "working");
      expect(screen.getByTestId("project-status-dot-p2")).toHaveAttribute("data-status", "idle");

      fireEvent.click(screen.getByRole("button", { name: "Project Beta" }));
      expect(selectProjSpy).toHaveBeenCalledWith("p2");
      await waitFor(() => {
        expect(loadChatsSpy).toHaveBeenCalledWith("p2");
      });
    });

    it("displays nested conversations, renames inline via pencil button, and confirms deletion via modal", async () => {
      const selectChatSpy = vi.spyOn(useChatsStore.getState(), "select").mockResolvedValue(undefined);
      const renameChatSpy = vi
        .spyOn(useChatsStore.getState(), "rename")
        .mockResolvedValue(undefined);
      const removeChatSpy = vi
        .spyOn(useChatsStore.getState(), "remove")
        .mockResolvedValue({ deleted: true });

      render(<Sidebar />);

      expect(screen.getByRole("button", { name: "Main Thread" })).toHaveAttribute(
        "aria-current",
        "true",
      );
      expect(screen.getByRole("button", { name: "Refactors" })).toBeInTheDocument();
      expect(screen.getByTestId("sidebar-self-update-btn")).toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Refactors" }));
      expect(selectChatSpy).toHaveBeenCalledWith("p1", "c2");

      fireEvent.click(screen.getByTestId("rename-chat-c2"));
      const renameInput = screen.getByTestId("rename-chat-input-c2");
      fireEvent.change(renameInput, { target: { value: "Refactors v2" } });
      fireEvent.click(screen.getByTestId("save-rename-chat-c2"));
      await waitFor(() => {
        expect(renameChatSpy).toHaveBeenCalledWith("p1", "c2", "Refactors v2");
      });

      fireEvent.click(screen.getByTestId("delete-chat-c2"));
      expect(removeChatSpy).not.toHaveBeenCalled();
      expect(
        screen.getByText(/Are you sure you want to delete this conversation\?/),
      ).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("confirm-delete-chat-btn"));
      await waitFor(() => {
        expect(removeChatSpy).toHaveBeenCalledWith("p1", "c2");
      });
    });

    it("filters gladron_core out of regular Projects list and shows error badge on self-update nav", () => {
      useProjectsStore.setState((s) => ({
        projects: [
          ...s.projects,
          {
            id: "self-1",
            name: "gladron_core",
            repo_path: "C:/work/gladron_core",
            base_branch: "main",
            created_at: "2026-11-10T00:00:00.000Z",
            onboarding_status: "ready",
            is_existing_codebase: true,
          },
        ],
      }));

      render(<Sidebar unresolvedErrorCount={3} />);

      expect(screen.getByText("Project Alpha")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "gladron_core" })).not.toBeInTheDocument();
      expect(screen.getByTestId("sidebar-self-update-badge")).toHaveTextContent("3");
    });

    it("invokes onNewProject and onOpenSettings from sidebar actions", () => {
      const onNewProject = vi.fn();
      const onOpenSettings = vi.fn();

      render(<Sidebar onNewProject={onNewProject} onOpenSettings={onOpenSettings} />);

      fireEvent.click(screen.getByTestId("sidebar-new-project-btn"));
      expect(onNewProject).toHaveBeenCalledTimes(1);

      fireEvent.click(screen.getByTestId("sidebar-settings-btn"));
      expect(onOpenSettings).toHaveBeenCalledTimes(1);
    });

    it("hides sidebar content cleanly when collapsed", () => {
      render(<Sidebar collapsed />);
      expect(screen.queryByTestId("sidebar-root")).not.toBeInTheDocument();
    });
  });

  describe("Project Header Bar, 5-Stage Progress & Side-by-Side Split Panels", () => {
    it("renders active project name without chat breadcrumb, lights ONLY active stage, and removes Cost", () => {
      render(<App />);

      const breadcrumb = screen.getByTestId("header-breadcrumb");
      expect(breadcrumb).toHaveTextContent("Project Alpha");
      expect(breadcrumb).not.toHaveTextContent("Main Thread");
      expect(screen.queryByTestId("drawer-trigger-cost")).not.toBeInTheDocument();
      expect(screen.queryByTestId("drawer-trigger-logs")).not.toBeInTheDocument();
      expect(screen.getByTestId("bottom-logs-toggle-btn")).toBeInTheDocument();
      expect(screen.getByTestId("bottom-traffic-toggle-btn")).toBeInTheDocument();

      expect(screen.getByTestId("header-stage-1")).toHaveAttribute("data-active", "false");
      expect(screen.getByTestId("header-stage-2")).toHaveAttribute("data-active", "false");
      expect(screen.getByTestId("header-stage-3")).toHaveAttribute("data-active", "true");
      expect(screen.getByTestId("header-stage-4")).toHaveAttribute("data-active", "false");
      expect(screen.getByTestId("header-stage-5")).toHaveAttribute("data-active", "false");
      expect(screen.getByTestId("stage-progress-percent")).toHaveTextContent("50%");
    });

    it("renders pending dot on Plan & Review when awaiting decision or approval", () => {
      useRunStore.setState((s) => ({
        byProject: {
          ...s.byProject,
          p1: {
            ...s.byProject["p1"]!,
            runState: "AWAITING_APPROVAL",
          },
        },
      }));

      render(<App />);
      expect(screen.getByTestId("plan-pending-dot")).toBeInTheDocument();
      expect(screen.getByTestId("header-stage-2")).toHaveAttribute("data-active", "true");
    });

    it("docks right-side split panels beside live chat, collapses sidebar, and toggles bottom Logs & Traffic panel", () => {
      render(<App />);
      expect(screen.getByTestId("layout-sidebar")).toBeInTheDocument();

      fireEvent.click(screen.getByTestId("drawer-trigger-pipeline"));
      expect(screen.getByTestId("right-split-panel-pipeline")).toBeInTheDocument();
      expect(screen.getByText("Pipeline Screen")).toBeInTheDocument();
      expect(screen.getByText("Chat Screen")).toBeInTheDocument();
      expect(screen.queryByTestId("layout-sidebar")).not.toBeInTheDocument();

      fireEvent.click(screen.getByTestId("close-right-split-panel"));
      expect(screen.queryByTestId("right-split-panel-pipeline")).not.toBeInTheDocument();

      fireEvent.click(screen.getByTestId("bottom-logs-toggle-btn"));
      expect(screen.getByTestId("right-split-panel-logs")).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("close-right-split-panel"));
      expect(screen.queryByTestId("right-split-panel-logs")).not.toBeInTheDocument();

      fireEvent.click(screen.getByTestId("bottom-traffic-toggle-btn"));
      expect(screen.getByTestId("bottom-traffic-panel")).toBeInTheDocument();
      expect(screen.getByText("Live Agent Activity Feed")).toBeInTheDocument();
      expect(screen.getByText("API & CLI Traffic Inspector")).toBeInTheDocument();
    });

    it("renders ProjectDrawer with project badge and title", () => {
      const onClose = vi.fn();
      render(
        <ProjectDrawer open projectName="Project Alpha" title="Cost" onClose={onClose}>
          <div>Drawer Body</div>
        </ProjectDrawer>,
      );

      expect(screen.getByText("Project Alpha")).toBeInTheDocument();
      expect(screen.getByText("Cost")).toBeInTheDocument();
      expect(screen.getByText("Drawer Body")).toBeInTheDocument();
    });
  });

  describe("Automations & Brain Workspace", () => {
    it("opens Zero-to-Done Project Builder & Rules Hub view and saves a rule", async () => {
      const { rulesHub: rulesHubApi, builder: builderApi } = await import("../../api/endpoints");
      vi.spyOn(builderApi, "state").mockResolvedValue({
        session_id: "s1",
        step: 1,
        project_id: null,
        project_name: "",
        description: "",
        folder_path: "",
        rules_confirmed: false,
        pacing_mode: "pause_each",
        status: "idle",
        active_prompt_index: null,
        last_completed_index: 0,
        prompts: [],
        inspection: null,
        deep_analysis: null,
        quota: {
          five_hour_remaining_pct: 100,
          weekly_remaining_pct: 100,
          five_hour_used: 0,
          five_hour_limit: 40,
          weekly_used: 0,
          weekly_limit: 250,
          five_hour_threshold_pct: 10,
          weekly_threshold_pct: 20,
          rate_limit_detected: false,
          should_pause: false,
          pause_reason: null,
          live_cli_telemetry: {},
        },
        active_provider: "antigravity_cli",
        active_model: "gemini-4-neon-medium",
        active_tool_id: "antigravity_cli",
        pause_message: null,
        updated_at: "2026-11-22T10:00:00Z",
      });
      vi.spyOn(rulesHubApi, "overview").mockResolvedValue({
        global_path: "global_brain/Rules.md",
        project_id: "p1",
        global_markdown: "# Rules\n- Use pathlib for all filesystem operations",
        project_markdown: "",
        merged_markdown: "# Rules\n- Use pathlib for all filesystem operations",
      });
      const saveRuleSpy = vi.spyOn(rulesHubApi, "formatAndSave").mockResolvedValue({
        target: "global",
        formatted_rule: "- Always run ruff before commit.",
        added: true,
        used_llm: false,
        global_markdown: "# Rules\n- Use pathlib for all filesystem operations\n- Always run ruff before commit.",
        project_markdown: "",
        merged_markdown: "# Rules\n- Use pathlib for all filesystem operations\n- Always run ruff before commit.",
      });
      render(<App />);

      fireEvent.click(screen.getByTestId("nav-automations-brain"));

      const workspace = screen.getByTestId("automations-brain-workspace");
      expect(workspace).toBeInTheDocument();
      expect(screen.queryByTestId("workflow-stage-3")).toBeNull();
      expect(screen.queryByText("Meta-Planning & Rule Assistant")).toBeNull();
      expect(screen.getByTestId("project-builder-panel")).toBeInTheDocument();
      await waitFor(() => {
        expect(screen.getByTestId("global-rules-preview")).toHaveTextContent(
          "Use pathlib for all filesystem operations",
        );
      });

      fireEvent.change(screen.getByTestId("rules-hub-input"), {
        target: { value: "Always run ruff before commit" },
      });
      fireEvent.click(screen.getByTestId("approve-save-rule-btn"));

      await waitFor(() => {
        expect(saveRuleSpy).toHaveBeenCalledWith({
          target: "global",
          raw_text: "Always run ruff before commit",
        });
      });

      fireEvent.click(screen.getByRole("button", { name: "Back to Chat" }));
      expect(screen.queryByTestId("automations-brain-workspace")).not.toBeInTheDocument();
      expect(screen.getByText("Chat Screen")).toBeInTheDocument();
    });
  });

  describe("Minimal TopBar, Toggle & Window Controls", () => {
    it("strictly toggles sidebar collapsed state when top-left button is clicked", () => {
      render(<App />);

      expect(screen.getByTestId("layout-sidebar")).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("sidebar-toggle-btn"));
      expect(screen.queryByTestId("layout-sidebar")).not.toBeInTheDocument();
      fireEvent.click(screen.getByTestId("sidebar-toggle-btn"));
      expect(screen.getByTestId("layout-sidebar")).toBeInTheDocument();
    });

    it("omits model-pill and run buttons from TopBar and logs window control clicks without Tauri", () => {
      clearRecentUiEvents();
      const win = window as unknown as {
        __TAURI_INTERNALS__?: {
          invoke?: (cmd: string, args?: Record<string, unknown>) => unknown;
        };
      };
      delete win.__TAURI_INTERNALS__;

      render(<TopBar sidebarCollapsed={false} onToggleSidebar={vi.fn()} />);

      expect(screen.queryByTestId("model-pill")).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Emergency stop/ })).not.toBeInTheDocument();

      const minBtn = screen.getByTestId("window-minimize");
      const maxBtn = screen.getByTestId("window-maximize");
      const closeBtn = screen.getByTestId("window-close");

      fireEvent.click(minBtn);
      fireEvent.click(maxBtn);
      fireEvent.click(closeBtn);

      const events = getRecentUiEvents().filter((ev) => ev.category === "window.control");
      expect(events).toHaveLength(3);
      expect(events[0]?.detail).toMatchObject({ action: "minimize", available: false });
      expect(events[1]?.detail).toMatchObject({ action: "maximize", available: false });
      expect(events[2]?.detail).toMatchObject({ action: "close", available: false });
    });

    it("invokes Tauri window commands and logs ERROR events if invoke rejects", async () => {
      clearRecentUiEvents();
      const invokeMock = vi
        .fn()
        .mockResolvedValueOnce(undefined)
        .mockResolvedValueOnce(undefined)
        .mockRejectedValueOnce(new Error("permission denied"));

      const win = window as unknown as {
        __TAURI_INTERNALS__?: {
          invoke?: (cmd: string, args?: Record<string, unknown>) => unknown;
        };
      };
      win.__TAURI_INTERNALS__ = { invoke: invokeMock };

      try {
        render(<TopBar sidebarCollapsed={false} onToggleSidebar={vi.fn()} />);

        fireEvent.click(screen.getByTestId("window-minimize"));
        fireEvent.click(screen.getByTestId("window-maximize"));
        fireEvent.click(screen.getByTestId("window-close"));

        expect(invokeMock).toHaveBeenNthCalledWith(1, "plugin:window|minimize", { label: "main" });
        expect(invokeMock).toHaveBeenNthCalledWith(2, "plugin:window|toggle_maximize", {
          label: "main",
        });
        expect(invokeMock).toHaveBeenNthCalledWith(3, "plugin:window|close", { label: "main" });

        await waitFor(() => {
          const errEvent = getRecentUiEvents().find(
            (ev) => ev.category === "window.control" && ev.level === "ERROR",
          );
          expect(errEvent).toBeDefined();
          expect(errEvent?.message).toContain("permission denied");
        });
      } finally {
        delete win.__TAURI_INTERNALS__;
      }
    });
  });

  describe("Layout Geometry, Resizers & Panel Collapse", () => {
    it("keeps workbench containers shrinkable with min-w-0 and min-h-0", () => {
      render(
        <Layout sidebar={<div>Sidebar</div>} topBar={<div>TopBar</div>} panel={<div>Panel</div>}>
          <div>Main</div>
        </Layout>,
      );

      for (const id of [
        "layout-root",
        "layout-workbench-row",
        "layout-sidebar",
        "layout-workbench",
        "layout-content",
        "layout-panel",
      ]) {
        expect(screen.getByTestId(id)).toBeInTheDocument();
      }
      expect(screen.queryByTestId("layout-activity-bar")).not.toBeInTheDocument();
      expect(screen.queryByTestId("layout-statusbar")).not.toBeInTheDocument();

      for (const id of ["layout-workbench-row", "layout-workbench", "layout-content"]) {
        expect(screen.getByTestId(id).className).toContain("min-w-0");
        expect(screen.getByTestId(id).className).toContain("min-h-0");
      }
    });

    it("resizes the sidebar and bottom panel with keyboard arrows within bounds", () => {
      render(
        <Layout sidebar={<div>Sidebar</div>} topBar={<div>TopBar</div>} panel={<div>Panel</div>}>
          <div>Main</div>
        </Layout>,
      );

      const sidebarSeparator = screen.getByRole("separator", { name: "Resize sidebar" });
      expect(sidebarSeparator).toHaveAttribute("aria-valuenow", "264");
      fireEvent.keyDown(sidebarSeparator, { key: "ArrowRight" });
      expect(sidebarSeparator).toHaveAttribute("aria-valuenow", "284");
      fireEvent.keyDown(sidebarSeparator, { key: "ArrowLeft" });
      expect(sidebarSeparator).toHaveAttribute("aria-valuenow", "264");

      const panelSeparator = screen.getByRole("separator", { name: "Resize panel" });
      expect(panelSeparator).toHaveAttribute("aria-valuenow", "200");
      fireEvent.keyDown(panelSeparator, { key: "ArrowUp" });
      expect(panelSeparator).toHaveAttribute("aria-valuenow", "220");
      fireEvent.keyDown(panelSeparator, { key: "ArrowDown" });
      expect(panelSeparator).toHaveAttribute("aria-valuenow", "200");
    });

    it("collapses and restores the bottom panel with Ctrl+J", () => {
      render(
        <Layout sidebar={<div>Sidebar</div>} topBar={<div>TopBar</div>} panel={<div>Panel</div>}>
          <div>Main</div>
        </Layout>,
      );

      expect(screen.getByTestId("layout-panel")).toBeInTheDocument();
      fireEvent.keyDown(window, { key: "j", ctrlKey: true });
      expect(screen.queryByTestId("layout-panel")).not.toBeInTheDocument();
      fireEvent.keyDown(window, { key: "j", ctrlKey: true });
      expect(screen.getByTestId("layout-panel")).toBeInTheDocument();
    });

    it("skip link focuses main content area", () => {
      render(
        <Layout sidebar={<div>Sidebar</div>} topBar={<div>TopBar</div>}>
          <div>Main Content</div>
        </Layout>,
      );

      const skipLink = screen.getByRole("link", { name: "Skip to content" });
      expect(skipLink).toHaveAttribute("href", "#main-content");
    });
  });

  describe("Command Palette Integration", () => {
    it("opens command palette on Ctrl+K and opens Pipeline drawer", () => {
      render(<App />);

      fireEvent.keyDown(window, { key: "k", ctrlKey: true });
      const input = screen.getByPlaceholderText(/Type a command or search/);
      expect(input).toBeInTheDocument();

      fireEvent.change(input, { target: { value: "Pipeline" } });
      fireEvent.click(screen.getByRole("option", { name: /Pipeline/ }));

      expect(screen.getByTestId("right-split-panel-pipeline")).toBeInTheDocument();
      expect(screen.getByText("Pipeline Screen")).toBeInTheDocument();
    });

    it("reflects active chat job in TopBar Working status and triggers pause/emergency-stop controls", async () => {
      const pauseSpy = vi
        .spyOn(endpoints.control, "pause")
        .mockResolvedValue({ ok: true, state: "IDLE", message: "Paused" });
      const stopSpy = vi
        .spyOn(endpoints.control, "emergencyStop")
        .mockResolvedValue({ ok: true, state: "IDLE", message: "Stopped" });
      const cancelActiveSpy = vi
        .spyOn(useChatsStore.getState(), "cancelActive")
        .mockResolvedValue(undefined);

      // Select idle project p2 but mark its chat sending=true
      useProjectsStore.setState({ activeProjectId: "p2" });
      useChatsStore.setState((s) => ({
        byProject: {
          ...s.byProject,
          p2: {
            sessions: [
              {
                id: "c3",
                title: "Active Job",
                provider: "antigravity",
                model: "gemini-3.8-flash-high",
                created_at: "2026-11-15T10:00:00Z",
                updated_at: "2026-11-15T10:00:00Z",
                active_job: true,
              },
            ],
            activeId: "c3",
            messages: { c3: [] },
            hasMore: { c3: false },
            sending: true,
            sendStartedAtByChatId: {},
            error: null,
          },
        },
      }));

      render(<App />);

      expect(screen.getByTestId("project-status-dot-p2")).toHaveAttribute("data-status", "working");
      const topStatus = screen.getByTestId("topbar-status-indicator");
      expect(topStatus).toHaveAttribute("data-status", "working");
      expect(topStatus).toHaveTextContent("Working");

      fireEvent.click(screen.getByTestId("topbar-pause-btn"));
      await waitFor(() => {
        expect(pauseSpy).toHaveBeenCalledWith("p2");
      });
      expect(cancelActiveSpy).toHaveBeenCalledWith("p2");

      fireEvent.click(screen.getByTestId("topbar-emergency-stop-btn"));
      await waitFor(() => {
        expect(stopSpy).toHaveBeenCalledWith("p2");
      });
    });

    it("auto-targets first project from sidebar New Conversation when activeProjectId is null", async () => {
      useProjectsStore.setState({ activeProjectId: null });
      const selectProjSpy = vi.spyOn(useProjectsStore.getState(), "select").mockResolvedValue(undefined);
      const createChatSpy = vi.spyOn(useChatsStore.getState(), "create").mockResolvedValue({
        id: "c-new",
        title: "New chat",
        provider: null,
        model: null,
        created_at: "2026-11-15T10:00:00Z",
        updated_at: "2026-11-15T10:00:00Z",
      });
      const selectChatSpy = vi.spyOn(useChatsStore.getState(), "select").mockResolvedValue(undefined);
      const onSelectWorkspaceView = vi.fn();

      render(<Sidebar onSelectWorkspaceView={onSelectWorkspaceView} />);

      const newChatBtn = screen.getByTestId("sidebar-new-chat-btn");
      expect(newChatBtn).toBeEnabled();
      fireEvent.click(newChatBtn);

      await waitFor(() => {
        expect(selectProjSpy).toHaveBeenCalledWith("p1");
        expect(createChatSpy).toHaveBeenCalledWith("p1");
        expect(selectChatSpy).toHaveBeenCalledWith("p1", "c-new");
        expect(onSelectWorkspaceView).toHaveBeenCalledWith("chat");
      });
    });

    it("opens compact New Project modal without losing workspace and refreshes docked right split panel data on open", async () => {
      render(<App />);

      // Clicking + New Project keeps activeProjectId intact and opens New Project modal
      fireEvent.click(screen.getByTestId("sidebar-new-project-btn"));
      expect(useProjectsStore.getState().activeProjectId).toBe("p1");
      expect(screen.getByTestId("project-hub")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Close dialog" }));
      await waitFor(() => {
        expect(screen.queryByTestId("project-hub")).not.toBeInTheDocument();
      });

      // Opening docked panels triggers store refresh without overlay backdrop
      fireEvent.click(screen.getByTestId("drawer-trigger-pipeline"));
      expect(useRunStore.getState().loadState).toHaveBeenCalledWith("p1");
      expect(usePlanningStore.getState().loadPlan).toHaveBeenCalledWith("p1");
      expect(screen.getByTestId("right-split-panel-pipeline")).toBeInTheDocument();
      expect(screen.queryByTestId("project-drawer-backdrop")).not.toBeInTheDocument();

      fireEvent.click(screen.getByTestId("drawer-trigger-brain"));
      expect(useMemoryStore.getState().loadRules).toHaveBeenCalledWith("p1");
      expect(useMemoryStore.getState().loadFile).toHaveBeenCalledWith("p1", ".gladron_brain/Rules.md");
      expect(screen.getByTestId("right-split-panel-brain")).toBeInTheDocument();
      expect(screen.queryByTestId("drawer-trigger-cost")).not.toBeInTheDocument();
    });
  });
});
