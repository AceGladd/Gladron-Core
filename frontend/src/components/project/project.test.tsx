import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  analysis as analysisApi,
  projects as projectsApi,
  workspace as workspaceApi,
} from "../../api/endpoints";
import { ApiError } from "../../api/client";
import type {
  AnalysisState,
  FolderInspection,
  ProjectItem,
} from "../../api/types";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { AnalysisApproval } from "./AnalysisApproval";
import { ProjectHub } from "./ProjectHub";

function makeInspection(overrides: Partial<FolderInspection> = {}): FolderInspection {
  return {
    exists: true,
    is_empty: false,
    file_count: 15,
    truncated: false,
    has_git: false,
    languages: { Python: 12, TypeScript: 3 },
    manifests: ["pyproject.toml"],
    size_bytes: 4096,
    requires_approval: true,
    ...overrides,
  };
}

function makeAnalysis(
  status: AnalysisState["status"],
  overrides: Partial<AnalysisState> = {},
): AnalysisState {
  return {
    status,
    inspection: makeInspection({ has_git: true }),
    summary_markdown: null,
    error_code: null,
    ...overrides,
  };
}

function makeProject(overrides: Partial<ProjectItem> = {}): ProjectItem {
  return {
    id: "p1",
    name: "Alpha",
    repo_path: "C:/work/alpha",
    base_branch: "main",
    created_at: "2026-11-10T00:00:00.000Z",
    onboarding_status: "ready",
    is_existing_codebase: false,
    ...overrides,
  };
}

beforeEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.spyOn(useRunStore.getState(), "loadState").mockResolvedValue();
  useProjectsStore.getState().stopAnalysisPolling();
  useProjectsStore.setState({
    projects: [],
    activeProjectId: null,
    analysis: {},
    loading: false,
    error: null,
  });
});

afterEach(() => {
  useProjectsStore.getState().stopAnalysisPolling();
  vi.useRealTimers();
  vi.restoreAllMocks();
  cleanup();
});

describe("ProjectHub", () => {
  it("inspects an empty folder after the debounce and opens chat on create", async () => {
    vi.useFakeTimers();
    const inspectSpy = vi
      .spyOn(workspaceApi, "inspect")
      .mockResolvedValue(makeInspection({ is_empty: true, file_count: 0, languages: {}, manifests: [] }));
    const createSpy = vi
      .spyOn(projectsApi, "create")
      .mockResolvedValue(makeProject({ onboarding_status: "ready" }));
    const approveSpy = vi.spyOn(analysisApi, "approve");
    const onOpenChat = vi.fn();

    render(<ProjectHub onOpenChat={onOpenChat} />);

    fireEvent.change(screen.getByLabelText("Project name"), {
      target: { value: "Alpha" },
    });
    fireEvent.change(screen.getByLabelText("Folder"), {
      target: { value: "C:/work/alpha" },
    });

    expect(inspectSpy).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });

    expect(inspectSpy).toHaveBeenCalledWith("C:/work/alpha");
    expect(screen.getByTestId("inspection-summary")).toHaveTextContent(
      "Empty folder — a new project; the chat opens right away",
    );
    expect(screen.getByLabelText("Base branch")).toHaveValue("main");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Create project" }));
      await Promise.resolve();
    });

    expect(createSpy).toHaveBeenCalledWith({
      name: "Alpha",
      repo_path: "C:/work/alpha",
      base_branch: "main",
    });
    expect(onOpenChat).toHaveBeenCalledWith("p1");
    expect(approveSpy).not.toHaveBeenCalled();
    expect(screen.queryByTestId("analysis-approval")).not.toBeInTheDocument();
  });

  it("shows the existing-code summary, prefills the git branch, and never approves automatically", async () => {
    vi.useFakeTimers();
    vi.spyOn(workspaceApi, "inspect").mockResolvedValue(
      makeInspection({
        is_empty: false,
        file_count: 15,
        has_git: false,
        languages: { Python: 12, TypeScript: 3 },
        manifests: ["pyproject.toml"],
        ...({ git_branch: "develop" } as object),
      }),
    );
    vi.spyOn(projectsApi, "create").mockResolvedValue(
      makeProject({ onboarding_status: "pending_approval", is_existing_codebase: true }),
    );
    const getSpy = vi
      .spyOn(analysisApi, "get")
      .mockResolvedValue(makeAnalysis("pending_approval", { inspection: makeInspection() }));
    const approveSpy = vi
      .spyOn(analysisApi, "approve")
      .mockResolvedValue({ status: "analyzing" });
    const onOpenChat = vi.fn();

    render(<ProjectHub onOpenChat={onOpenChat} />);
    fireEvent.change(screen.getByLabelText("Project name"), {
      target: { value: "Alpha" },
    });
    fireEvent.change(screen.getByLabelText("Folder"), {
      target: { value: "C:/work/alpha" },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });

    expect(screen.getByTestId("inspection-summary")).toHaveTextContent(
      "Existing code base — 15 files · Python, TypeScript · pyproject.toml; analysis will ask for your approval",
    );
    expect(screen.getByLabelText("Base branch")).toHaveValue("develop");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Create project" }));
      await Promise.resolve();
    });

    expect(getSpy).toHaveBeenCalledWith("p1");
    expect(approveSpy).not.toHaveBeenCalled();
    expect(onOpenChat).not.toHaveBeenCalled();
    expect(screen.getByTestId("analysis-approval")).toBeInTheDocument();
    expect(screen.getByText(/your files are not\s+modified/)).toBeInTheDocument();

    fireEvent.click(screen.getByLabelText("Initialize git repository"));
    expect(screen.getByLabelText("Create initial commit")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Create initial commit"));

    getSpy.mockResolvedValue(makeAnalysis("analyzing"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Approve & analyze/ }));
      await Promise.resolve();
    });

    expect(approveSpy).toHaveBeenCalledWith("p1", {
      init_git: true,
      initial_commit: true,
    });
  });

  it("offers to allow a folder outside the allowed roots and re-inspects after adding", async () => {
    vi.useFakeTimers();
    const inspectSpy = vi
      .spyOn(workspaceApi, "inspect")
      .mockRejectedValueOnce(
        new ApiError(400, "PATH_ESCAPE", "Resolved path is outside allowed roots"),
      )
      .mockResolvedValue(makeInspection({ is_empty: true, file_count: 0 }));
    const addRootSpy = vi
      .spyOn(workspaceApi, "addRoot")
      .mockResolvedValue({ added: "D:/elsewhere", roots: ["D:/elsewhere"] });

    render(<ProjectHub />);
    fireEvent.change(screen.getByLabelText("Folder"), {
      target: { value: "D:/elsewhere" },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });

    expect(inspectSpy).toHaveBeenCalledWith("D:/elsewhere");
    expect(screen.getByTestId("outside-root")).toHaveTextContent("D:/elsewhere");
    expect(screen.getByRole("button", { name: "Create project" })).toBeDisabled();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Allow this folder" }));
      await Promise.resolve();
    });

    expect(addRootSpy).toHaveBeenCalledWith("D:/elsewhere");
    expect(screen.queryByTestId("outside-root")).not.toBeInTheDocument();
    expect(screen.getByTestId("inspection-summary")).toHaveTextContent(
      "Empty folder — a new project",
    );
  });
});

