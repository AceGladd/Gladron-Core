import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  chats as chatsApi,
  control as controlApi,
  planning as planningApi,
  workers as workersApi,
} from "../../api/endpoints";
import type { CatalogResponse, ChatMessage, ChatSession } from "../../api/types";
import { clearRecentUiEvents, getRecentUiEvents } from "../../api/uiLogger";
import { useChatsStore } from "../../store/chats";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import { ChatPane, playAgentDoneSound } from "./ChatPane";
import { ChatWorkspace, formatBaseModelLabel, parseModelVariant } from "./ChatWorkspace";
import { PlanReview } from "./PlanReview";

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

function chatSession(id: string, title: string): ChatSession {
  return {
    id,
    title,
    provider: null,
    model: null,
    created_at: "2026-11-10T00:00:00.000Z",
    updated_at: "2026-11-10T00:00:00.000Z",
  };
}

function chatMessage(
  id: string,
  role: ChatMessage["role"],
  content: string,
  overrides: Partial<ChatMessage> = {},
): ChatMessage {
  return {
    id,
    role,
    content,
    provider: role === "assistant" ? "anthropic" : null,
    model: role === "assistant" ? "claude-sonnet-4-5" : null,
    used_fallback: false,
    tokens_in: 0,
    tokens_out: 0,
    created_at: "2026-11-10T12:00:00.000Z",
    ...overrides,
  };
}

function mockConversations(): void {
  vi.spyOn(chatsApi, "list").mockImplementation((pid: string) =>
    Promise.resolve(
      pid === "p1"
        ? [chatSession("c1", "Alpha chat"), chatSession("c2", "Alpha second")]
        : [chatSession("c3", "Beta chat"), chatSession("c4", "Beta second")],
    ),
  );
  vi.spyOn(chatsApi, "messages").mockImplementation((_pid: string, chatId: string) =>
    Promise.resolve(
      chatId === "c1"
        ? [chatMessage("m1", "user", "hello from alpha")]
        : chatId === "c3"
          ? [chatMessage("m3", "user", "hello from beta")]
          : chatId === "c4"
            ? [chatMessage("m4", "user", "hello from beta second")]
            : [],
    ),
  );
}

function openInceptionDrawer(): void {
  fireEvent.click(screen.getByTestId("composer-attach-spec-btn"));
}

afterEach(() => {
  cleanup();
  clearRecentUiEvents();
  vi.restoreAllMocks();
});

