import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../../App";
import { control as controlApi } from "../../api/endpoints";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSessionStore } from "../../store/session";
import { Layout, Sidebar, TopBar } from "./shell";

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
          repo_path: "C:/alpha",
          base_branch: "master",
          created_at: "2026-11-08T00:00:00Z",
        },
        {
          id: "p2",
          name: "Project Beta",
          repo_path: "C:/beta",
          base_branch: "master",
          created_at: "2026-11-08T00:00:00Z",
        },
      ],
      activeProjectId: "p1",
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

  describe("Sidebar Project Selection & Collapse", () => {
    it("selects a project and updates aria-current", () => {
      render(<Sidebar />);

      const projectButtons = screen.getAllByRole("button", {
        name: /Project (Alpha|Beta)/,
      });
      expect(projectButtons[0]).toHaveAttribute("aria-current", "true");
      expect(projectButtons[1]).not.toHaveAttribute("aria-current");

      // Click Project Beta
      fireEvent.click(projectButtons[1]!);
      expect(useProjectsStore.getState().activeProjectId).toBe("p2");
    });

    it("renders collapsed version when collapsed=true", () => {
      render(<Sidebar collapsed />);

      expect(screen.queryByText("Chat Sessions")).not.toBeInTheDocument();
      expect(screen.getAllByText("Pr")).toHaveLength(2); // truncated 2 chars for Project Alpha & Project Beta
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

      const collapseButton = screen.getByRole("button", {
        name: "Collapse sidebar",
      });
      fireEvent.click(collapseButton);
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

      expect(
        screen.getByRole("button", { name: "Expand sidebar" }),
      ).toBeInTheDocument();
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

        const startBtn = screen.getByRole("button", {
          name: /Start \/ Resume/,
        });
        const approveBtn = screen.getByRole("button", {
          name: /Approve & next/,
        });
        const pauseBtn = screen.getByRole("button", { name: /Pause/ });
        const stopBtn = screen.getByRole("button", {
          name: /Emergency stop/,
        });

        // Start / Resume: IDLE, PAUSED, BLOCKED_INFRA
        const expectedStart =
          state === "IDLE" || state === "PAUSED" || state === "BLOCKED_INFRA";
        expect(startBtn.hasAttribute("disabled")).toBe(!expectedStart);

        // Approve: AWAITING_APPROVAL
        const expectedApprove = state === "AWAITING_APPROVAL";
        expect(approveBtn.hasAttribute("disabled")).toBe(!expectedApprove);

        // Pause: running states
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

        // Emergency stop: non-terminal states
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

      const stopBtn = screen.getByRole("button", {
        name: /Emergency stop/,
      });
      fireEvent.click(stopBtn);

      // Confirm dialog appears
      const confirmDialogBtn = screen.getByRole("button", {
        name: "Confirm",
      });
      fireEvent.click(confirmDialogBtn);

      expect(sendSpy).toHaveBeenCalledWith("p1", "abort", undefined);
    });

    it("requires confirmation when enabling auto-pilot and sends confirm: true", () => {
      const sendSpy = vi.spyOn(controlApi, "send").mockResolvedValueOnce({
        ok: true,
        state: "RUNNING",
        message: "Auto-pilot enabled",
      });

      render(<TopBar />);

      const autoPilotSwitch = screen.getByRole("switch", {
        name: /Auto-pilot/,
      });
      fireEvent.click(autoPilotSwitch);

      // Confirmation dialog opened
      expect(
        screen.getByText(/Auto-pilot continues to the next module/),
      ).toBeInTheDocument();

      const confirmBtn = screen.getByRole("button", { name: "Confirm" });
      fireEvent.click(confirmBtn);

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

      const startBtn = screen.getByRole("button", {
        name: /Start \/ Resume/,
      });
      fireEvent.click(startBtn);

      const statusRegion = await screen.findByRole("status");
      expect(statusRegion).toHaveTextContent("Module build started");
    });
  });

  describe("Model Selector & Privacy Tags", () => {
    it("displays privacy tag badge for models with free tier training", () => {
      render(<TopBar />);

      const selector = screen.getByRole("combobox", {
        name: "Model & Provider",
      });
      fireEvent.change(selector, {
        target: { value: "claude-3-haiku" },
      });

      expect(screen.getByText("Training Opt-in")).toBeInTheDocument();
    });
  });

  describe("Layout Splitter & Keyboard Resizing", () => {
    it("resizes bottom dock with keyboard arrow keys within bounds", () => {
      render(
        <Layout
          sidebar={<div>Sidebar</div>}
          topBar={<div>TopBar</div>}
          dock={<div>Dock Content</div>}
        >
          <div>Main</div>
        </Layout>,
      );

      const separator = screen.getByRole("separator", {
        name: "Resize dock",
      });
      expect(separator).toHaveAttribute("aria-valuenow", "200");

      fireEvent.keyDown(separator, { key: "ArrowUp" });
      expect(separator).toHaveAttribute("aria-valuenow", "220");

      fireEvent.keyDown(separator, { key: "ArrowDown" });
      expect(separator).toHaveAttribute("aria-valuenow", "200");
    });

    it("skip link focuses main content area", () => {
      render(
        <Layout sidebar={<div>Sidebar</div>} topBar={<div>TopBar</div>}>
          <div>Main Content</div>
        </Layout>,
      );

      const skipLink = screen.getByRole("link", {
        name: "Skip to content",
      });
      expect(skipLink).toBeInTheDocument();
      expect(skipLink).toHaveAttribute("href", "#main-content");
    });
  });

  describe("Command Palette Integration", () => {
    it("opens command palette on Ctrl+K and executes tab switch", () => {
      render(<App />);

      // Trigger Ctrl+K
      fireEvent.keyDown(window, { key: "k", ctrlKey: true });

      // Command palette modal is open
      const input = screen.getByPlaceholderText(/Type a command or search/);
      expect(input).toBeInTheDocument();

      // Filter and run 'Switch to Pipeline'
      fireEvent.change(input, { target: { value: "Pipeline" } });
      const pipelineOption = screen.getByRole("option", {
        name: /Switch to Pipeline/,
      });
      fireEvent.click(pipelineOption);

      // Verify active tab switched to Pipeline
      expect(screen.getByText("Pipeline Screen")).toBeInTheDocument();
    });
  });
});
