import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  chats as chatsApi,
  projects as projectsApi,
  vault as vaultApi,
} from "./api/endpoints";
import { clearRecentUiEvents, getRecentUiEvents } from "./api/uiLogger";
import { App } from "./App";
import { useChatsStore } from "./store/chats";
import { useProjectsStore } from "./store/projects";
import { useRunStore } from "./store/run";
import { useSessionStore } from "./store/session";
import { useSettingsStore } from "./store/settings";

const PROJECT = {
  id: "p1",
  name: "Alpha",
  repo_path: "C:/work/alpha",
  base_branch: "main",
  created_at: "2026-11-10T00:00:00.000Z",
  onboarding_status: "ready",
  is_existing_codebase: false,
};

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
  });
}

beforeEach(() => {
  resetStores();
  vi.spyOn(useSessionStore.getState(), "connectStream").mockResolvedValue();
  vi.spyOn(useRunStore.getState(), "loadState").mockResolvedValue();
  vi.spyOn(vaultApi, "list").mockResolvedValue(["llm.openai"]);
  vi.spyOn(chatsApi, "list").mockResolvedValue([]);
  vi.spyOn(chatsApi, "messages").mockResolvedValue([]);
  vi.spyOn(projectsApi, "list").mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("App project-first assembly", () => {
  it("renders only the project hub when no project is active and disables project views", async () => {
    render(<App />);

    expect(await screen.findByTestId("project-hub")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-workspace")).not.toBeInTheDocument();

    expect(screen.getByRole("button", { name: "Explorer" })).not.toBeDisabled();
    expect(screen.getByRole("button", { name: "Chat" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Settings" })).not.toBeDisabled();
  });

  it("renders the chat view for an active project", async () => {
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);

    render(<App />);

    expect(await screen.findByText("Chat Screen")).toBeInTheDocument();
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Chat" })).toHaveAttribute(
      "aria-current",
      "page",
    );
  });

  it("switches views from the activity bar and resolves lazy screens", async () => {
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);

    render(<App />);
    await screen.findByText("Chat Screen");

    fireEvent.click(screen.getByRole("button", { name: "Pipeline" }));

    expect(await screen.findByText("Pipeline Screen")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByTestId("view-skeleton")).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Brain" }));
    expect(await screen.findByText("Brain Screen")).toBeInTheDocument();
  });

  it("opens Settings on Models from the top-bar model pill", async () => {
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

    fireEvent.click(screen.getByTestId("model-pill"));

    expect(await screen.findByTestId("models-panel")).toBeInTheDocument();
    expect(screen.getByTestId("settings-modal")).toBeInTheDocument();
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

  it("switches Conversation, Plan Review, and Project Inception sub-tabs without stacking all three", async () => {
    clearRecentUiEvents();
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: "p1" });
    vi.spyOn(projectsApi, "list").mockResolvedValue([PROJECT]);

    render(<App />);
    await screen.findByText("Chat Screen");

    const subtabs = screen.getByTestId("chat-workspace-subtabs");
    expect(subtabs).toBeInTheDocument();

    const conversationTab = screen.getByTestId("subtab-conversation");
    const planTab = screen.getByTestId("subtab-plan");
    const inceptionTab = screen.getByTestId("subtab-inception");

    expect(conversationTab).toHaveAttribute("aria-selected", "true");
    expect(planTab).toHaveAttribute("aria-selected", "false");
    expect(inceptionTab).toHaveAttribute("aria-selected", "false");
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
    expect(screen.queryByText("Proposed Architecture Plan")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("navigation", { name: "Inception process steps" }),
    ).not.toBeInTheDocument();

    fireEvent.click(planTab);
    expect(planTab).toHaveAttribute("aria-selected", "true");
    expect(conversationTab).toHaveAttribute("aria-selected", "false");
    expect(screen.getByText("Proposed Architecture Plan")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-workspace")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("navigation", { name: "Inception process steps" }),
    ).not.toBeInTheDocument();

    fireEvent.click(inceptionTab);
    expect(inceptionTab).toHaveAttribute("aria-selected", "true");
    expect(planTab).toHaveAttribute("aria-selected", "false");
    expect(
      screen.getByRole("navigation", { name: "Inception process steps" }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("chat-workspace")).not.toBeInTheDocument();
    expect(screen.queryByText("Proposed Architecture Plan")).not.toBeInTheDocument();

    fireEvent.click(conversationTab);
    expect(screen.getByTestId("chat-workspace")).toBeInTheDocument();
    expect(
      screen.queryByRole("navigation", { name: "Inception process steps" }),
    ).not.toBeInTheDocument();

    const subtabLogs = getRecentUiEvents().filter((ev) => ev.category === "app.subtab");
    expect(subtabLogs).toHaveLength(3);
  });
});
