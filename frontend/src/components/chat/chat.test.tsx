import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  chats as chatsApi,
  planning as planningApi,
} from "../../api/endpoints";
import type { ChatMessage, ChatSession } from "../../api/types";
import { clearRecentUiEvents, getRecentUiEvents } from "../../api/uiLogger";
import { useChatsStore } from "../../store/chats";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { ChatPane, playAgentDoneSound } from "./ChatPane";
import { ChatWorkspace } from "./ChatWorkspace";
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

afterEach(() => {
  cleanup();
  clearRecentUiEvents();
  vi.restoreAllMocks();
});

describe("ChatPane (chat workspace, approval, and specification drawer)", () => {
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
    vi.spyOn(chatsApi, "list").mockResolvedValue([]);
    vi.spyOn(chatsApi, "messages").mockResolvedValue([]);
  });

  describe("Report Upload Size and Type Limits", () => {
    it("rejects files exceeding 2 MB with an error message", () => {
      render(<ChatPane projectId="p1" />);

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

      fireEvent.click(screen.getByRole("button", { name: "Decompose" }));

      const alert = await screen.findByTestId("chat-action-error");
      expect(alert).toHaveTextContent("Backend validation failed");

      fireEvent.click(screen.getByRole("button", { name: /Specification & rules/ }));
      expect(screen.queryByTestId("spec-drawer")).not.toBeInTheDocument();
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

  describe("Workspace shell and drawer", () => {
    it("removes the legacy caption and renders the chat workspace", () => {
      render(<ChatPane projectId="p1" />);

      expect(screen.queryByText("Report and Corrections Console")).not.toBeInTheDocument();
      expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
      expect(screen.getByTestId("spec-drawer")).toBeInTheDocument();
    });

    it("collapses and reopens the specification drawer", () => {
      render(<ChatPane projectId="p1" />);

      fireEvent.click(screen.getByRole("button", { name: /Specification & rules/ }));
      expect(screen.queryByTestId("spec-drawer")).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: /Specification & rules/ }));
      expect(screen.getByTestId("spec-drawer")).toBeInTheDocument();
    });

    it("renders ProjectHub when no project is selected", () => {
      useProjectsStore.setState({ activeProjectId: null });
      render(<ChatPane projectId={null} />);

      expect(screen.getByTestId("project-hub")).toBeInTheDocument();
      expect(screen.queryByTestId("chat-workspace")).not.toBeInTheDocument();
    });

    it("renders the approval card above the workspace for pending projects", () => {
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

      expect(screen.getByTestId("analysis-approval")).toBeInTheDocument();
      expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /Approve & analyze/ })).toBeInTheDocument();
    });

    it("renders malicious markdown strings safely without creating hostile elements", () => {
      render(<ChatPane projectId="p1" />);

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
  });

  it("keeps two projects with two chats isolated", async () => {
    mockConversations();

    const { rerender } = render(<ChatWorkspace projectId="p1" />);
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "Alpha chat" })).toBeInTheDocument();
    });
    expect(screen.getByText("hello from alpha")).toBeInTheDocument();

    rerender(<ChatWorkspace projectId="p2" />);
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "Beta chat" })).toBeInTheDocument();
    });
    expect(screen.getByText("hello from beta")).toBeInTheDocument();
    expect(screen.queryByText("hello from alpha")).not.toBeInTheDocument();

    const state = useChatsStore.getState().byProject;
    expect(state.p1?.sessions.map((session) => session.id)).toEqual(["c1", "c2"]);
    expect(state.p2?.sessions.map((session) => session.id)).toEqual(["c3", "c4"]);
    expect(state.p1?.messages.c1?.[0]?.content).toBe("hello from alpha");
    expect(state.p2?.messages.c3?.[0]?.content).toBe("hello from beta");
  });

  it("supports Ctrl+T, Ctrl+Tab, Ctrl+W, and F2 rename shortcuts", async () => {
    mockConversations();
    const createSpy = vi
      .spyOn(chatsApi, "create")
      .mockResolvedValue(chatSession("c4", "New chat"));
    const removeSpy = vi
      .spyOn(chatsApi, "remove")
      .mockResolvedValue({ deleted: true });
    const renameSpy = vi
      .spyOn(chatsApi, "rename")
      .mockResolvedValue(chatSession("c1", "Renamed chat"));

    render(<ChatWorkspace projectId="p1" />);
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "Alpha chat" })).toBeInTheDocument();
    });

    fireEvent.keyDown(window, { key: "t", ctrlKey: true });
    await waitFor(() => {
      expect(createSpy).toHaveBeenCalledWith("p1", undefined);
    });

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "New chat" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
    });

    fireEvent.keyDown(window, { key: "w", ctrlKey: true });
    await waitFor(() => {
      expect(removeSpy).toHaveBeenCalledWith("p1", "c4");
    });

    fireEvent.keyDown(window, { key: "Tab", ctrlKey: true });
    await waitFor(() => {
      expect(useChatsStore.getState().byProject.p1?.activeId).toBe("c2");
    });

    const alphaTab = screen.getByRole("tab", { name: "Alpha chat" });
    alphaTab.focus();
    fireEvent.keyDown(alphaTab, { key: "F2" });
    const renameInput = screen.getByLabelText("Rename chat");
    fireEvent.change(renameInput, { target: { value: "Renamed chat" } });
    fireEvent.keyDown(renameInput, { key: "Enter" });

    await waitFor(() => {
      expect(renameSpy).toHaveBeenCalledWith("p1", "c1", "Renamed chat");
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
      expect(screen.getByRole("tab", { name: "Alpha chat" })).toBeInTheDocument();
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
    expect(screen.getByText("model-b")).toBeInTheDocument();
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
      expect(screen.getByRole("tab", { name: "Alpha chat" })).toBeInTheDocument();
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
});
