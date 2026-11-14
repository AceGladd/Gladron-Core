import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState, type ReactElement } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../../App";
import { control as controlApi } from "../../api/endpoints";
import { clearRecentUiEvents, getRecentUiEvents } from "../../api/uiLogger";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSessionStore } from "../../store/session";
import { useSettingsStore } from "../../store/settings";
import {
  ActivityBar,
  Layout,
  Sidebar,
  StatusBar,
  TopBar,
  type ActivityView,
} from "./shell";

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

function ActivityHarness({
  onOpenSettings,
}: {
  onOpenSettings?: () => void;
}): ReactElement {
  const [view, setView] = useState<ActivityView>("chat");
  return (
    <ActivityBar activeView={view} onSelect={setView} onOpenSettings={onOpenSettings} />
  );
}

describe("Application Shell & Navigation", () => {
  beforeEach(() => {
    useSessionStore.setState({
      status: "ready",
      wsStatus: "open",
      lastSeq: 0,
      error: null,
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

    useRunStore.setState({
      byProject: {
        p1: {
          runState: "IDLE",
          runVersion: 1,
          currentModuleId: "mod-1",
          autoPilot: false,
          pause: null,
          modules: [
            {
              id: "mod-1",
              order_index: 1,
              title: "Module Alpha One",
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

    useSettingsStore.setState({
      routesByProject: {
        p1: {
          chat: {
            provider: "anthropic",
            model: "claude-sonnet-4-5",
            fallback_provider: "openai",
            fallback_model: "gpt-4o-mini",
          },
        },
      },
      routes: {
        chat: {
          provider: "anthropic",
          model: "claude-sonnet-4-5",
          fallback_provider: "openai",
          fallback_model: "gpt-4o-mini",
        },
      },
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

    it("renders main Layout when status is ready", () => {
      useSessionStore.setState({ status: "ready" });
      render(<App />);

      expect(screen.getByRole("main")).toBeInTheDocument();
      expect(screen.getByText("Chat Screen")).toBeInTheDocument();
    });
  });

  describe("Activity Bar Navigation", () => {
    it("marks the active view and navigates on click", () => {
      render(<ActivityHarness />);

      expect(screen.getByRole("button", { name: "Chat" })).toHaveAttribute(
        "aria-current",
        "page",
      );
      expect(screen.getByRole("button", { name: "Pipeline" })).not.toHaveAttribute(
        "aria-current",
      );

      fireEvent.click(screen.getByRole("button", { name: "Pipeline" }));

      expect(screen.getByRole("button", { name: "Pipeline" })).toHaveAttribute(
        "aria-current",
        "page",
      );
      expect(screen.getByRole("button", { name: "Chat" })).not.toHaveAttribute(
        "aria-current",
      );
    });

    it("renders all views, moves focus with arrow keys, and opens settings", () => {
      const onOpenSettings = vi.fn();
      render(<ActivityHarness onOpenSettings={onOpenSettings} />);

      for (const label of [
        "Explorer",
        "Chat",
        "Pipeline",
        "Brain",
        "Code map",
        "Radar",
        "Cost",
        "Settings",
      ]) {
        expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
      }

      const chatButton = screen.getByRole("button", { name: "Chat" });
      const pipelineButton = screen.getByRole("button", { name: "Pipeline" });
      chatButton.focus();
      fireEvent.keyDown(chatButton, { key: "ArrowDown" });
      expect(pipelineButton).toHaveFocus();
      fireEvent.keyDown(pipelineButton, { key: "ArrowUp" });
      expect(chatButton).toHaveFocus();

      fireEvent.click(screen.getByRole("button", { name: "Settings" }));
      expect(onOpenSettings).toHaveBeenCalledTimes(1);
    });
  });

  describe("Sidebar Project Selection & Explorer", () => {
    it("selects a project and updates aria-current", () => {
      render(<Sidebar />);

      const projectButtons = screen.getAllByRole("button", {
        name: /Project (Alpha|Beta)/,
      });
      expect(projectButtons[0]).toHaveAttribute("aria-current", "true");
      expect(projectButtons[1]).not.toHaveAttribute("aria-current");

      fireEvent.click(projectButtons[1]!);
      expect(useProjectsStore.getState().activeProjectId).toBe("p2");
    });

    it("shows folder, branch, model summary, and the needs-approval badge", () => {
      const onOpenSettings = vi.fn();
      render(<Sidebar onOpenSettings={onOpenSettings} />);

      expect(screen.getByText("Needs approval")).toBeInTheDocument();
      expect(screen.getByTestId("sidebar-folder-path")).toHaveTextContent(
        "C:/work/alpha",
      );
      expect(screen.getByTestId("sidebar-folder-path")).toHaveAttribute(
        "title",
        "C:/work/alpha",
      );
      expect(screen.getByTestId("sidebar-branch")).toHaveTextContent("master");
      expect(screen.getByTestId("sidebar-model-summary")).toHaveTextContent(
        "claude-sonnet-4-5 +gpt-4o-mini",
      );

      fireEvent.click(screen.getByRole("button", { name: /Configure models/ }));
      expect(onOpenSettings).toHaveBeenCalledWith("models");
    });

    it("opens the ProjectHub instead of the legacy wizard from New project", () => {
      render(<Sidebar />);

      expect(screen.queryByText("Create New Project")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "New project" }));
      expect(useProjectsStore.getState().activeProjectId).toBeNull();
    });

    it("renders collapsed initials and never renders an in-memory chat list", () => {
      render(<Sidebar collapsed />);

      expect(screen.getAllByText("Pr")).toHaveLength(2);
      expect(screen.queryByText("Chat Sessions")).not.toBeInTheDocument();
      expect(screen.queryByText(/sessions are not persisted yet/)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /New chat session/ })).not.toBeInTheDocument();
    });

    it("toggles sidebar collapsed state in Layout", () => {
      let collapsed = false;
      const toggle = (): void => {
        collapsed = !collapsed;
      };

      const { rerender } = render(
        <Layout
          sidebar={<Sidebar collapsed={collapsed} />}
          topBar={<div>TopBar</div>}
          sidebarCollapsed={collapsed}
          onToggleSidebar={toggle}
        >
          <div>Main</div>
        </Layout>,
      );

      fireEvent.click(screen.getByRole("button", { name: "Collapse sidebar" }));
      expect(collapsed).toBe(true);

      rerender(
        <Layout
          sidebar={<Sidebar collapsed={collapsed} />}
          topBar={<div>TopBar</div>}
          sidebarCollapsed={collapsed}
          onToggleSidebar={toggle}
        >
          <div>Main</div>
        </Layout>,
      );

      expect(screen.getByRole("button", { name: "Expand sidebar" })).toBeInTheDocument();
    });
  });

  describe("TopBar Action Buttons Matrix for ALL 16 Run States", () => {
    const ALL_16_STATES = [
      "IDLE",
      "INCEPTION",
      "AWAITING_DECISION",
      "PREPARING",
      "DISPATCHED",
      "WORKING",
      "VERIFYING",
      "DIAGNOSING",
      "AWAITING_APPROVAL",
      "PAUSED",
      "BLOCKED_INFRA",
      "HALTED_MAX_ATTEMPTS",
      "HALTED_STALLED",
      "HALTED_POLICY",
      "COMPLETED",
      "ABORTED",
    ] as const;

    it.each(ALL_16_STATES)(
      "correctly enables/disables buttons for state %s",
      (state) => {
        useRunStore.setState({
          byProject: {
            p1: {
              runState: state,
              runVersion: 1,
              currentModuleId: "mod-1",
              autoPilot: false,
              pause: null,
              modules: [],
              attempts: {},
              lastEventSeq: 0,
              pendingDecisions: [],
            },
          },
        });

        render(<TopBar />);

        const startBtn = screen.getByRole("button", { name: /Start \/ Resume/ });
        const approveBtn = screen.getByRole("button", { name: /Approve & next/ });
        const pauseBtn = screen.getByRole("button", { name: /Pause/ });
        const stopBtn = screen.getByRole("button", { name: /Emergency stop/ });

        const expectedStart =
          state === "IDLE" || state === "PAUSED" || state === "BLOCKED_INFRA";
        expect(startBtn.hasAttribute("disabled")).toBe(!expectedStart);

        const expectedApprove = state === "AWAITING_APPROVAL";
        expect(approveBtn.hasAttribute("disabled")).toBe(!expectedApprove);

        const runningStates = [
          "INCEPTION",
          "PREPARING",
          "DISPATCHED",
          "WORKING",
          "VERIFYING",
          "DIAGNOSING",
        ];
        const expectedPause = runningStates.includes(state);
        expect(pauseBtn.hasAttribute("disabled")).toBe(!expectedPause);

        const expectedStop = state !== "COMPLETED" && state !== "ABORTED";
        expect(stopBtn.hasAttribute("disabled")).toBe(!expectedStop);
      },
    );

    it("triggers emergency stop confirmation dialog and sends abort", () => {
      useRunStore.setState({
        byProject: {
          p1: {
            runState: "WORKING",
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
      });

      const sendSpy = vi.spyOn(controlApi, "send").mockResolvedValueOnce({
        ok: true,
        state: "ABORTED",
        message: "Run aborted by user emergency stop",
      });

      render(<TopBar />);

      fireEvent.click(screen.getByRole("button", { name: /Emergency stop/ }));
      fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

      expect(sendSpy).toHaveBeenCalledWith("p1", "abort", undefined);
    });

    it("requires confirmation when enabling auto-pilot and sends confirm: true", () => {
      const sendSpy = vi.spyOn(controlApi, "send").mockResolvedValueOnce({
        ok: true,
        state: "RUNNING",
        message: "Auto-pilot enabled",
      });

      render(<TopBar />);

      fireEvent.click(screen.getByRole("switch", { name: /Auto-pilot/ }));
      expect(
        screen.getByText(/Auto-pilot continues to the next module/),
      ).toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

      expect(sendSpy).toHaveBeenCalledWith("p1", "toggle_auto_pilot", {
        enabled: true,
        confirm: true,
      });
    });

    it("shows toast notification on command completion", async () => {
      vi.spyOn(controlApi, "send").mockResolvedValueOnce({
        ok: true,
        state: "RUNNING",
        message: "Module build started",
      });

      render(<TopBar />);

      fireEvent.click(screen.getByRole("button", { name: /Start \/ Resume/ }));

      const statusRegion = await screen.findByRole("status");
      expect(statusRegion).toHaveTextContent("Module build started");
    });
  });

  describe("Model Pill (no selector)", () => {
    it("renders a read-only model pill with the fallback and no model select", () => {
      const onOpenSettings = vi.fn();
      render(<TopBar onOpenSettings={onOpenSettings} />);

      expect(screen.queryByRole("combobox")).not.toBeInTheDocument();

      const pill = screen.getByTestId("model-pill");
      expect(pill).toHaveTextContent("claude-sonnet-4-5 +gpt-4o-mini");
      expect(pill).toHaveAttribute("aria-label", "Configure models");

      fireEvent.click(pill);
      expect(onOpenSettings).toHaveBeenCalledWith("models");
    });
  });

  describe("Status Bar", () => {
    it("shows project, branch, run state, models, local backend and remote LLM provider", () => {
      render(<StatusBar />);

      expect(screen.getByTestId("status-project")).toHaveTextContent("Project Alpha");
      expect(screen.getByTestId("status-branch")).toHaveTextContent("master");
      expect(screen.getByTestId("status-run-state")).toHaveTextContent("IDLE");
      expect(screen.getByTestId("status-model")).toHaveTextContent(
        "claude-sonnet-4-5 +gpt-4o-mini",
      );
      expect(screen.getByTestId("status-local")).toHaveTextContent("Local backend");
      expect(screen.getByTestId("status-remote")).toHaveTextContent(
        "Remote LLM: anthropic",
      );
      expect(screen.getByTestId("status-connection")).toHaveTextContent(
        "Backend: Connected",
      );
    });
  });

  describe("Layout Geometry, Resizers & Panel Collapse", () => {
    it("keeps workbench containers shrinkable with min-w-0 and min-h-0", () => {
      render(
        <Layout
          activityBar={<div>Activity</div>}
          sidebar={<div>Sidebar</div>}
          topBar={<div>TopBar</div>}
          panel={<div>Panel content</div>}
          statusBar={<div>Status</div>}
        >
          <div>Main</div>
        </Layout>,
      );

      const ids = [
        "layout-root",
        "layout-workbench-row",
        "layout-activity-bar",
        "layout-sidebar",
        "layout-workbench",
        "layout-content",
        "layout-panel",
        "layout-statusbar",
      ];
      for (const id of ids) {
        expect(screen.getByTestId(id)).toBeInTheDocument();
      }

      for (const id of ["layout-workbench-row", "layout-workbench", "layout-content"]) {
        expect(screen.getByTestId(id).className).toContain("min-w-0");
        expect(screen.getByTestId(id).className).toContain("min-h-0");
      }
      expect(screen.getByTestId("layout-panel").className).toContain("min-h-0");
      expect(screen.getByTestId("layout-sidebar").className).toContain("min-h-0");
    });

    it("resizes the sidebar and bottom panel with keyboard arrows within bounds", () => {
      render(
        <Layout sidebar={<div>Sidebar</div>} topBar={<div>TopBar</div>} panel={<div>Panel</div>}>
          <div>Main</div>
        </Layout>,
      );

      const sidebarSeparator = screen.getByRole("separator", {
        name: "Resize sidebar",
      });
      expect(sidebarSeparator).toHaveAttribute("aria-valuenow", "264");
      fireEvent.keyDown(sidebarSeparator, { key: "ArrowRight" });
      expect(sidebarSeparator).toHaveAttribute("aria-valuenow", "284");
      fireEvent.keyDown(sidebarSeparator, { key: "ArrowLeft" });
      expect(sidebarSeparator).toHaveAttribute("aria-valuenow", "264");

      const panelSeparator = screen.getByRole("separator", {
        name: "Resize panel",
      });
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
      expect(skipLink).toBeInTheDocument();
      expect(skipLink).toHaveAttribute("href", "#main-content");
    });
  });

  describe("Command Palette Integration", () => {
    it("opens command palette on Ctrl+K and executes tab switch", () => {
      render(<App />);

      fireEvent.keyDown(window, { key: "k", ctrlKey: true });

      const input = screen.getByPlaceholderText(/Type a command or search/);
      expect(input).toBeInTheDocument();

      fireEvent.change(input, { target: { value: "Pipeline" } });
      const pipelineOption = screen.getByRole("option", {
        name: /Switch to Pipeline/,
      });
      fireEvent.click(pipelineOption);

      expect(screen.getByText("Pipeline Screen")).toBeInTheDocument();
    });
  });

  describe("TopBar Window Controls & Antigravity Titlebar", () => {
    it("renders window controls with Emergency stop unclipped and logs UI events when Tauri bridge is absent", () => {
      clearRecentUiEvents();
      const win = window as unknown as {
        __TAURI_INTERNALS__?: {
          invoke?: (cmd: string, args?: Record<string, unknown>) => unknown;
        };
      };
      delete win.__TAURI_INTERNALS__;

      render(<TopBar />);

      const stopBtn = screen.getByRole("button", { name: /Emergency stop/ });
      expect(stopBtn).toBeInTheDocument();
      expect(stopBtn.className).toContain("agy-titlebar-nodrag");
      expect(stopBtn.className).toContain("whitespace-nowrap");

      expect(screen.getByTestId("window-controls")).toBeInTheDocument();
      const minBtn = screen.getByTestId("window-minimize");
      const maxBtn = screen.getByTestId("window-maximize");
      const closeBtn = screen.getByTestId("window-close");

      expect(minBtn).toHaveAttribute("aria-label", "Minimize window");
      expect(maxBtn).toHaveAttribute("aria-label", "Maximize window");
      expect(closeBtn).toHaveAttribute("aria-label", "Close window");

      fireEvent.click(minBtn);
      fireEvent.click(maxBtn);
      fireEvent.click(closeBtn);

      const events = getRecentUiEvents().filter((ev) => ev.category === "window.control");
      expect(events).toHaveLength(3);
      expect(events[0]?.detail).toMatchObject({
        action: "minimize",
        command: "plugin:window|minimize",
        available: false,
      });
      expect(events[1]?.detail).toMatchObject({
        action: "maximize",
        command: "plugin:window|toggle_maximize",
        available: false,
      });
      expect(events[2]?.detail).toMatchObject({
        action: "close",
        command: "plugin:window|close",
        available: false,
      });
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
        render(<TopBar />);

        fireEvent.click(screen.getByTestId("window-minimize"));
        fireEvent.click(screen.getByTestId("window-maximize"));
        fireEvent.click(screen.getByTestId("window-close"));

        expect(invokeMock).toHaveBeenNthCalledWith(1, "plugin:window|minimize", {
          label: "main",
        });
        expect(invokeMock).toHaveBeenNthCalledWith(
          2,
          "plugin:window|toggle_maximize",
          { label: "main" },
        );
        expect(invokeMock).toHaveBeenNthCalledWith(3, "plugin:window|close", {
          label: "main",
        });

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
});

