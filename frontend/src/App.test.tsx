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
  doctor as doctorApi,
  llm as llmApi,
  memory as memoryApi,
  projects as projectsApi,
  vault as vaultApi,
} from "./api/endpoints";
import { App } from "./App";
import { useProjectsStore } from "./store/projects";
import { useSessionStore } from "./store/session";
import { useSettingsStore } from "./store/settings";

const PROJECT = {
  id: "p1",
  name: "Alpha",
  repo_path: "C:/work/alpha",
  base_branch: "main",
  created_at: "2026-12-01T00:00:00.000Z",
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
  useSettingsStore.setState({
    vaultKeys: [{ name: "llm.gemini", hasValue: true }],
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
}

beforeEach(() => {
  settingsCrashControl.shouldThrow = false;
  window.history.replaceState(null, "", "/");
  resetStores();
  vi.spyOn(useSessionStore.getState(), "connectStream").mockResolvedValue();
  vi.spyOn(projectsApi, "list").mockResolvedValue([]);
  vi.spyOn(vaultApi, "list").mockResolvedValue(["llm.gemini"]);
  vi.spyOn(llmApi, "catalog").mockResolvedValue({ brands: [], models: [] });
  vi.spyOn(memoryApi, "brainTree").mockResolvedValue({ files: [] });
  vi.spyOn(doctorApi, "getLatestDeepScan").mockResolvedValue(null);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Gladron v2 App shell", () => {
  it("renders ProjectHub when no projects exist", () => {
    render(<App />);
    expect(screen.getByTestId("project-hub")).toBeInTheDocument();
  });

  it("opens SettingsModal and isolates crashes with PanelErrorBoundary", async () => {
    useProjectsStore.setState({ projects: [PROJECT], activeProjectId: PROJECT.id });
    settingsCrashControl.shouldThrow = true;

    const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
    render(<App />);
    fireEvent.click(screen.getByRole("button", { name: /Settings/i }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent("Settings modal failed to render");
    });
    consoleErrorSpy.mockRestore();
  });

  it("renders MiniWidget on /mini route", () => {
    window.history.replaceState(null, "", "/mini");
    render(<App />);
    expect(screen.getByTestId("mini-widget")).toBeInTheDocument();
  });
});