describe("AnalysisApproval", () => {
  it("moves from approval to analyzing to ready and stops polling", async () => {
    vi.useFakeTimers();
    useProjectsStore.setState({
      analysis: { p1: makeAnalysis("pending_approval") },
    });
    const approveSpy = vi
      .spyOn(analysisApi, "approve")
      .mockResolvedValue({ status: "analyzing" });
    const getSpy = vi
      .spyOn(analysisApi, "get")
      .mockResolvedValueOnce(makeAnalysis("analyzing"))
      .mockResolvedValueOnce(
        makeAnalysis("ready", {
          summary_markdown: "# Project Analysis\n\nAll good here.",
        }),
      );
    const onOpenChat = vi.fn();

    render(<AnalysisApproval projectId="p1" onOpenChat={onOpenChat} />);
    expect(screen.queryByLabelText("Initialize git repository")).not.toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByTestId("approve-analysis"));
      await Promise.resolve();
    });

    expect(approveSpy).toHaveBeenCalledWith("p1", {
      init_git: false,
      initial_commit: false,
    });
    expect(screen.getByTestId("analysis-progress")).toHaveTextContent(
      "Analyzing project…",
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });

    expect(getSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("analysis-summary")).toHaveTextContent("All good here.");

    fireEvent.click(screen.getByTestId("open-chat"));
    expect(onOpenChat).toHaveBeenCalledWith("p1");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(getSpy).toHaveBeenCalledTimes(2);
  });

  it("shows the failure and retries the analysis", async () => {
    vi.useFakeTimers();
    useProjectsStore.setState({
      analysis: { p1: makeAnalysis("failed", { error_code: "OS_ERROR" }) },
    });
    const approveSpy = vi
      .spyOn(analysisApi, "approve")
      .mockResolvedValue({ status: "analyzing" });
    vi.spyOn(analysisApi, "get").mockResolvedValue(makeAnalysis("analyzing"));

    render(<AnalysisApproval projectId="p1" />);
    expect(screen.getByTestId("analysis-error")).toHaveTextContent("OS_ERROR");

    await act(async () => {
      fireEvent.click(screen.getByTestId("retry-analysis"));
      await Promise.resolve();
    });

    expect(approveSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("analysis-progress")).toBeInTheDocument();
  });

  it("keeps the git options hidden when the folder already has a repository", () => {
    useProjectsStore.setState({
      analysis: {
        p1: makeAnalysis("pending_approval", {
          inspection: makeInspection({ has_git: true }),
        }),
      },
    });
    render(<AnalysisApproval projectId="p1" />);

    expect(screen.queryByLabelText("Initialize git repository")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Not now" })).toBeInTheDocument();
  });
});