describe("ChatPane (full-width workspace, approval, and unified Plan & Review drawer)", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      projects: [
        {
          id: "p1",
          name: "Project 1",
          repo_path: "C:/p1",
          base_branch: "master",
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
    useChatsStore.setState({ byProject: {} });
    usePlanningStore.setState({
      inception: null,
      plan: null,
      arrs: [],
      draftModules: {},
      loading: false,
      error: null,
    });
    useRunStore.setState({
      byProject: {
        p1: {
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
    vi.spyOn(chatsApi, "list").mockResolvedValue([]);
    vi.spyOn(chatsApi, "messages").mockResolvedValue([]);
  });

  describe("Report Upload Size and Type Limits", () => {
    it("rejects files exceeding 2 MB with an error message", () => {
      render(<ChatPane projectId="p1" />);
      openInceptionDrawer();

      const fileInput = document.getElementById("report-file-input") as HTMLInputElement;
      const hugeFile = new File([new ArrayBuffer(3 * 1024 * 1024)], "large_spec.md", {
        type: "text/markdown",
      });

      fireEvent.change(fileInput, { target: { files: [hugeFile] } });

      expect(screen.getByText("File exceeds 2 MB limit")).toBeInTheDocument();
      expect(screen.getByLabelText("Report specification")).toHaveValue("");
    });

    it("rejects non-markdown/non-text file extensions with an error message", () => {
      render(<ChatPane projectId="p1" />);
      openInceptionDrawer();

      const fileInput = document.getElementById("report-file-input") as HTMLInputElement;
      const invalidFile = new File(["binary data"], "document.pdf", {
        type: "application/pdf",
      });

      fireEvent.change(fileInput, { target: { files: [invalidFile] } });

      expect(screen.getByText("Only .md and .txt files are accepted")).toBeInTheDocument();
      expect(screen.getByLabelText("Report specification")).toHaveValue("");
    });

    it("reads valid .md file under 2 MB using FileReader and populates textarea", async () => {
      render(<ChatPane projectId="p1" />);
      openInceptionDrawer();

      const fileInput = document.getElementById("report-file-input") as HTMLInputElement;
      const validContent = "# Feature Specifications\nBuild authentication module";
      const validFile = new File([validContent], "spec.md", {
        type: "text/markdown",
      });

      fireEvent.change(fileInput, { target: { files: [validFile] } });

      await waitFor(() => {
        expect(screen.getByLabelText("Report specification")).toHaveValue(validContent);
      });
      expect(screen.queryByText("File exceeds 2 MB limit")).not.toBeInTheDocument();
    });
  });

  describe("Inception and Decompose Endpoints", () => {
    it("calls startInception with report spec when Start Inception is clicked", async () => {
      const playSpy = vi
        .spyOn(window.HTMLMediaElement.prototype, "play")
        .mockResolvedValueOnce(undefined);
      const startSpy = vi
        .spyOn(usePlanningStore.getState(), "startInception")
        .mockResolvedValueOnce();

      render(<ChatPane projectId="p1" />);
      openInceptionDrawer();

      const textarea = screen.getByLabelText("Report specification");
      fireEvent.change(textarea, { target: { value: "Build e-commerce cart" } });

      fireEvent.click(screen.getByRole("button", { name: "Start inception" }));

      await waitFor(() => {
        expect(startSpy).toHaveBeenCalledWith("p1", { spec: "Build e-commerce cart" });
      });

      expect(screen.getByText(/Inception initiated for report spec/)).toBeInTheDocument();
      expect(playSpy).toHaveBeenCalledTimes(1);
    });

    it("calls decompose when Decompose button is clicked", async () => {
      const playSpy = vi
        .spyOn(window.HTMLMediaElement.prototype, "play")
        .mockResolvedValueOnce(undefined);
      const decomposeSpy = vi
        .spyOn(usePlanningStore.getState(), "decompose")
        .mockResolvedValueOnce();

      render(<ChatPane projectId="p1" />);
      openInceptionDrawer();

      fireEvent.click(screen.getByRole("button", { name: "Decompose" }));

      await waitFor(() => {
        expect(decomposeSpy).toHaveBeenCalledWith("p1");
      });

      await waitFor(() => {
        expect(screen.getByText(/Decomposition executed/)).toBeInTheDocument();
      });
      expect(playSpy).toHaveBeenCalledTimes(1);
    });

    it("surfaces dismissible error alert and logs ui event when startInception rejects", async () => {
      clearRecentUiEvents();
      vi.spyOn(usePlanningStore.getState(), "startInception").mockRejectedValueOnce(
        new Error("Backend validation failed"),
      );

      render(<ChatPane projectId="p1" />);
      openInceptionDrawer();

      fireEvent.change(screen.getByLabelText("Report specification"), {
        target: { value: "Invalid spec payload" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Start inception" }));

      const alert = await screen.findByTestId("chat-action-error");
      expect(alert).toHaveAttribute("role", "alert");
      expect(alert).toHaveTextContent("Backend validation failed");
      expect(
        getRecentUiEvents().some(
          (ev) =>
            ev.category === "chat.error" &&
            ev.level === "ERROR" &&
            ev.component === "ChatPane" &&
            ev.message === "Backend validation failed",
        ),
      ).toBe(true);

      fireEvent.click(screen.getByRole("button", { name: "Dismiss chat error" }));
      expect(screen.queryByTestId("chat-action-error")).not.toBeInTheDocument();
    });

    it("surfaces dismissible error alert when decompose rejects and retains banner if drawer closes", async () => {
      clearRecentUiEvents();
      vi.spyOn(usePlanningStore.getState(), "decompose").mockRejectedValueOnce(
        new Error("Backend validation failed"),
      );

      render(<ChatPane projectId="p1" />);
      openInceptionDrawer();

      fireEvent.click(screen.getByRole("button", { name: "Decompose" }));

      const alert = await screen.findByTestId("chat-action-error");
      expect(alert).toHaveTextContent("Backend validation failed");

      fireEvent.click(screen.getByTestId("project-drawer-close"));
      expect(screen.queryByTestId("plan-review-drawer")).not.toBeInTheDocument();
      expect(screen.getByTestId("chat-action-error")).toHaveTextContent("Backend validation failed");

      fireEvent.click(screen.getByRole("button", { name: "Dismiss chat error" }));
      expect(screen.queryByTestId("chat-action-error")).not.toBeInTheDocument();
    });
  });

  describe("Correction to Proposal / Rule Flows", () => {
    it("surfaces dismissible error alert when sending correction fails", async () => {
      clearRecentUiEvents();
      const rejectCorrection = vi.fn().mockRejectedValueOnce(new Error("Correction save rejected"));

      render(<ChatPane projectId="p1" onSubmitCorrection={rejectCorrection} />);
      openInceptionDrawer();

      fireEvent.change(screen.getByPlaceholderText(/Type a correction/), {
        target: { value: "Check error banner on failure" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Add correction" }));
      fireEvent.click(screen.getByRole("button", { name: "Send as correction" }));

      const alert = await screen.findByTestId("chat-action-error");
      expect(alert).toHaveTextContent("Correction save rejected");
      expect(
        getRecentUiEvents().some(
          (ev) =>
            ev.category === "chat.error" &&
            ev.level === "ERROR" &&
            ev.message === "Correction save rejected",
        ),
      ).toBe(true);

      fireEvent.click(screen.getByRole("button", { name: "Dismiss chat error" }));
      expect(screen.queryByTestId("chat-action-error")).not.toBeInTheDocument();
    });

    it("submits correction as proposal and shows Brain tab link", async () => {
      const submitCorrectionMock = vi.fn().mockResolvedValue({
        id: "prop-123",
        kind: "proposal",
        title: "Fix validation rule",
      });

      render(<ChatPane projectId="p1" onSubmitCorrection={submitCorrectionMock} />);
      openInceptionDrawer();

      fireEvent.change(screen.getByPlaceholderText(/Type a correction/), {
        target: { value: "Fix validation rule on user emails" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Add correction" }));

      expect(screen.getByText("Fix validation rule on user emails")).toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Send as correction" }));

      await waitFor(() => {
        expect(submitCorrectionMock).toHaveBeenCalledWith(
          "Fix validation rule on user emails",
          false,
        );
      });

      expect(screen.getByText("Proposal Created")).toBeInTheDocument();
      expect(screen.getByText(/Fix validation rule \(View in Brain\)/)).toBeInTheDocument();
    });

    it("saves correction as rule with confirmation dialog and shows Brain tab link", async () => {
      const submitCorrectionMock = vi.fn().mockResolvedValue({
        id: "rule-456",
        kind: "rule",
        title: "Strict email check",
      });

      render(<ChatPane projectId="p1" onSubmitCorrection={submitCorrectionMock} />);
      openInceptionDrawer();

      fireEvent.change(screen.getByPlaceholderText(/Type a correction/), {
        target: { value: "Strict email check requirement" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Add correction" }));

      fireEvent.click(screen.getByRole("button", { name: "Save as rule" }));
      fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

      await waitFor(() => {
        expect(submitCorrectionMock).toHaveBeenCalledWith(
          "Strict email check requirement",
          true,
        );
      });

      expect(screen.getByText("Rule Created")).toBeInTheDocument();
      expect(screen.getByText(/Strict email check \(View in Brain\)/)).toBeInTheDocument();
    });
  });

  describe("Full-width workspace and unified Plan & Review drawer", () => {
    it("renders edge-to-edge workspace without permanent spec-drawer split", () => {
      render(<ChatPane projectId="p1" />);

      expect(screen.queryByTestId("spec-drawer")).not.toBeInTheDocument();
      expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
      expect(screen.queryByTestId("plan-review-drawer")).not.toBeInTheDocument();
    });

    it("opens unified Plan & Review drawer with Plan Review and Inception tabs and closes cleanly", () => {
      render(<ChatPane projectId="p1" />);

      openInceptionDrawer();
      expect(screen.getByTestId("plan-review-drawer")).toBeInTheDocument();
      expect(screen.getByTestId("drawer-tab-inception")).toHaveAttribute("aria-selected", "true");

      fireEvent.click(screen.getByTestId("drawer-tab-plan"));
      expect(screen.getByTestId("drawer-tab-plan")).toHaveAttribute("aria-selected", "true");

      fireEvent.click(screen.getByTestId("project-drawer-close"));
      expect(screen.queryByTestId("plan-review-drawer")).not.toBeInTheDocument();
    });

    it("renders ProjectHub when no project is selected", () => {
      useProjectsStore.setState({ activeProjectId: null });
      render(<ChatPane projectId={null} />);

      expect(screen.getByTestId("project-hub")).toBeInTheDocument();
      expect(screen.queryByTestId("chat-workspace")).not.toBeInTheDocument();
    });

    it("renders the blurred preflight overlay over the workspace and unlocks when ready", () => {
      useProjectsStore.setState({
        projects: [
          {
            id: "p1",
            name: "Existing",
            repo_path: "C:/p1",
            base_branch: "main",
            created_at: "2026-11-08T00:00:00Z",
            onboarding_status: "pending_approval",
            is_existing_codebase: true,
          },
        ],
        analysis: {
          p1: {
            status: "pending_approval",
            inspection: {
              exists: true,
              is_empty: false,
              file_count: 3,
              truncated: false,
              has_git: true,
              languages: { Python: 3 },
              manifests: [],
              size_bytes: 10,
              requires_approval: true,
            },
            summary_markdown: null,
            error_code: null,
          },
        },
      });

      render(<ChatPane projectId="p1" />);

      expect(screen.getByTestId("preflight-gate-overlay")).toHaveClass("backdrop-blur-md");
      expect(screen.getByTestId("analysis-approval")).toBeInTheDocument();
      expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /Analyze & Prepare Project/ })).toBeInTheDocument();

      act(() => {
        useProjectsStore.setState({
          analysis: {
            p1: {
              status: "ready",
              inspection: {
                exists: true,
                is_empty: false,
                file_count: 3,
                truncated: false,
                has_git: true,
                languages: { Python: 3 },
                manifests: [],
                size_bytes: 10,
                requires_approval: true,
              },
              summary_markdown: "# Project Analysis\n\nReady.",
              error_code: null,
            },
          },
        });
      });

      expect(screen.queryByTestId("preflight-gate-overlay")).not.toBeInTheDocument();
    });

    it("renders malicious markdown strings safely without creating hostile elements", () => {
      render(<ChatPane projectId="p1" />);
      openInceptionDrawer();

      const hostile = '<img src="x" onerror="window.__attack=true" />';
      fireEvent.change(screen.getByPlaceholderText(/Type a correction/), {
        target: { value: hostile },
      });
      fireEvent.click(screen.getByRole("button", { name: "Add correction" }));

      expect(document.querySelector("img")).toBeNull();
    });
  });

  describe("Audio cue playback", () => {
    it("never throws when Audio is undefined", () => {
      const descriptor = Object.getOwnPropertyDescriptor(globalThis, "Audio");
      Object.defineProperty(globalThis, "Audio", {
        configurable: true,
        writable: true,
        value: undefined,
      });
      try {
        expect(() => playAgentDoneSound()).not.toThrow();
      } finally {
        if (descriptor) {
          Object.defineProperty(globalThis, "Audio", descriptor);
        }
      }
    });

    it("logs WARN ui event when Audio.play rejects instead of throwing", async () => {
      clearRecentUiEvents();
      const playSpy = vi
        .spyOn(window.HTMLMediaElement.prototype, "play")
        .mockRejectedValueOnce(new Error("Autoplay blocked"));

      expect(() => playAgentDoneSound()).not.toThrow();
      expect(playSpy).toHaveBeenCalledTimes(1);

      await waitFor(() => {
        expect(
          getRecentUiEvents().some(
            (ev) =>
              ev.category === "audio.error" &&
              ev.level === "WARN" &&
              ev.component === "ChatPane" &&
              ev.message === "Autoplay blocked",
          ),
        ).toBe(true);
      });
    });

    it("logs WARN ui event when Audio.play throws synchronously", () => {
      clearRecentUiEvents();
      const playSpy = vi
        .spyOn(window.HTMLMediaElement.prototype, "play")
        .mockImplementationOnce(() => {
          throw new Error("Sync audio failure");
        });

      expect(() => playAgentDoneSound()).not.toThrow();
      expect(playSpy).toHaveBeenCalledTimes(1);
      expect(
        getRecentUiEvents().some(
          (ev) =>
            ev.category === "audio.error" &&
            ev.level === "WARN" &&
            ev.component === "ChatPane" &&
            ev.message === "Sync audio failure",
        ),
      ).toBe(true);
    });
  });
});

describe("ChatWorkspace", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      projects: [
        {
          id: "p1",
          name: "Project 1",
          repo_path: "C:/p1",
          base_branch: "master",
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
    useChatsStore.setState({ byProject: {} });
    usePlanningStore.setState({
      inception: null,
      plan: null,
      arrs: [],
      draftModules: {},
      loading: false,
      error: null,
    });
    useRunStore.setState({
      byProject: {
        p1: {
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
      catalog: {
        brands: [],
        models: [
          {
            id: "gemini-3.8-flash-high",
            provider: "antigravity",
            context_window: 1000000,
            input_price_per_mtok: 0,
            output_price_per_mtok: 0,
            tags: [],
          },
          {
            id: "gemini-3.8-flash-low",
            provider: "antigravity",
            context_window: 1000000,
            input_price_per_mtok: 0,
            output_price_per_mtok: 0,
            tags: [],
          },
          {
            id: "gemini-4-hydrogen-medium",
            provider: "antigravity",
            context_window: 1000000,
            input_price_per_mtok: 0,
            output_price_per_mtok: 0,
            tags: [],
          },
          {
            id: "gemini-4-hydrogen-xhigh",
            provider: "antigravity",
            context_window: 1000000,
            input_price_per_mtok: 0,
            output_price_per_mtok: 0,
            tags: [],
          },
        ],
      },
      routesByProject: {
        p1: {
          chat: {
            provider: "antigravity",
            model: "gemini-3.8-flash-high",
          },
        },
      },
      routes: {
        chat: {
          provider: "antigravity",
          model: "gemini-3.8-flash-high",
        },
      },
      workersPriority: ["antigravity"],
      workersProbe: {
        antigravity: { name: "antigravity", ok: true, detail: "Connected" },
      },
    });
    vi.spyOn(workersApi, "catalog").mockResolvedValue({
      tools: [
        {
          tool_id: "antigravity",
          display_name: "Antigravity CLI",
          brand: "google",
          binary_names: ["agy.exe"],
          installed: true,
          resolved_path: "agy.exe",
          version: "1.5.9",
          default_model: "gemini-3.8-flash-high",
          available_models: [
            {
              id: "gemini-3.8-flash-low",
              display_name: "Gemini 3.8 Flash Low",
              provider: "antigravity",
              brand: "google",
              context_window: 1000000,
              input_price_per_mtok: 0,
              output_price_per_mtok: 0,
              recommended: false,
            },
            {
              id: "gemini-3.8-flash-high",
              display_name: "Gemini 3.8 Flash High",
              provider: "antigravity",
              brand: "google",
              context_window: 1000000,
              input_price_per_mtok: 0,
              output_price_per_mtok: 0,
              recommended: true,
            },
            {
              id: "gemini-4-hydrogen-medium",
              display_name: "Gemini 4 Hydrogen Medium",
              provider: "antigravity",
              brand: "google",
              context_window: 1000000,
              input_price_per_mtok: 0,
              output_price_per_mtok: 0,
              recommended: false,
            },
            {
              id: "gemini-4-hydrogen-xhigh",
              display_name: "Gemini 4 Hydrogen XHigh",
              provider: "antigravity",
              brand: "google",
              context_window: 1000000,
              input_price_per_mtok: 0,
              output_price_per_mtok: 0,
              recommended: false,
            },
          ],
          setup_steps: [],
          docs_url: "https://example.com",
          env_var_name: "ANTIGRAVITY_API_KEY",
          auth_mode: "session",
          requires_api_key: false,
        },
      ],
      synced_at: "2026-11-10T00:00:00.000Z",
    });
  });

  it("keeps two projects with two chats isolated without inner horizontal tab strip", async () => {
    mockConversations();

    const { rerender } = render(<ChatWorkspace projectId="p1" />);
    await waitFor(() => {
      expect(screen.getByText("hello from alpha")).toBeInTheDocument();
    });
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();

    rerender(<ChatWorkspace projectId="p2" />);
    await waitFor(() => {
      expect(screen.getByText("hello from beta")).toBeInTheDocument();
    });
    expect(screen.queryByText("hello from alpha")).not.toBeInTheDocument();

    const state = useChatsStore.getState().byProject;
    expect(state.p1?.sessions.map((session) => session.id)).toEqual(["c1", "c2"]);
    expect(state.p2?.sessions.map((session) => session.id)).toEqual(["c3", "c4"]);
    expect(state.p1?.messages.c1?.[0]?.content).toBe("hello from alpha");
    expect(state.p2?.messages.c3?.[0]?.content).toBe("hello from beta");
  });

  it("supports Ctrl+T, Ctrl+Tab, and Ctrl+W keyboard shortcuts", async () => {
    mockConversations();
    const createSpy = vi
      .spyOn(chatsApi, "create")
      .mockResolvedValue(chatSession("c4", "New chat"));
    const removeSpy = vi
      .spyOn(chatsApi, "remove")
      .mockResolvedValue({ deleted: true });

    render(<ChatWorkspace projectId="p1" />);
    await waitFor(() => {
      expect(screen.getByText("hello from alpha")).toBeInTheDocument();
    });

    fireEvent.keyDown(window, { key: "t", ctrlKey: true });
    await waitFor(() => {
      expect(createSpy).toHaveBeenCalledWith("p1", undefined);
    });
    expect(useChatsStore.getState().byProject.p1?.activeId).toBe("c4");

    fireEvent.keyDown(window, { key: "w", ctrlKey: true });
    await waitFor(() => {
      expect(removeSpy).toHaveBeenCalledWith("p1", "c4");
    });

    fireEvent.keyDown(window, { key: "Tab", ctrlKey: true });
    await waitFor(() => {
      expect(useChatsStore.getState().byProject.p1?.activeId).toBe("c2");
    });
  });

  it("shows an optimistic user message and rolls back on send failure", async () => {
    mockConversations();
    let rejectSend: (reason: unknown) => void = () => undefined;
    vi.spyOn(chatsApi, "send").mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectSend = reject;
      }),
    );

    render(<ChatWorkspace projectId="p1" />);
    await waitFor(() => {
      expect(screen.getByText("hello from alpha")).toBeInTheDocument();
    });

    const composer = screen.getByLabelText("Message");
    fireEvent.change(composer, { target: { value: "please explain" } });
    fireEvent.keyDown(composer, { key: "Enter" });

    await waitFor(() => {
      expect(
        useChatsStore.getState().byProject.p1?.messages.c1?.some(
          (message) => message.content === "please explain",
        ),
      ).toBe(true);
    });

    rejectSend(new Error("network down"));
    await waitFor(() => {
      expect(
        useChatsStore.getState().byProject.p1?.messages.c1?.some(
          (message) => message.content === "please explain",
        ),
      ).toBe(false);
    });
    expect(screen.getByLabelText("Message")).toHaveValue("please explain");
    expect(screen.getByRole("alert")).toHaveTextContent("network down");
  });

  it("renders the quota fallback badge and model badge", async () => {
    vi.spyOn(chatsApi, "list").mockResolvedValue([chatSession("c1", "Alpha chat")]);
    vi.spyOn(chatsApi, "messages").mockResolvedValue([
      chatMessage("a1", "assistant", "fallback answer", {
        model: "model-b",
        used_fallback: true,
      }),
    ]);

    render(<ChatWorkspace projectId="p1" />);

    await waitFor(() => {
      expect(screen.getByText("fallback answer")).toBeInTheDocument();
    });
    expect(screen.getByText("Quota fallback")).toBeInTheDocument();
    expect(screen.getByText(/Active: Direct API · anthropic\/model-b/)).toBeInTheDocument();
  });

  it("shows system notices with an Open Settings → Models action", async () => {
    vi.spyOn(chatsApi, "list").mockResolvedValue([chatSession("c1", "Alpha chat")]);
    vi.spyOn(chatsApi, "messages").mockResolvedValue([
      chatMessage("s1", "system", "No model is configured for this project."),
    ]);
    const onOpenSettings = vi.fn();

    render(<ChatWorkspace projectId="p1" onOpenSettings={onOpenSettings} />);

    await waitFor(() => {
      expect(
        screen.getByText("No model is configured for this project."),
      ).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Open Settings → Models" }));
    expect(onOpenSettings).toHaveBeenCalledWith("models");
  });

  it("logs chat.send, plays agent_done cue on send success, and logs chat.error on failure", async () => {
    clearRecentUiEvents();
    mockConversations();
    const playSpy = vi
      .spyOn(window.HTMLMediaElement.prototype, "play")
      .mockResolvedValue(undefined);
    const sendSpy = vi
      .spyOn(chatsApi, "send")
      .mockResolvedValueOnce({
        user_message: chatMessage("u2", "user", "deploy check"),
        assistant_message: chatMessage("a2", "assistant", "all green"),
        system_message: null,
      })
      .mockRejectedValueOnce(new Error("send gateway error"));

    render(<ChatWorkspace projectId="p1" />);
    await waitFor(() => {
      expect(screen.getByText("hello from alpha")).toBeInTheDocument();
    });

    const composer = screen.getByLabelText("Message");
    fireEvent.change(composer, { target: { value: "deploy check" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() => {
      expect(sendSpy).toHaveBeenCalledTimes(1);
      expect(playSpy).toHaveBeenCalledTimes(1);
    });
    expect(
      getRecentUiEvents().some(
        (ev) =>
          ev.category === "chat.send" &&
          ev.level === "INFO" &&
          ev.component === "ChatWorkspace",
      ),
    ).toBe(true);

    clearRecentUiEvents();
    fireEvent.change(composer, { target: { value: "failing prompt" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent("send gateway error");
    });
    expect(
      getRecentUiEvents().some(
        (ev) =>
          ev.category === "chat.error" &&
          ev.level === "ERROR" &&
          ev.component === "ChatWorkspace" &&
          ev.message === "send gateway error",
      ),
    ).toBe(true);
  });

  it("toggles Agent/Ask via composer mode popover, clears draft immediately, shows working indicator, and passes mode on send", async () => {
    mockConversations();
    let resolveSend!: (val: {
      user_message: ReturnType<typeof chatMessage>;
      assistant_message: ReturnType<typeof chatMessage>;
      system_message: null;
    }) => void;
    const sendSpy = vi.spyOn(chatsApi, "send").mockReturnValueOnce(
      new Promise((resolve) => {
        resolveSend = resolve;
      }),
    );

    render(<ChatWorkspace projectId="p1" />);
    await waitFor(() => {
      expect(screen.getByText("hello from alpha")).toBeInTheDocument();
    });

    const composer = screen.getByLabelText("Message");
    fireEvent.change(composer, { target: { value: "inspect README.md" } });
    fireEvent.click(screen.getByTestId("composer-mode-trigger"));
    fireEvent.click(screen.getByTestId("chat-mode-ask"));
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(screen.getByLabelText("Message")).toHaveValue("");
    expect(screen.getByTestId("chat-working-indicator")).toHaveTextContent(
      "Assistant is analyzing your project…",
    );
    expect(screen.getByRole("button", { name: "Working…" })).toBeDisabled();
    expect(sendSpy).toHaveBeenCalledWith("p1", "c1", "inspect README.md", "ask");

    resolveSend({
      user_message: chatMessage("u-ask", "user", "inspect README.md"),
      assistant_message: chatMessage("a-ask", "assistant", "Checked README cleanly."),
      system_message: null,
    });

    await waitFor(() => {
      expect(screen.queryByTestId("chat-working-indicator")).not.toBeInTheDocument();
    });
    expect(screen.getAllByText("You").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("Assistant")).toBeInTheDocument();
    expect(screen.getByText("Checked README cleanly.")).toBeInTheDocument();
  });

  it("recovers persisted exchange via messages reload when send rejects after timeout", async () => {
    mockConversations();
    const persistedUser = chatMessage("u-timeout", "user", "update config file");
    const persistedAssistant = chatMessage(
      "a-timeout",
      "assistant",
      "Updated config cleanly.",
    );

    render(<ChatWorkspace projectId="p1" />);
    await waitFor(() => {
      expect(screen.getByText("hello from alpha")).toBeInTheDocument();
    });

    vi.spyOn(chatsApi, "send").mockRejectedValueOnce(new Error("signal timed out"));
    const reloadSpy = vi
      .spyOn(chatsApi, "messages")
      .mockResolvedValueOnce([
        chatMessage("m1", "user", "hello from alpha"),
        persistedUser,
        persistedAssistant,
      ]);

    const composer = screen.getByLabelText("Message");
    fireEvent.change(composer, { target: { value: "update config file" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() => {
      expect(screen.getByText("Updated config cleanly.")).toBeInTheDocument();
    });
    expect(reloadSpy).toHaveBeenCalledWith("p1", "c1", { limit: 50 });
    expect(screen.getByText("update config file")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  describe("Floating Run Controls, Autopilot Policy & Inline Attention Card", () => {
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
      "correctly enables/disables composer run buttons for state %s",
      (state) => {
        vi.spyOn(chatsApi, "list").mockResolvedValue([]);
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

        render(<ChatWorkspace projectId="p1" />);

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
        expect(pauseBtn.hasAttribute("disabled")).toBe(!runningStates.includes(state));

        const expectedStop = state !== "COMPLETED" && state !== "ABORTED";
        expect(stopBtn.hasAttribute("disabled")).toBe(!expectedStop);
      },
    );

    it("confirms Emergency stop and dispatches abort, and toggles Turbo Auto-pilot via policy popover", async () => {
      mockConversations();
      const sendSpy = vi.spyOn(controlApi, "send").mockResolvedValue({
        ok: true,
        state: "ABORTED",
        message: "Run aborted",
      });
      useRunStore.setState({
        byProject: {
          p1: {
            runState: "WORKING",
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

      render(<ChatWorkspace projectId="p1" />);

      fireEvent.click(screen.getByRole("button", { name: /Emergency stop/ }));
      fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
      expect(sendSpy).toHaveBeenCalledWith("p1", "abort", undefined);

      fireEvent.click(screen.getByTestId("composer-policy-trigger"));
      fireEvent.click(screen.getByTestId("policy-option-turbo"));
      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("p1", "toggle_auto_pilot", {
          enabled: true,
          confirm: true,
        });
      });
    });

    it("renders inline attention card for unanswered inception forks and submits user decision", async () => {
      mockConversations();
      const answerSpy = vi
        .spyOn(usePlanningStore.getState(), "answerFork")
        .mockResolvedValueOnce();
      usePlanningStore.setState({
        inception: {
          forks: [
            {
              id: "fork-db",
              question: "Which embedded database should we use?",
              options: [
                {
                  id: "sqlite",
                  label: "SQLite + WAL",
                  tradeoffs: "Zero external services",
                  recommended: true,
                },
                {
                  id: "duckdb",
                  label: "DuckDB",
                  tradeoffs: "Analytical workloads",
                },
              ],
            },
          ],
          answers: [],
        },
      });

      render(<ChatWorkspace projectId="p1" />);

      const card = screen.getByTestId("inline-attention-card");
      expect(card).toHaveTextContent("Which embedded database should we use?");

      fireEvent.click(screen.getByRole("button", { name: /DuckDB/ }));
      fireEvent.change(screen.getByLabelText("Optional decision note"), {
        target: { value: "Columnar analytics needed" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Submit decision" }));

      await waitFor(() => {
        expect(answerSpy).toHaveBeenCalledWith("p1", {
          fork_id: "fork-db",
          option_id: "duckdb",
          note: "Columnar analytics needed",
        });
      });
    });
  });

  describe("Model selection", () => {
    const catalog: CatalogResponse = {
      brands: [
        ["gemini", "Google API", true],
        ["codex_cli", "ChatGPT Pro · Codex CLI", true],
        ["antigravity_cli", "Antigravity", true],
        ["gemini_cli", "Gemini CLI", true],
        ["openai", "OpenAI", false],
      ].map(([id, label, ready]) => ({
        id: String(id), label: String(label), key_set: Boolean(ready),
        keyless: false, local: false, models: 1, status: "ok", fetched_at: null,
      })),
      models: [
        ["gemini", "gemini-3-flash-preview"],
        ["gemini_cli", "gemini-cli-model"],
        ["antigravity_cli", "gemini-4-neon-high"],
        ["antigravity_cli", "gemini-4-neon-low"],
        ["codex_cli", "gpt-6.2-astra:high"],
        ["codex_cli", "gpt-6.2-astra:low"],
        ["codex_cli", "plain-model"],
        ["openai", "unsupported-api-model"],
      ].map(([provider, id]) => ({
        provider: provider!, id: id!, context_window: null, input_price_per_mtok: null,
        output_price_per_mtok: null, tags: [],
      })),
    };

    function mockPickerCatalog(): void {
      useSettingsStore.setState({
        catalog,
        showExtraProviders: true,
        enabledProviders: ["antigravity_cli", "codex_cli", "gemini"],
        routes: {},
        routesByProject: {},
        geminiQuotaOnlyModels: false,
      });
      vi.spyOn(useSettingsStore.getState(), "loadCatalog").mockResolvedValue();
      vi.spyOn(useSettingsStore.getState(), "loadGlobalModelTiers").mockResolvedValue(null);
      vi.spyOn(useSettingsStore.getState(), "loadProjectModelTiers").mockResolvedValue(null);
    }

    it("dispatches the selected Ask provider and effort without changing the Edit profile", async () => {
      mockConversations();
      mockPickerCatalog();
      const sendSpy = vi.spyOn(useChatsStore.getState(), "send").mockResolvedValue();
      render(<ChatWorkspace projectId="p1" defaultMode="ask" />);
      await screen.findByText("hello from alpha");

      const provider = screen.getByTestId("composer-ask-provider");
      expect(provider).toHaveValue("gemini");
      expect(screen.queryByRole("option", { name: "Gemini CLI" })).toBeNull();
      expect(screen.queryByRole("option", { name: "OpenAI" })).toBeNull();
      expect(screen.queryByTestId("composer-ask-effort")).toBeNull();

      fireEvent.change(provider, { target: { value: "codex_cli" } });
      expect(screen.getByTestId("composer-ask-model")).toHaveValue("gpt-6.2-astra");
      fireEvent.change(screen.getByTestId("composer-ask-effort"), { target: { value: "gpt-6.2-astra:low" } });
      fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Explain this project" } });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await waitFor(() => expect(sendSpy).toHaveBeenCalledWith("p1", "c1", "Explain this project", "ask", {
        provider: "codex_cli", model: "gpt-6.2-astra:low",
      }));
      fireEvent.change(screen.getByTestId("composer-ask-model"), { target: { value: "plain-model" } });
      expect(screen.queryByTestId("composer-ask-effort")).toBeNull();
    });

    it("offers only connected CLIs for Code and saves supported effort with the model", async () => {
      mockConversations();
      mockPickerCatalog();
      const saveSpy = vi.spyOn(useSettingsStore.getState(), "saveProjectModelTiers")
        .mockRejectedValue(new Error("Test harness does not mutate preferences"));
      render(<ChatWorkspace projectId="p1" />);
      expect(screen.queryByTestId("composer-cli-tool-select")).toBeNull();
      expect(screen.queryByTestId("composer-coder-provider")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Show model selectors" }));
      expect(saveSpy).not.toHaveBeenCalled();
      const code = screen.getByTestId("composer-coder-provider");
      expect(code.querySelector('option[value="gemini"]')).toBeNull();
      expect(code.querySelector('option[value="codex_cli"]')).not.toBeNull();
      fireEvent.change(code, { target: { value: "antigravity_cli" } });
      await waitFor(() => expect(saveSpy).toHaveBeenCalledWith("p1", {
        use_global_models: false,
        tiers: {
          tier2_coder: { provider: "antigravity_cli", model: "gemini-4-neon-high" },
          tier4_fast: { provider: "antigravity_cli", model: "gemini-4-neon-high" },
        },
      }));
    });

    it("parses effort tier suffixes and humanizes base model labels cleanly", () => {
      expect(formatBaseModelLabel("gemini-4-hydrogen")).toBe("Gemini 4 Hydrogen");
      expect(parseModelVariant("gemini-4-hydrogen-xhigh")).toEqual({
        rawId: "gemini-4-hydrogen-xhigh",
        baseId: "gemini-4-hydrogen",
        baseLabel: "Gemini 4 Hydrogen",
        tier: "xhigh",
      });
      expect(parseModelVariant("gemini-3.8-flash-high")).toEqual({
        rawId: "gemini-3.8-flash-high",
        baseId: "gemini-3.8-flash",
        baseLabel: "Gemini 3.8 Flash",
        tier: "high",
      });
    });

    it("removes model selection dropdowns and shows read-only Active Models Strip", () => {
      mockConversations();
      const openSettingsSpy = vi.fn();
      const tiers = {
        tier1_architect: { provider: "antigravity_cli", model: "gemini-4-neon-high" },
        tier2_coder: { provider: "antigravity_cli", model: "gemini-4-neon-medium" },
        tier3_reviewer: { provider: "antigravity_cli", model: "claude-sonnet-5-5-medium" },
        tier4_fast: { provider: "antigravity_cli", model: "gemini-3.8-flash-medium" },
      };
      useSettingsStore.setState({
        globalModelTiers: tiers,
        projectModelTiers: {
          p1: {
            project_id: "p1",
            use_global_models: true,
            overrides: {},
            effective: tiers,
            global_profile: tiers,
            inherited_tiers: ["tier1_architect", "tier2_coder", "tier3_reviewer", "tier4_fast"],
          },
        },
      });

      render(<ChatWorkspace projectId="p1" onOpenSettings={openSettingsSpy} />);

      // No model selection dropdowns in the composer
      expect(screen.queryByTestId("composer-base-model-trigger")).toBeNull();
      expect(screen.queryByTestId("composer-effort-tier-trigger")).toBeNull();
      expect(screen.queryByTestId("composer-cli-tool-select")).toBeNull();

      // Read-only Active Models Strip shows all 4 tiers + Global badge + Settings link
      const strip = screen.getByTestId("active-models-strip");
      expect(strip).toHaveTextContent("Global");
      expect(strip).toHaveTextContent("T1: gemini-4-neon-high");
      expect(strip).toHaveTextContent("T2: gemini-4-neon-medium");
      expect(strip).toHaveTextContent("T3: claude-sonnet-5-5-medium");
      expect(strip).toHaveTextContent("T4: gemini-3.8-flash-medium");

      fireEvent.click(screen.getByTestId("active-models-open-settings-btn"));
      expect(openSettingsSpy).toHaveBeenCalledWith("models");
    });

    it("switches between Agent 4-Tier Panel with live tier highlight and Ask single-model dropdown", () => {
      mockConversations();
      const saveRoutesSpy = vi
        .spyOn(useSettingsStore.getState(), "saveRoutes")
        .mockResolvedValue(undefined);
      const tiers = {
        tier1_architect: { provider: "antigravity_cli", model: "gemini-4-neon-high" },
        tier2_coder: { provider: "antigravity_cli", model: "gemini-4-neon-medium" },
        tier3_reviewer: { provider: "antigravity_cli", model: "claude-sonnet-5-5-medium" },
        tier4_fast: { provider: "antigravity_cli", model: "gemini-3.8-flash-medium" },
      };
      useSettingsStore.setState({
        globalModelTiers: tiers,
        projectModelTiers: {
          p1: {
            project_id: "p1",
            use_global_models: true,
            overrides: {},
            effective: tiers,
            global_profile: tiers,
            inherited_tiers: ["tier1_architect", "tier2_coder", "tier3_reviewer", "tier4_fast"],
          },
        },
      });
      useChatsStore.setState((state) => ({
        taskStageByProject: {
          ...state.taskStageByProject,
          p1: {
            stage: "verifying",
            attempt: 1,
            max_attempts: 3,
            message: "Reviewing changes...",
            detail: {
              active_tier: "tier3_reviewer",
              active_provider: "antigravity_cli",
              active_model: "claude-sonnet-5-5-medium",
              runner_kind: "CLI",
            },
          },
        },
      }));

      render(<ChatWorkspace projectId="p1" defaultMode="agent" />);

      // Agent mode: 4-tier panel visible with structured labels and active tier highlighted; Ask dropdown hidden
      expect(screen.queryByTestId("composer-ask-model-select")).toBeNull();
      const fourTierPanel = screen.getByTestId("agent-four-tier-panel");
      expect(fourTierPanel).toHaveTextContent("T1 · Architect");
      expect(fourTierPanel).toHaveTextContent("T2 · Coder");
      expect(fourTierPanel).toHaveTextContent("T3 · Reviewer");
      expect(fourTierPanel).toHaveTextContent("T4 · Fast/Fix");
      expect(screen.getByTestId("active-tier-item-tier3_reviewer")).toHaveAttribute(
        "data-active",
        "true",
      );
      expect(screen.getByTestId("active-tier-item-tier2_coder")).toHaveAttribute(
        "data-active",
        "false",
      );

      // Switch to Ask mode -> 4-tier panel hidden, interactive single-model dropdown shown
      fireEvent.click(screen.getByTestId("composer-mode-trigger"));
      fireEvent.click(screen.getByTestId("chat-mode-ask"));

      expect(screen.queryByTestId("active-models-strip")).toBeNull();
      const askSelect = screen.getByTestId<HTMLSelectElement>("composer-ask-model-select");
      expect(askSelect).toBeInTheDocument();

      fireEvent.change(askSelect, {
        target: { value: "antigravity_cli::claude-sonnet-5-5-high" },
      });
      expect(askSelect.value).toBe("antigravity_cli::claude-sonnet-5-5-high");
      expect(saveRoutesSpy).toHaveBeenCalledWith(
        "p1",
        expect.objectContaining({
          chat: { provider: "antigravity_cli", model: "claude-sonnet-5-5-high" },
        }),
      );
    });

    it("dynamically updates live model badge across tiers and renders 1-line token & quota footer", () => {
      mockConversations();
      useChatsStore.setState((state) => ({
        byProject: {
          ...state.byProject,
          p1: {
            sessions: [
              {
                id: "c1",
                title: "Chat 1",
                provider: "antigravity_cli",
                model: "gemini-4-neon-medium",
                created_at: "2026-11-10T00:00:00Z",
                updated_at: "2026-11-10T00:00:00Z",
              },
            ],
            activeId: "c1",
            messages: {
              c1: [
                {
                  id: "m-assist-1",
                  role: "assistant",
                  content: "Implemented the requested feature.",
                  provider: "antigravity_cli",
                  model: "gemini-4-neon-medium",
                  used_fallback: false,
                  tokens_in: 12400,
                  tokens_out: 1800,
                  tokens_cache_read: 235600,
                  cache_hit_ratio: 0.95,
                  active_tier: "tier2_coder",
                  tiers_used: ["tier2_coder"],
                  runner_kind: "CLI",
                  quota_5h_used_pct: 14,
                  quota_7d_used_pct: 5,
                  created_at: "2026-11-10T00:01:00Z",
                },
              ],
            },
            hasMore: { c1: false },
            sending: true,
            sendStartedAtByChatId: { c1: Date.now() - 1000 },
            error: null,
          },
        },
        taskStageByProject: {
          p1: {
            stage: "dispatching_worker",
            attempt: 1,
            max_attempts: 3,
            message: "Dispatching coder...",
            detail: {
              active_tier: "tier2_coder",
              active_provider: "antigravity_cli",
              active_model: "gemini-4-neon-medium",
              runner_kind: "CLI",
            },
          },
        },
      }));

      render(<ChatWorkspace projectId="p1" />);

      expect(screen.getByTestId("live-active-model-badge")).toHaveTextContent(
        "T2 Coder · gemini-4-neon-medium (CLI)",
      );

      // Transition live stage event to T4 Fast-Fix on retry
      act(() => {
        useChatsStore.getState().setTaskStage("p1", {
          stage: "retrying_fix",
          attempt: 2,
          max_attempts: 3,
          message: "Retrying lint fix...",
          detail: {
            active_tier: "tier4_fast",
            active_provider: "antigravity_cli",
            active_model: "gemini-3.8-flash-medium",
            runner_kind: "CLI",
          },
        });
      });
      expect(screen.getByTestId("live-active-model-badge")).toHaveTextContent(
        "T4 Fast-Fix · gemini-3.8-flash-medium (CLI)",
      );

      // Compact 1-line token & quota footer under completed assistant message
      const footer = screen.getByTestId("msg-telemetry-footer-m-assist-1");
      expect(footer).toHaveTextContent(
        "T2 Coder · gemini-4-neon-medium (CLI) · 12.4K fresh · 1.8K out · 95% cache · 5h: 14% · 7d: 5%",
      );
    });

    it("enables Pause and Emergency stop during active chat request (sending=true) and invokes cancelActive", async () => {
      mockConversations();
      const cancelActiveSpy = vi
        .spyOn(useChatsStore.getState(), "cancelActive")
        .mockResolvedValue(undefined);
      useChatsStore.setState((s) => ({
        byProject: {
          ...s.byProject,
          p1: {
            ...s.byProject["p1"]!,
            sending: true,
          },
        },
      }));

      render(<ChatWorkspace projectId="p1" />);

      const pauseBtn = screen.getByRole("button", { name: "Pause" });
      const stopBtn = screen.getByRole("button", { name: /Emergency stop/ });
      expect(pauseBtn).toBeEnabled();
      expect(stopBtn).toBeEnabled();

      fireEvent.click(pauseBtn);
      await waitFor(() => {
        expect(cancelActiveSpy).toHaveBeenCalledWith("p1");
      });
    });
  });
});

describe("PlanReview", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      activeProjectId: "p1",
    });

    usePlanningStore.setState({
      plan: {
        state: "DRAFT",
        problems: [],
        dependencies: [
          { module_id: "m2", depends_on_module_id: "m1" },
        ],
        modules: [
          {
            id: "m1",
            order_index: 1,
            title: "Database Models",
            kind: "CODE",
            status: "PENDING",
            description: "Define database entities and relationships",
            acceptance_criteria: ["Model migrations run cleanly in isolated environment"],
            allowed_paths: ["backend/app/models"],
            allowed_dependencies: ["sqlalchemy"],
            risk_tags: ["db_migration"],
          },
          {
            id: "m2",
            order_index: 2,
            title: "Authentication API",
            kind: "CODE",
            status: "PENDING",
            description: "Endpoints for login and token refresh",
            acceptance_criteria: ["Password validation meets NIST standard"],
            allowed_paths: ["backend/app/api"],
            allowed_dependencies: [],
            risk_tags: ["security"],
          },
        ],
      },
      draftModules: {},
      loading: false,
      error: null,
    });
  });

  describe("Approval Blockers and Validation Problems", () => {
    it("disables approve button when an error-level problem exists", () => {
      usePlanningStore.setState({
        plan: {
          state: "DRAFT",
          problems: [
            {
              code: "ERR_CYCLIC_DEPENDENCY",
              message: "Cycle detected between m1 and m2",
              module_index: 1,
            },
          ],
          modules: [
            {
              id: "m1",
              order_index: 1,
              title: "Module 1",
              kind: "CODE",
              status: "PENDING",
              description: "Test module description",
            },
          ],
        },
      });

      render(<PlanReview projectId="p1" />);

      const approveBtn = screen.getByRole("button", { name: "Approve plan" });
      expect(approveBtn).toBeDisabled();
      expect(screen.getByText("Cycle detected between m1 and m2")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Jump to module" })).toBeInTheDocument();
    });

    it("disables approve button when an active unsaved draft exists", () => {
      render(<PlanReview projectId="p1" />);

      const approveBtn = screen.getByRole("button", { name: "Approve plan" });
      expect(approveBtn).not.toBeDisabled();

      fireEvent.click(screen.getAllByRole("button", { name: "Edit module" })[0]!);
      expect(approveBtn).toBeDisabled();
    });
  });

  describe("Inline Module Editor & Criteria Validation", () => {
    it("prevents saving module when any criterion is under 15 characters", () => {
      render(<PlanReview projectId="p1" />);

      fireEvent.click(screen.getAllByRole("button", { name: "Edit module" })[0]!);
      fireEvent.change(screen.getByLabelText("Criterion 1"), {
        target: { value: "Too short" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save module" }));

      expect(
        screen.getByText("Acceptance criteria must each be at least 15 characters long."),
      ).toBeInTheDocument();
    });

    it("reorders, adds, and removes criteria via keyboard buttons", () => {
      render(<PlanReview projectId="p1" />);

      fireEvent.click(screen.getAllByRole("button", { name: "Edit module" })[0]!);
      fireEvent.click(screen.getByRole("button", { name: "+ Add criterion" }));

      const critInputs = screen.getAllByRole("textbox", { name: /Criterion/ });
      expect(critInputs.length).toBe(2);

      fireEvent.click(screen.getByRole("button", { name: "Move criterion 2 up" }));
      fireEvent.click(screen.getAllByRole("button", { name: /Remove criterion/ })[0]!);

      expect(screen.getAllByRole("textbox", { name: /Criterion/ }).length).toBe(1);
    });

    it("calls editModule with only changed fields upon saving", async () => {
      const editModuleSpy = vi
        .spyOn(usePlanningStore.getState(), "editModule")
        .mockResolvedValueOnce();

      render(<PlanReview projectId="p1" />);

      fireEvent.click(screen.getAllByRole("button", { name: "Edit module" })[0]!);
      fireEvent.change(screen.getByLabelText("Title"), {
        target: { value: "Database Models V2" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save module" }));

      await waitFor(() => {
        expect(editModuleSpy).toHaveBeenCalledWith("p1", "m1", {
          title: "Database Models V2",
        });
      });
    });
  });

  describe("Plan Approval Confirmation and Read-Only State", () => {
    it("confirms plan approval and switches to read-only state with badge", async () => {
      const approveSpy = vi
        .spyOn(usePlanningStore.getState(), "approvePlan")
        .mockImplementation(() => {
          usePlanningStore.setState({
            plan: {
              ...usePlanningStore.getState().plan!,
              state: "APPROVED",
            },
          });
          return Promise.resolve();
        });

      render(<PlanReview projectId="p1" />);

      fireEvent.click(screen.getByRole("button", { name: "Approve plan" }));
      fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

      await waitFor(() => {
        expect(approveSpy).toHaveBeenCalledWith("p1");
      });

      expect(screen.getByText("Plan approved")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit module" })).not.toBeInTheDocument();
    });
  });

  describe("Contract Tests Drawer", () => {
    it("fetches and renders contract tests for a module", async () => {
      vi.spyOn(planningApi, "contractTests").mockResolvedValueOnce({
        module_order: 1,
        files: [
          {
            path: "backend/tests/contracts/test_m1_contract.py",
            content: "def test_database_contract(): assert True",
          },
        ],
      });

      render(<PlanReview projectId="p1" />);

      fireEvent.click(screen.getAllByRole("button", { name: "Contract tests" })[0]!);

      await waitFor(() => {
        expect(
          screen.getByText("backend/tests/contracts/test_m1_contract.py"),
        ).toBeInTheDocument();
        expect(screen.getByText("def test_database_contract(): assert True")).toBeInTheDocument();
      });

      fireEvent.click(screen.getByRole("button", { name: "Hide contract tests" }));
      expect(
        screen.queryByText("backend/tests/contracts/test_m1_contract.py"),
      ).not.toBeInTheDocument();
    });
  });

  describe("Pre-Flight Prepare Gate & Optimistic Execution Policy", () => {
    it("blurs ChatPane with Analyze & Prepare Project overlay when is_prepared is false", async () => {
      useProjectsStore.setState({
        projects: [
          {
            id: "p1",
            name: "Alpha",
            repo_path: "C:/work/alpha",
            base_branch: "main",
            created_at: "2026-11-10T00:00:00.000Z",
            onboarding_status: "ready",
            is_existing_codebase: true,
            is_prepared: false,
          },
        ],
        activeProjectId: "p1",
        prepareStatus: {},
      });
      const prepareSpy = vi
        .spyOn(useProjectsStore.getState(), "prepareProject")
        .mockResolvedValue(undefined);

      render(<ChatPane projectId="p1" />);
      const gateBtn = await screen.findByTestId("analyze-prepare-project-btn");
      expect(gateBtn).toBeInTheDocument();

      fireEvent.click(gateBtn);
      await waitFor(() => {
        expect(prepareSpy).toHaveBeenCalledWith("p1");
      });
    });

    it("optimistically switches Turbo/Manual policy in ChatWorkspace and reverts if callback rejects", async () => {
      useProjectsStore.setState({
        projects: [
          {
            id: "p1",
            name: "Alpha",
            repo_path: "C:/work/alpha",
            base_branch: "main",
            created_at: "2026-11-10T00:00:00.000Z",
            onboarding_status: "ready",
            is_existing_codebase: false,
            is_prepared: true,
          },
        ],
        activeProjectId: "p1",
      });
      useRunStore.setState({
        byProject: {
          p1: {
            runState: "IDLE",
            runVersion: 1,
            autoPilot: false,
            currentModuleId: null,
            pause: null,
            modules: [],
            attempts: {},
            lastEventSeq: 0,
            pendingDecisions: [],
          },
        },
      });
      mockConversations();
      let rejectToggle!: (err: Error) => void;
      const onToggleAutopilot = vi.fn(
        () =>
          new Promise<void>((_resolve, reject) => {
            rejectToggle = reject;
          }),
      );

      render(<ChatWorkspace projectId="p1" onToggleAutopilot={onToggleAutopilot} />);

      const policyBtn = await screen.findByTestId("composer-policy-trigger");
      expect(policyBtn).toHaveTextContent("Manual");
      fireEvent.click(policyBtn);
      fireEvent.click(screen.getByTestId("policy-option-turbo"));

      expect(useRunStore.getState().byProject["p1"]?.autoPilot).toBe(true);

      await act(async () => {
        rejectToggle(new Error("Network error"));
        await Promise.resolve();
      });

      await waitFor(() => {
        expect(useRunStore.getState().byProject["p1"]?.autoPilot).toBe(false);
      });
    });
  });

  describe("Interactive Chat Messages, Context Menu & Code Block Copy", () => {
    function setupInteractiveChat(): { writeTextMock: ReturnType<typeof vi.fn> } {
      const writeTextMock = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        writable: true,
        value: { writeText: writeTextMock },
      });

      useProjectsStore.setState({
        projects: [
          {
            id: "p1",
            name: "Alpha",
            repo_path: "C:/work/alpha",
            base_branch: "main",
            created_at: "2026-11-10T00:00:00.000Z",
            onboarding_status: "ready",
            is_existing_codebase: false,
            is_prepared: true,
          },
        ],
        activeProjectId: "p1",
      });
      useChatsStore.setState({ byProject: {} });
      vi.spyOn(chatsApi, "list").mockResolvedValue([chatSession("c1", "Design chat")]);
      vi.spyOn(chatsApi, "messages").mockResolvedValue([
        chatMessage("m-user", "user", "Explain this helper"),
        chatMessage(
          "m-asst",
          "assistant",
          'Here is the snippet:\n\n```python\ndef add(a: int, b: int) -> int:\n    return a + b\n```\n\n<img src="x" onerror="window.__xss=true" />',
        ),
      ]);
      return { writeTextMock };
    }

    it("opens right-click context menu with Copy/Quote/Reuse/Share and closes on Escape, click-outside, and scroll", async () => {
      const { writeTextMock } = setupInteractiveChat();
      const getSelectionSpy = vi
        .spyOn(window, "getSelection")
        .mockReturnValue({ toString: () => "selected snippet" } as unknown as Selection);

      render(<ChatWorkspace projectId="p1" />);
      const userRow = await screen.findByTestId("chat-message-m-user");
      const asstRow = await screen.findByTestId("chat-message-m-asst");

      expect(userRow).toHaveClass("select-text");
      expect(asstRow).toHaveClass("select-text");

      // Right-click user message -> shows Copy selection, Copy message, Quote, Reuse, Share
      fireEvent.contextMenu(userRow, { clientX: 120, clientY: 160 });
      expect(screen.getByTestId("message-context-menu")).toBeInTheDocument();
      expect(screen.getByTestId("ctx-copy-selection")).toBeInTheDocument();
      expect(screen.getByTestId("ctx-copy-message")).toBeInTheDocument();
      expect(screen.getByTestId("ctx-quote-message")).toBeInTheDocument();
      expect(screen.getByTestId("ctx-reuse-prompt")).toBeInTheDocument();
      expect(screen.getByTestId("ctx-share-message")).toBeInTheDocument();

      // Copy selection
      fireEvent.click(screen.getByTestId("ctx-copy-selection"));
      await waitFor(() => {
        expect(writeTextMock).toHaveBeenCalledWith("selected snippet");
      });
      expect(screen.queryByTestId("message-context-menu")).not.toBeInTheDocument();

      // Right-click assistant message -> Reuse prompt is hidden for assistant
      getSelectionSpy.mockReturnValue({ toString: () => "" } as unknown as Selection);
      fireEvent.contextMenu(asstRow, { clientX: 140, clientY: 180 });
      expect(screen.getByTestId("message-context-menu")).toBeInTheDocument();
      expect(screen.queryByTestId("ctx-copy-selection")).not.toBeInTheDocument();
      expect(screen.queryByTestId("ctx-reuse-prompt")).not.toBeInTheDocument();

      // Close on Escape
      fireEvent.keyDown(window, { key: "Escape" });
      expect(screen.queryByTestId("message-context-menu")).not.toBeInTheDocument();

      // Close on click-outside
      fireEvent.contextMenu(asstRow, { clientX: 140, clientY: 180 });
      expect(screen.getByTestId("message-context-menu")).toBeInTheDocument();
      fireEvent.mouseDown(document.body);
      expect(screen.queryByTestId("message-context-menu")).not.toBeInTheDocument();

      // Close on scroll
      fireEvent.contextMenu(asstRow, { clientX: 140, clientY: 180 });
      expect(screen.getByTestId("message-context-menu")).toBeInTheDocument();
      fireEvent.scroll(screen.getByTestId("chat-messages"));
      expect(screen.queryByTestId("message-context-menu")).not.toBeInTheDocument();
    });

    it("supports Copy, Quote, Reuse, and Share actions via hover controls and context menu", async () => {
      const { writeTextMock } = setupInteractiveChat();

      render(<ChatWorkspace projectId="p1" />);
      await screen.findByTestId("chat-message-m-user");
      const composer = screen.getByLabelText<HTMLTextAreaElement>("Message");

      // Copy message via hover button -> copies raw content and shows Copied feedback
      fireEvent.click(screen.getByTestId("msg-copy-m-user"));
      await waitFor(() => {
        expect(writeTextMock).toHaveBeenCalledWith("Explain this helper");
        expect(screen.getByTestId("msg-copy-m-user")).toHaveTextContent("Copied");
      });

      // Quote via hover button -> inserts > blockquote into composer and focuses it
      fireEvent.click(screen.getByTestId("msg-quote-m-user"));
      expect(composer.value).toBe("> Explain this helper\n\n");
      expect(document.activeElement).toBe(composer);

      // Reuse prompt via hover button -> loads user prompt into composer
      fireEvent.change(composer, { target: { value: "something else" } });
      fireEvent.click(screen.getByTestId("msg-reuse-m-user"));
      expect(composer.value).toBe("Explain this helper");
      expect(document.activeElement).toBe(composer);

      // Share message via hover button -> copies formatted shareable Markdown
      fireEvent.click(screen.getByTestId("msg-share-m-asst"));
      await waitFor(() => {
        const lastCall = writeTextMock.mock.calls.at(-1)?.[0] as string;
        expect(lastCall).toContain("### Assistant (claude-sonnet-4-5)");
        expect(lastCall).toContain("def add(a: int, b: int) -> int:");
      });
    });

    it("renders fenced code blocks with language header and interactive Copy button while preserving XSS safety", async () => {
      const { writeTextMock } = setupInteractiveChat();

      render(<ChatWorkspace projectId="p1" />);
      const codeBlock = await screen.findByTestId("markdown-code-block");
      expect(codeBlock).toBeInTheDocument();
      expect(screen.getByTestId("code-block-language")).toHaveTextContent("python");
      expect(document.querySelector("img")).toBeNull();

      const copyBtn = screen.getByTestId("code-block-copy-btn");
      expect(copyBtn).toHaveTextContent("Copy");
      fireEvent.click(copyBtn);

      await waitFor(() => {
        expect(writeTextMock).toHaveBeenCalledWith(
          "def add(a: int, b: int) -> int:\n    return a + b",
        );
        expect(copyBtn).toHaveTextContent("Copied!");
      });
    });
  });
});
