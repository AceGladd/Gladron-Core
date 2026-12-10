import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  codemap as codemapApi,
  control as controlApi,
  doctor as doctorApi,
  llm as llmApi,
  projects as projectsApi,
  vault as vaultApi,
  workers as workersApi,
} from "../../api/endpoints";
import { useChatsStore } from "../../store/chats";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import type { CatalogResponse, CliToolEntry, RouteEntry } from "../../api/types";
import {
  MiniWidget,
  Onboarding,
  SettingsModal,
  validateCustomEndpoint,
} from "./SettingsModal";
import { ModelsPanel, TIER_METADATA } from "./ModelsPanel";

// Polyfill native HTMLDialogElement methods and Clipboard for JSDOM
beforeAll(() => {
  if (typeof HTMLDialogElement !== "undefined") {
    HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    };
    HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
      this.removeAttribute("open");
    };
  }

  if (typeof navigator !== "undefined" && !navigator.clipboard) {
    Object.assign(navigator, {
      clipboard: {
        writeText: vi.fn().mockResolvedValue(undefined),
      },
    });
  }
});

describe("SettingsModal, Onboarding, and MiniWidget", () => {
  beforeEach(() => {
    // Reset Zustand stores
    useSettingsStore.setState({
      vaultKeys: [{ name: "openai", hasValue: true }],
      models: ["gpt-4o", "claude-3-5-sonnet", "llama-3.3-70b"],
      routes: {
        chat: { provider: "anthropic", model: "claude-3-5-sonnet" },
      },
      privacy: { local_only: false, acknowledged_providers: ["gemini"] },
      budget: { spent_today: 0.5, budget: 5.0, remaining: 4.5, share_used: 0.1, warn: false },
      workersProbe: {
        "claude-worker": { name: "claude-worker", ok: true, detail: "Claude 3.5 Ready", version: "1.2" },
        "gemini-worker": { name: "gemini-worker", ok: false, detail: "Missing API token" },
      },
      workersPriority: ["claude-worker", "gemini-worker"],
      hooksStatus: { installed: true, ok: true },
      uiMode: "focus",
      theme: "dark",
      defaultExecutionPolicy: "manual",
      showExtraProviders: true,
      securityGatesEnabled: true,
      advancedWorkspaceEnabled: true,
      doctorFixing: false,
      doctorFixOutcomes: [],
      doctorResults: {
        ok: true,
        checks: [
          { check: "python_runtime", status: "OK", cause: "", fix_command: "" },
          { check: "ripgrep_tool", status: "WARN", cause: "Version is outdated", fix_command: "winget install BurntSushi.ripgrep.MSVC" },
        ],
      },
    });

    useProjectsStore.setState({
      projects: [{ id: "p1", name: "test-proj", repo_path: "C:/test", base_branch: "master", created_at: "2026-11-08" }],
      activeProjectId: "p1",
    });

    useRunStore.setState({
      byProject: {
        p1: {
          runState: "RUNNING",
          runVersion: 1,
          currentModuleId: "m1",
          autoPilot: false,
          pause: null,
          modules: [
            { id: "m1", order_index: 0, title: "Auth Framework", status: "RUNNING", code_attempts: 2, kind: "CODE" },
          ],
          attempts: {},
          lastEventSeq: 1,
          pendingDecisions: [],
        },
      },
    });

    // Mock endpoints
    vi.spyOn(vaultApi, "put").mockResolvedValue({ ok: true });
    vi.spyOn(vaultApi, "delete").mockResolvedValue({ ok: true });
    vi.spyOn(vaultApi, "list").mockResolvedValue(["openai"]);
    vi.spyOn(llmApi, "test").mockResolvedValue({ ok: true, response: "pong" });
    vi.spyOn(llmApi, "putPrivacy").mockResolvedValue({ local_only: true, acknowledged_providers: ["gemini"] });
    vi.spyOn(workersApi, "putPriority").mockResolvedValue({ ok: true });
    vi.spyOn(workersApi, "installHooks").mockResolvedValue({ ok: true });
    vi.spyOn(doctorApi, "diagnose").mockResolvedValue({
      ok: true,
      checks: [
        { check: "python_runtime", status: "OK", cause: "", fix_command: "" },
        { check: "ripgrep_tool", status: "WARN", cause: "Version is outdated", fix_command: "winget install BurntSushi.ripgrep.MSVC" },
      ],
    });
    vi.spyOn(controlApi, "send").mockResolvedValue({ ok: true, state: "STOPPED", message: "ok" });
    vi.spyOn(codemapApi, "refresh").mockResolvedValue({ ok: true });
    vi.spyOn(projectsApi, "create").mockResolvedValue({
      id: "p2",
      name: "starter-project",
      repo_path: "C:/new",
      base_branch: "main",
      created_at: "2026-11-08",
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // ==========================================================================
  // Providers Tab & Secret Masking Tests
  // ==========================================================================

  describe("Providers and Secret Masking", () => {
    it("key input is a password field with autocomplete='off' and spellcheck=false", () => {
      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

      const groqRow = screen.getByTestId("provider-row-groq");
      const setKeyBtn = within(groqRow).getByRole("button", { name: /set key|replace key/i });
      fireEvent.click(setKeyBtn);

      const passwordInput = screen.getByLabelText("API key for groq");
      expect(passwordInput).toBeInTheDocument();
      expect(passwordInput).toHaveAttribute("type", "password");
      expect(passwordInput).toHaveAttribute("autocomplete", "off");
      expect(passwordInput).toHaveAttribute("spellcheck", "false");
    });

    it("after submit the input is gone and the secret string appears nowhere in DOM nor in store state", async () => {
      const SECRET_KEY = "sk-super-secret-vault-token-xyz-9876";

      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

      const groqRow = screen.getByTestId("provider-row-groq");
      const setKeyBtn = within(groqRow).getByRole("button", { name: /set key|replace key/i });
      fireEvent.click(setKeyBtn);

      const passwordInput = screen.getByLabelText("API key for groq");
      fireEvent.change(passwordInput, { target: { value: SECRET_KEY } });

      const saveBtn = screen.getByRole("button", { name: "Save" });
      fireEvent.click(saveBtn);

      // Input is unmounted immediately
      await waitFor(() => {
        expect(screen.queryByLabelText("API key for groq")).toBeNull();
      });

      // Strict security assertion: secret string does not exist anywhere in DOM
      expect(document.body.innerHTML).not.toContain(SECRET_KEY);

      // Strict security assertion: secret string does not exist in store state
      const stateJson = JSON.stringify(useSettingsStore.getState());
      expect(stateJson).not.toContain(SECRET_KEY);
    });

    it("masked state is shown when key exists and 'not set' when key is missing", () => {
      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

      // openai has key configured
      expect(screen.getByTestId("key-state-openai")).toHaveTextContent("••••••••••••");

      // anthropic does not have key configured
      expect(screen.getByTestId("key-state-anthropic")).toHaveTextContent("not set");
    });

    it("test connection result renders latency without raw provider error text", async () => {
      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

      const openaiRow = screen.getByTestId("provider-row-openai");
      const testBtn = within(openaiRow).getByRole("button", { name: "Test connection" });
      fireEvent.click(testBtn);

      await waitFor(() => {
        expect(screen.getByTestId("test-result-openai")).toBeInTheDocument();
      });

      const resultText = screen.getByTestId("test-result-openai").textContent ?? "";
      expect(resultText).toMatch(/OK \(\d+ms\)/);
      // Raw error response is never leaked
      expect(openaiRow.textContent).not.toContain("raw-error-secret");
    });

    it("delete opens confirmation modal and confirms key deletion", async () => {
      const deleteSpy = vi.spyOn(useSettingsStore.getState(), "deleteKey");

      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

      const openaiRow = screen.getByTestId("provider-row-openai");
      const deleteBtn = within(openaiRow).getByRole("button", { name: "Delete" });
      fireEvent.click(deleteBtn);

      // Confirm modal opens
      expect(screen.getByText("Delete Provider API Key?")).toBeInTheDocument();

      const confirmDeleteBtn = screen.getByRole("button", { name: "Delete key" });
      fireEvent.click(confirmDeleteBtn);

      await waitFor(() => {
        expect(deleteSpy).toHaveBeenCalledWith("openai");
      });
    });
  });

  // ==========================================================================
  // Custom Endpoint Validation Matrix
  // ==========================================================================

  describe("Custom Endpoint Validation Matrix", () => {
    it("valid loopback URL without confirmedRemote passes validation", () => {
      const res = validateCustomEndpoint({
        name: "my-local-runner",
        baseUrl: "http://localhost:11434/v1",
        keyless: true,
      });
      expect(res.valid).toBe(true);
      expect(res.errors).toEqual({});
    });

    it("non-loopback URL with HTTP fails with HTTPS requirement", () => {
      const res = validateCustomEndpoint({
        name: "my-remote",
        baseUrl: "http://api.remote-llm.com/v1",
        confirmedRemote: true,
      });
      expect(res.valid).toBe(false);
      expect(res.errors["baseUrl"]).toBe("Non-loopback URL must use HTTPS");
    });

    it("URL with credentials fails", () => {
      const res = validateCustomEndpoint({
        name: "cred-endpoint",
        baseUrl: "https://user:password@api.remote.com/v1",
        confirmedRemote: true,
      });
      expect(res.valid).toBe(false);
      expect(res.errors["baseUrl"]).toBe("URL must not contain user credentials");
    });

    it("URL with query parameters fails", () => {
      const res = validateCustomEndpoint({
        name: "query-endpoint",
        baseUrl: "https://api.remote.com/v1?token=12345",
        confirmedRemote: true,
      });
      expect(res.valid).toBe(false);
      expect(res.errors["baseUrl"]).toBe("URL must not contain query parameters");
    });

    it("non-loopback without confirmedRemote fails", () => {
      const res = validateCustomEndpoint({
        name: "unconfirmed-remote",
        baseUrl: "https://api.remote.com/v1",
        confirmedRemote: false,
      });
      expect(res.valid).toBe(false);
      expect(res.errors["confirmedRemote"]).toBe(
        "Must confirm sending data to a remote server that is not this computer"
      );
    });

    it("name regex violations and built-in name collision fail", () => {
      // Starts with number
      const res1 = validateCustomEndpoint({
        name: "123invalid",
        baseUrl: "http://localhost:8000/v1",
      });
      expect(res1.valid).toBe(false);
      expect(res1.errors["name"]).toContain("Name must match");

      // Collides with built-in openai
      const res2 = validateCustomEndpoint({
        name: "openai",
        baseUrl: "http://localhost:8000/v1",
      });
      expect(res2.valid).toBe(false);
      expect(res2.errors["name"]).toContain("collides with built-in provider");
    });

    it("note displayed when custom endpoint API is absent in OpenAPI", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="custom"
          hasCustomEndpointApi={false}
        />
      );

      expect(screen.getByTestId("custom-endpoint-note")).toHaveTextContent(
        "Custom endpoint registration is not exposed via OpenAPI."
      );
    });
  });

  // ==========================================================================
  // Models, Routing & Privacy
  // ==========================================================================

  describe("Models, Routing & Privacy", () => {
    it("privacy switches call savePrivacy on change", async () => {
      const savePrivacySpy = vi.spyOn(useSettingsStore.getState(), "savePrivacy");

      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="models"
          projectId="p1"
        />
      );

      // Local-only switch
      const localSwitch = screen.getByTestId("local-only-switch");
      fireEvent.click(localSwitch);

      await waitFor(() => {
        expect(savePrivacySpy).toHaveBeenCalledWith("p1", expect.objectContaining({ local_only: true }));
      });

      // Acknowledged provider checkbox
      const groqCheckbox = screen.getByTestId("ack-groq");
      fireEvent.click(groqCheckbox);

      await waitFor(() => {
        const lastCall = savePrivacySpy.mock.lastCall;
        expect(lastCall?.[0]).toBe("p1");
        expect(lastCall?.[1].acknowledged_providers).toContain("gemini");
        expect(lastCall?.[1].acknowledged_providers).toContain("groq");
      });
    });
  });

  // ==========================================================================
  // Workers & Hooks
  // ==========================================================================

  describe("Workers Priority and Probes", () => {
    it("worker priority reordering moves items and calls saveWorkersPriority", async () => {
      const savePrioritySpy = vi.spyOn(useSettingsStore.getState(), "saveWorkersPriority");

      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="workers"
        />
      );

      const moveDownBtn = screen.getByRole("button", { name: "Move claude-worker down" });
      fireEvent.click(moveDownBtn);

      await waitFor(() => {
        expect(savePrioritySpy).toHaveBeenCalledWith(["gemini-worker", "claude-worker"]);
      });
    });

    it("renders live probe status per adapter with detail text and version", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="workers"
        />
      );

      const claudeProbe = screen.getByTestId("probe-card-claude-worker");
      expect(claudeProbe).toHaveTextContent("OK");
      expect(claudeProbe).toHaveTextContent("Claude 3.5 Ready");
      expect(claudeProbe).toHaveTextContent("v1.2");

      const geminiProbe = screen.getByTestId("probe-card-gemini-worker");
      expect(geminiProbe).toHaveTextContent("FAIL");
      expect(geminiProbe).toHaveTextContent("Missing API token");
    });

    it("normalizes non-array workersPriority values without crashing the Workers tab", async () => {
      useSettingsStore.setState({
        workersPriority: { priority: ["codex", "opencode"] } as unknown as string[],
      });
      vi.spyOn(workersApi, "priority").mockResolvedValueOnce(
        { priority: ["claude_code", "codex"] } as unknown as string[],
      );

      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="workers" />);

      expect(screen.getByTestId("tab-workers")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Move codex down" })).toBeInTheDocument();

      await useSettingsStore.getState().loadWorkersPriority();
      expect(useSettingsStore.getState().workersPriority).toEqual([
        "claude_code",
        "codex",
      ]);
    });

    it("renders Installed / Not installed from backend hooks array and skips hooksStatus when no project is active", () => {
      useSettingsStore.setState({
        hooksStatus: {
          hooks: [
            { name: "pre-commit", installed: true, managed: true, has_backup: false },
          ],
          git_initialized: true,
        },
      });
      const { rerender } = render(
        <SettingsModal open={true} onClose={vi.fn()} defaultTab="workers" />,
      );
      expect(screen.getByTestId("hooks-status")).toHaveTextContent("Installed");

      useSettingsStore.setState({
        hooksStatus: {
          hooks: [
            { name: "pre-commit", installed: false, managed: false, has_backup: false },
          ],
          git_initialized: false,
        },
      });
      rerender(<SettingsModal open={true} onClose={vi.fn()} defaultTab="workers" />);
      expect(screen.getByTestId("hooks-status")).toHaveTextContent("Not installed");

      cleanup();
      useProjectsStore.setState({ projects: [], activeProjectId: null });
      useSettingsStore.setState({ hooksStatus: null });
      const loadHooksSpy = vi
        .spyOn(useSettingsStore.getState(), "loadHooksStatus")
        .mockResolvedValue();

      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="workers" />);

      expect(loadHooksSpy).not.toHaveBeenCalled();
      expect(
        screen.getByRole("button", { name: "Install/Repair hooks" }),
      ).toBeDisabled();
      expect(screen.getByRole("button", { name: "Remove hooks" })).toBeDisabled();
    });

    it("skips project-scoped /llm/* requests with 'default' when no project is active", () => {
      useProjectsStore.setState({ projects: [], activeProjectId: null });
      const loadRoutesSpy = vi
        .spyOn(useSettingsStore.getState(), "loadRoutes")
        .mockResolvedValue();
      const loadPrivacySpy = vi
        .spyOn(useSettingsStore.getState(), "loadPrivacy")
        .mockResolvedValue();
      const loadUsageSpy = vi
        .spyOn(useSettingsStore.getState(), "loadUsage")
        .mockResolvedValue();
      const loadBudgetSpy = vi
        .spyOn(useSettingsStore.getState(), "loadBudget")
        .mockResolvedValue();

      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="models" />);
      expect(screen.queryByTestId("settings-nav-budget")).toBeNull();
      fireEvent.click(screen.getByTestId("settings-nav-general"));

      expect(loadRoutesSpy).not.toHaveBeenCalled();
      expect(loadPrivacySpy).not.toHaveBeenCalled();
      expect(loadUsageSpy).not.toHaveBeenCalled();
      expect(loadBudgetSpy).not.toHaveBeenCalled();
    });
  });

  // ==========================================================================
  // General & Appearance, Project Permissions & Stage Routing
  // ==========================================================================

  describe("General, Appearance, and Project Permissions", () => {
    it("switches Interface Layout, execution policy, and theme in General & Appearance without a Budget tab", () => {
      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="general" />);

      expect(screen.queryByTestId("settings-nav-budget")).toBeNull();
      expect(screen.getByTestId("tab-general")).toBeInTheDocument();

      expect(screen.queryByTestId("interface-layout-selector")).toBeNull();

      fireEvent.click(screen.getByTestId("policy-card-turbo"));
      expect(useSettingsStore.getState().defaultExecutionPolicy).toBe("turbo");
      fireEvent.click(screen.getByTestId("policy-card-manual"));
      expect(useSettingsStore.getState().defaultExecutionPolicy).toBe("manual");

      fireEvent.click(screen.getByTestId("theme-option-dark"));
      expect(useSettingsStore.getState().theme).toBe("dark");
    });

    it("safety modes are read-only with source 'set in policy.toml' when no endpoint exists", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="project"
          hasSafetyModesApi={false}
        />
      );

      expect(screen.getByText("set in policy.toml")).toBeInTheDocument();
      expect(screen.getByTestId("safety-readonly-panel")).toHaveTextContent("off");
      expect(screen.getByTestId("safety-readonly-panel")).toHaveTextContent("advisory");
      expect(screen.queryByTestId("safety-controls-panel")).toBeNull();
    });

    it("project permissions and safety controls render when endpoint exists", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="project"
          hasSafetyModesApi={true}
        />
      );

      expect(screen.getByTestId("project-permissions-card")).toBeInTheDocument();
      expect(screen.getByTestId("project-4tier-profile-card")).toBeInTheDocument();
      expect(screen.getByTestId("safety-controls-panel")).toBeInTheDocument();
      expect(screen.getByLabelText("Mutation mode")).toBeInTheDocument();
    });
  });

  // ==========================================================================
  // Doctor Diagnostics
  // ==========================================================================

  describe("Doctor Diagnostics", () => {
    it("displays CLI note when doctor endpoint is absent in OpenAPI", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="doctor"
          hasDoctorEndpoint={false}
        />
      );

      expect(screen.getByTestId("doctor-cli-note")).toHaveTextContent(
        "Run gladron doctor from the command line."
      );
    });

    it("renders table with copyable fix commands when doctor endpoint exists", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="doctor"
          hasDoctorEndpoint={true}
        />
      );

      expect(screen.getByTestId("doctor-row-python_runtime")).toHaveTextContent("OK");
      const warnRow = screen.getByTestId("doctor-row-ripgrep_tool");
      expect(warnRow).toHaveTextContent("WARN");
      expect(warnRow).toHaveTextContent("winget install BurntSushi.ripgrep.MSVC");

      const writeSpy = vi.spyOn(navigator.clipboard, "writeText");
      const copyBtn = warnRow.querySelector("button")!;
      fireEvent.click(copyBtn);

      expect(writeSpy).toHaveBeenCalledWith(
        "winget install BurntSushi.ripgrep.MSVC"
      );
    });

    it("auto-runs diagnostics on open when uncached and triggers Fix safe issues", async () => {
      useSettingsStore.setState({ doctorResults: null, doctorFixOutcomes: [] });
      const diagnoseSpy = vi.spyOn(doctorApi, "diagnose").mockResolvedValue({
        ok: true,
        overall: "WARN",
        counts: { ok: 1, warn: 1, fail: 0 },
        checks: [
          { id: "python.runtime", check: "Python Runtime", group: "python", status: "OK", cause: "" },
          {
            id: "workspace.dirs",
            check: "Workspace Directories",
            group: "dirs",
            status: "WARN",
            cause: "Missing dirs",
            fix_command: "mkdir data",
          },
        ],
      });
      const fixSpy = vi.spyOn(doctorApi, "fixSafe").mockResolvedValue({
        ok: true,
        overall: "OK",
        counts: { ok: 2, warn: 0, fail: 0 },
        checks: [
          { id: "python.runtime", check: "Python Runtime", group: "python", status: "OK", cause: "" },
          { id: "workspace.dirs", check: "Workspace Directories", group: "dirs", status: "OK", cause: "" },
        ],
        outcomes: [
          { check_id: "workspace.dirs", applied: true, message: "Created missing dirs" },
        ],
      });

      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="doctor" hasDoctorEndpoint={true} />);

      await waitFor(() => {
        expect(diagnoseSpy).toHaveBeenCalledTimes(1);
        expect(screen.getByTestId("doctor-row-workspace.dirs")).toHaveTextContent("WARN");
      });

      const fixBtn = screen.getByTestId("doctor-fix-safe-btn");
      fireEvent.click(fixBtn);

      await waitFor(() => {
        expect(fixSpy).toHaveBeenCalledTimes(1);
        expect(screen.getByTestId("doctor-fix-outcomes")).toHaveTextContent("Created missing dirs");
        expect(screen.getByTestId("doctor-row-workspace.dirs")).toHaveTextContent("OK");
      });
    });

    it("runs 0-token safe fix then dispatches Deep Analyze & AI Bug Fix to agent chat and supports per-row AI Fix", async () => {
      const onCloseSpy = vi.fn();
      useProjectsStore.setState({
        projects: [
          {
            id: "self-proj",
            name: "Gladron Core (Self-Update)",
            repo_path: "C:/repo/gladron_core",
            base_branch: "main",
            created_at: "2026-11-01T00:00:00Z",
          },
        ],
        activeProjectId: "self-proj",
      });
      useChatsStore.setState({
        byProject: {
          "self-proj": {
            sessions: [
              {
                id: "chat-self-1",
                title: "Self-Heal",
                provider: "antigravity_cli",
                model: "gemini-4-neon-medium",
                created_at: "2026-11-01T00:00:00Z",
                updated_at: "2026-11-01T00:00:00Z",
              },
            ],
            activeId: "chat-self-1",
            messages: { "chat-self-1": [] },
            hasMore: { "chat-self-1": false },
            sending: false,
            sendStartedAtByChatId: {},
            error: null,
          },
        },
      });
      const sendSpy = vi
        .spyOn(useChatsStore.getState(), "send")
        .mockResolvedValue(undefined);
      const fixSpy = vi.spyOn(doctorApi, "fixSafe").mockResolvedValue({
        ok: true,
        overall: "FAIL",
        counts: { ok: 1, warn: 0, fail: 1 },
        checks: [
          { id: "brain.health", check: "Brain health", group: "brain", status: "OK", cause: "" },
          {
            id: "workers.adapters",
            check: "Worker adapter availability",
            group: "workers",
            status: "FAIL",
            cause: "no adapter ok",
            fix_command: "agy login",
          },
        ],
        outcomes: [
          { check_id: "brain.health", applied: true, message: "scaffolded 5 brain file(s)" },
        ],
      });

      useSettingsStore.setState({
        doctorFixOutcomes: [],
        doctorResults: {
          ok: true,
          overall: "FAIL",
          counts: { ok: 0, warn: 0, fail: 2 },
          checks: [
            {
              id: "brain.health",
              check: "Brain health",
              group: "brain",
              status: "FAIL",
              cause: "missing core brain files",
              fix_command: "POST /api/doctor/fix",
            },
            {
              id: "workers.adapters",
              check: "Worker adapter availability",
              group: "workers",
              status: "FAIL",
              cause: "no adapter ok",
              fix_command: "agy login",
            },
          ],
        },
      });

      render(
        <SettingsModal
          open={true}
          onClose={onCloseSpy}
          defaultTab="doctor"
          hasDoctorEndpoint={true}
        />,
      );

      // 1. Header "Deep Analyze & AI Bug Fix" runs safe fixes first, then dispatches remaining FAIL to chat
      fireEvent.click(screen.getByTestId("doctor-deep-analyze-fix-btn"));

      await waitFor(() => {
        expect(fixSpy).toHaveBeenCalledTimes(1);
        expect(onCloseSpy).toHaveBeenCalledTimes(1);
        expect(sendSpy).toHaveBeenCalledTimes(1);
      });
      const [sentPid, sentChatId, sentPrompt, sentMode] = sendSpy.mock.calls[0]!;
      expect(sentPid).toBe("self-proj");
      expect(sentChatId).toBe("chat-self-1");
      expect(sentMode).toBe("agent");
      expect(sentPrompt).toContain("workers.adapters");
      expect(sentPrompt).toContain("no adapter ok");
      expect(sentPrompt).toContain("agy login");

      // 2. Per-row "AI Fix" button dispatches that specific check directly
      const rowAiFixBtn = screen.getByTestId("doctor-row-ai-fix-workers.adapters");
      fireEvent.click(rowAiFixBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledTimes(2);
        expect(onCloseSpy).toHaveBeenCalledTimes(2);
      });
    });
  });

  // ==========================================================================
  // Onboarding Live Derivations and Skip Rules
  // ==========================================================================

  describe("Onboarding Wizard", () => {
    it("step 1 Diagnostics has no Skip for now button", () => {
      render(<Onboarding />);

      expect(screen.getByTestId("onboarding-step-1")).toBeInTheDocument();
      // Step 1 cannot be skipped
      expect(screen.queryByRole("button", { name: "Skip for now" })).toBeNull();
    });

    it("steps 2-5 have Skip for now button and allow advancing", () => {
      render(<Onboarding />);

      // Complete Step 1
      const diagBtn = screen.getByRole("button", { name: "Run diagnostics" });
      fireEvent.click(diagBtn);

      expect(screen.getByTestId("onboarding-step-2")).toBeInTheDocument();
      const skipBtn2 = screen.getByRole("button", { name: "Skip for now" });
      fireEvent.click(skipBtn2);

      expect(screen.getByTestId("onboarding-step-3")).toBeInTheDocument();
      const skipBtn3 = screen.getByRole("button", { name: "Skip for now" });
      fireEvent.click(skipBtn3);

      expect(screen.getByTestId("onboarding-step-4")).toBeInTheDocument();
      const skipBtn4 = screen.getByRole("button", { name: "Skip for now" });
      fireEvent.click(skipBtn4);

      expect(screen.getByTestId("onboarding-step-5")).toBeInTheDocument();
      const skipBtn5 = screen.getByRole("button", { name: "Skip for now" });
      fireEvent.click(skipBtn5);

      // Finished -> Step 6 Done
      expect(screen.getByTestId("onboarding-done")).toBeInTheDocument();
    });
  });

  // ==========================================================================
  // MiniWidget
  // ==========================================================================

  describe("MiniWidget", () => {
    it("renders at /mini (or with forceRender), shows run-state badge, module title, and attempt count", () => {
      render(
        <MiniWidget
          projectId="p1"
          forceRender={true}
          initialRunState="RUNNING"
          initialModuleTitle="Core Architecture Gate"
          initialAttempt={3}
        />
      );

      expect(screen.getByTestId("mini-widget")).toBeInTheDocument();
      expect(screen.getByText("RUNNING")).toBeInTheDocument();
      expect(screen.getByTestId("mini-module-title")).toHaveTextContent("Core Architecture Gate");
      expect(screen.getByTestId("mini-attempts")).toHaveTextContent("Attempt 3/5");
    });

    it("stop button opens confirmation dialog and confirms stop command", async () => {
      const sendSpy = vi.spyOn(controlApi, "send");

      render(
        <MiniWidget
          projectId="p1"
          forceRender={true}
          initialRunState="RUNNING"
        />
      );

      const stopBtn = screen.getByRole("button", { name: "Stop" });
      fireEvent.click(stopBtn);

      // Modal appears
      expect(screen.getByText("Stop Run?")).toBeInTheDocument();

      const confirmBtn = screen.getByRole("button", { name: "Confirm Stop" });
      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("p1", "stop");
      });
    });

    it("approve button enablement is strictly restricted to AWAITING_APPROVAL/AWAITING_DECISION", async () => {
      const sendSpy = vi.spyOn(controlApi, "send");

      const { rerender } = render(
        <MiniWidget
          projectId="p1"
          forceRender={true}
          initialRunState="RUNNING"
        />
      );

      const approveBtn = screen.getByRole("button", { name: "Approve" });
      // In RUNNING state, Approve is disabled
      expect(approveBtn).toBeDisabled();

      // Rerender in AWAITING_APPROVAL state
      rerender(
        <MiniWidget
          projectId="p1"
          forceRender={true}
          initialRunState="AWAITING_APPROVAL"
        />
      );

      expect(approveBtn).not.toBeDisabled();
      fireEvent.click(approveBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("p1", "approve");
      });
    });
  });
});

const BRAND_IDS = [
  "anthropic",
  "openai",
  "gemini",
  "deepseek",
  "xai",
  "mistral",
  "qwen",
  "groq",
  "openrouter",
  "ollama",
] as const;

function makeCatalog(
  statuses: Partial<Record<string, string>> = {},
): CatalogResponse {
  return {
    brands: BRAND_IDS.map((id, index) => ({
      id,
      label: id.toUpperCase(),
      keyless: id === "ollama",
      local: id === "ollama",
      key_set: id !== "ollama" && index % 2 === 0,
      models: 2,
      status: statuses[id] ?? "cached",
      fetched_at: "2026-11-10T10:00:00.000Z",
    })),
    models: BRAND_IDS.flatMap((provider) => [
      {
        id: `${provider}-large`,
        provider,
        context_window: 128000,
        input_price_per_mtok: 3,
        output_price_per_mtok: 15,
        tags: ["coding", "chat"],
      },
      {
        id: `${provider}-mini`,
        provider,
        context_window: 32000,
        input_price_per_mtok: 0.5,
        output_price_per_mtok: 1.5,
        tags: ["cheap"],
      },
    ]),
  };
}

const MODEL_USAGE = {
  by_model: [
    {
      provider: "openai",
      model: "openai-large",
      tokens_in: 120,
      tokens_out: 30,
      calls: 4,
      cost_usd: 0.12,
      last_used_at: null,
    },
  ],
  items: [],
  totals: { tokens_in: 120, tokens_out: 30, calls: 4, cost_usd: 0.12 },
  spent_today_usd: 0.12,
  daily_budget_usd: 5,
};

describe("ModelsPanel and project-scoped settings", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      projects: [
        {
          id: "p1",
          name: "test-proj",
          repo_path: "C:/test",
          base_branch: "master",
          created_at: "2026-11-08",
        },
      ],
      activeProjectId: "p1",
    });
    const catalog = makeCatalog();
    const defaultRoute: RouteEntry = {
      provider: "anthropic",
      model: "anthropic-large",
      fallback_provider: "groq",
      fallback_model: "groq-large",
    };
    useSettingsStore.setState({
      catalog,
      showExtraProviders: true,
      advancedWorkspaceEnabled: true,
      geminiQuotaOnlyModels: false,
      models: catalog.models.map((model) => model.id),
      routesByProject: {
        p1: { default: defaultRoute },
        p2: {
          default: { provider: "openai", model: "openai-mini" },
        },
      },
      routes: { default: defaultRoute },
      usageByProject: { p1: MODEL_USAGE },
      error: { ...useSettingsStore.getState().error, routes: null },
    });
    vi.spyOn(useSettingsStore.getState(), "loadCatalog").mockResolvedValue();
    vi.spyOn(useSettingsStore.getState(), "loadUsage").mockResolvedValue();
    vi.spyOn(llmApi, "putRoutes").mockResolvedValue({ ok: true });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("lists all 10 brands on the left", () => {
    render(<ModelsPanel projectId="p1" />);

    expect(screen.getAllByTestId(/^brand-row-/)).toHaveLength(10);
    expect(screen.getByTestId("brand-row-ollama")).toHaveTextContent("Local");
    expect(screen.getByTestId("brand-row-anthropic")).toHaveTextContent("Key set");
    expect(screen.getByTestId("brand-row-groq")).toHaveTextContent("No key");
  });

  it("lists the selected brand models cleanly without price, context, or usage clutter", () => {
    render(<ModelsPanel projectId="p1" />);

    fireEvent.click(screen.getByTestId("brand-row-openai"));

    const row = screen.getByTestId("model-row-openai-large");
    expect(row).toBeInTheDocument();
    expect(row).toHaveTextContent("openai-large");
    expect(row).not.toHaveTextContent("$3.00");
    expect(row).not.toHaveTextContent("MTok");
    expect(row).not.toHaveTextContent("128000");
    expect(screen.queryByTestId("model-usage-openai-large")).toBeNull();
    expect(screen.queryByTestId("usage-totals")).toBeNull();
    expect(screen.getByTestId("model-row-openai-mini")).toBeInTheDocument();
  });

  it("sync calls refresh and updates per-brand statuses", async () => {
    const refreshSpy = vi
      .spyOn(llmApi, "refresh")
      .mockResolvedValue({ ok: true });
    const catalogSpy = vi
      .spyOn(llmApi, "catalog")
      .mockResolvedValue(makeCatalog({ anthropic: "ok", openai: "ok" }));

    render(<ModelsPanel projectId="p1" />);
    expect(screen.getByTestId("brand-row-anthropic")).toHaveTextContent("cached");

    fireEvent.click(screen.getByRole("button", { name: "Sync models" }));

    await waitFor(() => {
      expect(refreshSpy).toHaveBeenCalledWith({ force: true });
    });
    await waitFor(() => {
      expect(catalogSpy).toHaveBeenCalled();
      expect(screen.getByTestId("brand-row-anthropic")).toHaveTextContent("ok");
    });
  });

  it("renders only the canonical 4-tier global model configuration with no per-purpose overrides", async () => {
    const putGlobalSpy = vi
      .spyOn(llmApi, "putGlobalTiers")
      .mockImplementation((body) => Promise.resolve(body));
    vi.spyOn(llmApi, "getGlobalTiers").mockResolvedValue({
      tier1_architect: { provider: "anthropic", model: "anthropic-large" },
      tier2_coder: { provider: "openai", model: "openai-large" },
      tier3_reviewer: { provider: "gemini", model: "gemini-large" },
      tier4_fast: { provider: "openai", model: "openai-mini" },
    });

    const catalog = makeCatalog();
    catalog.brands = catalog.brands.map((brand) =>
      brand.id === "openai" ? { ...brand, key_set: true } : brand,
    );
    useSettingsStore.setState({ catalog });
    render(<ModelsPanel projectId="p1" />);

    expect(TIER_METADATA.map((t) => t.key)).toEqual([
      "tier1_architect",
      "tier2_coder",
      "tier3_reviewer",
      "tier4_fast",
    ]);
    expect(screen.getAllByTestId(/^tier-row-/)).toHaveLength(4);
    expect(screen.queryByRole("button", { name: "Per-purpose overrides" })).toBeNull();
    expect(screen.queryByTestId("per-purpose-list")).toBeNull();
    expect(screen.queryByLabelText("Default fallback brand")).toBeNull();

    fireEvent.change(screen.getByTestId("tier-provider-tier1_architect"), {
      target: { value: "openai" },
    });

    await waitFor(() => {
      expect(putGlobalSpy).toHaveBeenCalled();
    });
    const lastCall = putGlobalSpy.mock.calls.at(-1)?.[0];
    expect(lastCall?.tier1_architect.provider).toBe("openai");
  });

  it("auto-selects optimal 4 tiers when Auto-Select Optimal 4 Tiers is clicked", async () => {
    const putGlobalSpy = vi
      .spyOn(llmApi, "putGlobalTiers")
      .mockImplementation((body) => Promise.resolve(body));
    vi.spyOn(llmApi, "getGlobalTiers").mockResolvedValue({
      tier1_architect: { provider: "openai", model: "openai-mini" },
      tier2_coder: { provider: "openai", model: "openai-mini" },
      tier3_reviewer: { provider: "openai", model: "openai-mini" },
      tier4_fast: { provider: "openai", model: "openai-mini" },
    });

    const catalog = makeCatalog();
    catalog.brands.push({
      id: "codex_cli", label: "Codex CLI", keyless: true, local: false,
      key_set: true, models: 1, status: "ok", fetched_at: null,
    });
    catalog.models.push({
      id: "gpt-6.2-astra:medium", provider: "codex_cli", context_window: null,
      input_price_per_mtok: null, output_price_per_mtok: null, tags: ["coding"],
    });
    useSettingsStore.setState({ catalog });
    render(<ModelsPanel projectId="p1" />);

    fireEvent.click(screen.getByTestId("auto-select-optimal-4-tiers-btn"));

    await waitFor(() => {
      expect(putGlobalSpy).toHaveBeenCalledWith(expect.objectContaining({
        tier2_coder: { provider: "codex_cli", model: "gpt-6.2-astra:medium" },
        tier4_fast: { provider: "codex_cli", model: "gpt-6.2-astra:medium" },
      }));
    });
  });

  it("API keys section lists the 10 catalog brands", () => {
    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

    expect(screen.getAllByTestId(/^provider-row-/)).toHaveLength(10);
    expect(screen.getByTestId("provider-row-anthropic")).toBeInTheDocument();
    expect(screen.getByTestId("provider-row-ollama")).toBeInTheDocument();
  });

  it("defaults the project scope to the active project", () => {
    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="models" />);

    expect(screen.getByLabelText("Project scope")).toHaveValue("p1");
    expect(screen.getByTestId("models-panel")).toBeInTheDocument();
  });
});

function makeCliToolCatalog(): CliToolEntry[] {
  const buildSteps = (toolId: string, cliCmd: string, envVar: string) => [
    {
      step_number: 1,
      title: "Prerequisites",
      description: `Ensure PowerShell 7 and Node/Python runtime are ready for ${toolId}.`,
      command: "node --version",
      verification_hint: "Returns v20+ runtime version",
    },
    {
      step_number: 2,
      title: "Install CLI",
      description: `Install ${toolId} binary globally.`,
      command: `npm install -g ${cliCmd}`,
      verification_hint: `where.exe ${cliCmd} resolves path`,
    },
    {
      step_number: 3,
      title: "Configure API Key / Auth",
      description: `Export ${envVar} or save the credential in Vault.`,
      command: `$env:${envVar} = "<key>"`,
      verification_hint: "Key authenticated without errors",
    },
    {
      step_number: 4,
      title: "Bind Project Hooks",
      description: "Install Gladron pre-commit verification hooks.",
      command: "gladron hooks install",
      verification_hint: "Hooks report Installed status",
    },
    {
      step_number: 5,
      title: "Verify Integration",
      description: `Run non-interactive probe on ${cliCmd}.`,
      command: `${cliCmd} --version`,
      verification_hint: "Exits 0 with version banner",
    },
  ];

  return [
    {
      tool_id: "opencode",
      display_name: "OpenCode CLI",
      brand: "opencode",
      binary_names: ["opencode"],
      installed: false,
      resolved_path: null,
      version: null,
      default_model: "claude-sonnet-4-5",
      available_models: [
        {
          id: "claude-sonnet-4-5",
          display_name: "Claude Sonnet 4.5",
          provider: "anthropic",
          brand: "claude",
          context_window: 200000,
          input_price_per_mtok: 3.0,
          output_price_per_mtok: 15.0,
          recommended: true,
        },
      ],
      setup_steps: buildSteps("opencode", "opencode", "ANTHROPIC_API_KEY"),
      docs_url: "",
      env_var_name: "ANTHROPIC_API_KEY",
    },
    {
      tool_id: "claude_code",
      display_name: "Claude Code",
      brand: "claude_code",
      binary_names: ["claude"],
      installed: true,
      resolved_path: "C:/tools/claude.cmd",
      version: "1.0.2",
      default_model: "claude-sonnet-4-5",
      available_models: [
        {
          id: "claude-sonnet-4-5",
          display_name: "Claude Sonnet 4.5",
          provider: "anthropic",
          brand: "claude",
          context_window: 200000,
          input_price_per_mtok: 3.0,
          output_price_per_mtok: 15.0,
          recommended: true,
        },
      ],
      setup_steps: buildSteps("claude_code", "claude", "ANTHROPIC_API_KEY"),
      docs_url: "",
      env_var_name: "ANTHROPIC_API_KEY",
    },
    {
      tool_id: "antigravity",
      display_name: "Antigravity CLI",
      brand: "antigravity",
      binary_names: ["agy"],
      installed: true,
      resolved_path: "C:/tools/agy.exe",
      version: "2.0.0",
      default_model: "gemini-2.5-pro",
      available_models: [
        {
          id: "gemini-2.5-pro",
          display_name: "Gemini 2.5 Pro",
          provider: "gemini",
          brand: "gemini",
          context_window: 1000000,
          input_price_per_mtok: 1.25,
          output_price_per_mtok: 10.0,
        },
      ],
      setup_steps: buildSteps("antigravity", "agy", "GEMINI_API_KEY"),
      docs_url: "",
      env_var_name: "GEMINI_API_KEY",
    },
    {
      tool_id: "codex",
      display_name: "OpenAI Codex",
      brand: "codex",
      binary_names: ["codex"],
      installed: true,
      resolved_path: "C:/tools/codex.cmd",
      version: "0.9.0",
      default_model: "gpt-5",
      available_models: [
        {
          id: "gpt-5",
          display_name: "GPT-5",
          provider: "openai",
          brand: "openai",
          context_window: 128000,
          input_price_per_mtok: 2.5,
          output_price_per_mtok: 10.0,
          recommended: true,
        },
        {
          id: "o4-mini",
          display_name: "o4-mini",
          provider: "openai",
          brand: "openai",
          context_window: 200000,
          input_price_per_mtok: 1.1,
          output_price_per_mtok: 4.4,
        },
      ],
      setup_steps: buildSteps("codex", "codex", "OPENAI_API_KEY"),
      docs_url: "",
      env_var_name: "OPENAI_API_KEY",
    },
    {
      tool_id: "gemini_cli",
      display_name: "Gemini CLI",
      brand: "gemini_cli",
      binary_names: ["gemini"],
      installed: false,
      resolved_path: null,
      version: null,
      default_model: "gemini-2.5-flash",
      available_models: [
        {
          id: "gemini-2.5-flash",
          display_name: "Gemini 2.5 Flash",
          provider: "gemini",
          brand: "gemini",
          context_window: 1000000,
          input_price_per_mtok: 0.15,
          output_price_per_mtok: 0.6,
        },
      ],
      setup_steps: buildSteps("gemini_cli", "gemini", "GEMINI_API_KEY"),
      docs_url: "",
      env_var_name: "GEMINI_API_KEY",
    },
    {
      tool_id: "aider",
      display_name: "Aider",
      brand: "aider",
      binary_names: ["aider"],
      installed: false,
      resolved_path: null,
      version: null,
      default_model: "deepseek-r1",
      available_models: [
        {
          id: "deepseek-r1",
          display_name: "DeepSeek R1",
          provider: "deepseek",
          brand: "deepseek",
          context_window: 128000,
          input_price_per_mtok: 0.55,
          output_price_per_mtok: 2.19,
        },
      ],
      setup_steps: buildSteps("aider", "aider", "DEEPSEEK_API_KEY"),
      docs_url: "",
      env_var_name: "DEEPSEEK_API_KEY",
    },
  ];
}

describe("M15 Coding CLI Setup Wizard & End-to-End Settings Persistence", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      projects: [
        {
          id: "p1",
          name: "test-proj",
          repo_path: "C:/test",
          base_branch: "master",
          created_at: "2026-11-08",
        },
      ],
      activeProjectId: "p1",
    });
    useSettingsStore.setState({
      budget: {
        spent_today: 0.5,
        budget: 5.0,
        remaining: 4.5,
        share_used: 0.1,
        warn: false,
      },
      workersPriority: ["claude-worker", "gemini-worker"],
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders Coding CLI catalog, selects tool & priced model, runs 5-step verify and saves config", async () => {
    const tools = makeCliToolCatalog();
    vi.spyOn(workersApi, "catalog").mockResolvedValue({
      tools,
      synced_at: "2026-11-14T18:00:00Z",
    });
    vi.spyOn(workersApi, "getProjectConfig").mockResolvedValue({
      project_id: "p1",
      active_tool_id: "claude_code",
      active_model_id: "claude-sonnet-4-5",
      auto_sync_models: true,
    });
    const codexTool = tools.find((t) => t.tool_id === "codex")!;
    const verifySpy = vi.spyOn(workersApi, "verifyTool").mockResolvedValue({
      tool: codexTool,
      ready: true,
      diagnostic: "codex 0.9.0 ready at C:/tools/codex.cmd",
    });
    const updateCfgSpy = vi.spyOn(workersApi, "updateProjectConfig").mockResolvedValue({
      project_id: "p1",
      active_tool_id: "codex",
      active_model_id: "o4-mini",
      auto_sync_models: true,
    });
    const writeSpy = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue();

    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="workers" />);

    expect(screen.getByRole("dialog")).toHaveClass("max-w-[920px]");

    await waitFor(() => {
      expect(screen.getByTestId("cli-tool-card-codex")).toBeInTheDocument();
    });
    for (const tid of [
      "opencode",
      "claude_code",
      "antigravity",
      "codex",
      "gemini_cli",
      "aider",
    ]) {
      expect(screen.getByTestId(`cli-tool-card-${tid}`)).toBeInTheDocument();
    }

    fireEvent.click(screen.getByTestId("cli-tool-card-codex"));

    const modelSelect = screen.getByTestId("cli-tool-model-select");
    expect(modelSelect).toHaveTextContent("$2.50 / $10.00 per 1M tokens");
    expect(modelSelect).toHaveTextContent("128k");

    fireEvent.change(modelSelect, { target: { value: "o4-mini" } });
    expect(screen.getByTestId("cli-selected-model-meta")).toHaveTextContent(
      "$1.10 / $4.40 per 1M tokens",
    );

    const stepsContainer = screen.getByTestId("cli-setup-steps");
    for (let step = 1; step <= 5; step += 1) {
      expect(
        within(stepsContainer).getByTestId(`cli-setup-step-${step}`),
      ).toBeInTheDocument();
    }

    fireEvent.click(screen.getByTestId("cli-step-copy-1"));
    await waitFor(() => {
      expect(writeSpy).toHaveBeenCalledWith("node --version");
    });

    fireEvent.click(screen.getByTestId("cli-tool-verify-btn"));
    await waitFor(() => {
      expect(verifySpy).toHaveBeenCalledWith("codex");
      expect(screen.getByTestId("cli-tool-verify-result")).toHaveTextContent(
        "codex 0.9.0 ready at C:/tools/codex.cmd",
      );
    });

    fireEvent.click(screen.getByTestId("cli-tool-save-btn"));
    await waitFor(() => {
      expect(updateCfgSpy).toHaveBeenCalledWith("p1", {
        active_tool_id: "codex",
        active_model_id: "o4-mini",
        auto_sync_models: true,
      });
      expect(screen.getByTestId("cli-tool-save-status")).toHaveTextContent(
        "CLI configuration saved",
      );
    });
  });

  it("collapses Setup Guide on click and dispatches Connect & Verify with Agent in agent mode", async () => {
    const tools = makeCliToolCatalog();
    vi.spyOn(workersApi, "catalog").mockResolvedValue({
      tools,
      synced_at: "2026-11-15T01:00:00Z",
    });
    vi.spyOn(workersApi, "getProjectConfig").mockResolvedValue({
      project_id: "p1",
      active_tool_id: "claude_code",
      active_model_id: "claude-sonnet-4-5",
      auto_sync_models: true,
    });
    const codexTool = tools.find((t) => t.tool_id === "codex")!;
    const verifySpy = vi.spyOn(workersApi, "verifyTool").mockResolvedValue({
      tool: { ...codexTool, installed: true, resolved_path: "C:/tools/codex.cmd" },
      ready: true,
      diagnostic: "codex verified ready",
    });
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatsStore.setState({
      byProject: {
        p1: {
          sessions: [
            {
              id: "chat-1",
              title: "Setup Session",
              provider: null,
              model: null,
              created_at: "2026-11-15T00:00:00Z",
              updated_at: "2026-11-15T00:00:00Z",
            },
          ],
          activeId: "chat-1",
          messages: { "chat-1": [] },
          hasMore: { "chat-1": false },
          sending: false,
          sendStartedAtByChatId: {},
          error: null,
        },
      },
      send: sendSpy,
    });

    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="workers" />);

    await waitFor(() => {
      expect(screen.getByTestId("cli-setup-guide-toggle")).toBeInTheDocument();
    });

    expect(screen.getByTestId("cli-setup-steps")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("cli-setup-guide-toggle"));
    expect(screen.queryByTestId("cli-setup-steps")).toBeNull();
    fireEvent.click(screen.getByTestId("cli-setup-guide-toggle"));
    expect(screen.getByTestId("cli-setup-steps")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("cli-connect-agent-codex"));
    await waitFor(() => {
      expect(verifySpy).toHaveBeenCalledWith("codex");
      expect(sendSpy).toHaveBeenCalledWith(
        "p1",
        "chat-1",
        expect.stringContaining("OpenAI Codex"),
        "agent",
      );
      expect(screen.getByTestId("cli-agent-status-codex")).toHaveTextContent("Ready");
    });
  });

  it("loads and saves project permissions, safety modes, and 4-stage model routing via PATCH /api/projects/{id}", async () => {
    const tools = makeCliToolCatalog();
    const baseCatalog = makeCatalog();
    useSettingsStore.setState({
      catalog: {
        ...baseCatalog,
        brands: baseCatalog.brands.map((b) =>
          b.id === "openai" ? { ...b, key_set: true } : b,
        ),
      },
    });
    vi.spyOn(workersApi, "catalog").mockResolvedValue({
      tools,
      synced_at: "2026-11-15T01:00:00Z",
    });
    const getSafetySpy = vi.spyOn(projectsApi, "getSafety").mockResolvedValue({
      mutation_mode: "warn",
      red_team: "advisory",
      visual_gate: "auto",
      strict_mode: true,
    });
    const globalTiers = {
      tier1_architect: { provider: "anthropic", model: "anthropic-large" },
      tier2_coder: { provider: "openai", model: "openai-large" },
      tier3_reviewer: { provider: "gemini", model: "gemini-large" },
      tier4_fast: { provider: "openai", model: "openai-mini" },
    };
    vi.spyOn(llmApi, "getProjectTiers").mockResolvedValue({
      project_id: "p1",
      use_global_models: true,
      overrides: {},
      effective: globalTiers,
      global_profile: globalTiers,
      inherited_tiers: ["tier1_architect", "tier2_coder", "tier3_reviewer", "tier4_fast"],
    });
    const putProjectTiersSpy = vi
      .spyOn(llmApi, "putProjectTiers")
      .mockImplementation((pid, body) =>
        Promise.resolve({
          project_id: pid,
          use_global_models: body.use_global_models,
          overrides: body.tiers ?? {},
          effective: globalTiers,
          global_profile: globalTiers,
          inherited_tiers: body.use_global_models
            ? ["tier1_architect", "tier2_coder", "tier3_reviewer", "tier4_fast"]
            : ["tier2_coder", "tier3_reviewer", "tier4_fast"],
        }),
      );
    const patchSpy = vi.spyOn(projectsApi, "update").mockResolvedValue({
      id: "p1",
      name: "test-proj",
      repo_path: "C:/test",
      base_branch: "master",
      created_at: "2026-11-08",
      auto_pilot: true,
      execution_policy: "turbo",
    });

    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="project" />);

    await waitFor(() => {
      expect(getSafetySpy).toHaveBeenCalledWith("p1");
      expect(screen.getByTestId("project-4tier-profile-card")).toBeInTheDocument();
    });

    // Default: Use Global Model Preferences is checked and tier selectors are disabled
    const useGlobalCheckbox = screen.getByTestId<HTMLInputElement>(
      "project-use-global-models-checkbox",
    );
    expect(useGlobalCheckbox.checked).toBe(true);
    expect(screen.getByTestId("project-tier-provider-tier1_architect")).toBeDisabled();

    fireEvent.click(screen.getByTestId("project-policy-turbo"));
    fireEvent.change(screen.getByTestId("perm-workspace-scope"), {
      target: { value: "repo_and_docs" },
    });
    fireEvent.click(screen.getByTestId("perm-external-dirs"));
    fireEvent.change(screen.getByLabelText("Mutation mode"), {
      target: { value: "block" },
    });
    fireEvent.change(screen.getByLabelText("Red team"), {
      target: { value: "block_high" },
    });
    fireEvent.click(screen.getByLabelText("Strict mode"));

    // Uncheck Use Global Model Preferences -> enables per-tier customization
    fireEvent.click(useGlobalCheckbox);
    expect(screen.getByTestId("project-tier-provider-tier1_architect")).not.toBeDisabled();
    fireEvent.change(screen.getByTestId("project-tier-provider-tier1_architect"), {
      target: { value: "openai" },
    });

    fireEvent.click(screen.getByTestId("project-settings-save-btn"));

    await waitFor(() => {
      expect(patchSpy).toHaveBeenCalledWith("p1", {
        execution_policy: "turbo",
        auto_pilot: true,
        permissions: {
          workspace_scope: "repo_and_docs",
          allow_external_dirs: false,
          terminal_sandbox: "unrestricted",
          network_access: true,
          enforce_git_hooks: true,
        },
        safety: {
          mutation_mode: "block",
          red_team: "block_high",
          visual_gate: "auto",
          strict_mode: false,
        },
      });
      expect(putProjectTiersSpy).toHaveBeenCalledWith("p1", {
        use_global_models: false,
        tiers: {
          tier1_architect: {
            provider: "openai",
            model: "openai-large",
          },
        },
      });
      expect(screen.getByTestId("project-settings-save-status")).toHaveTextContent(
        "Project settings saved",
      );
    });
  });

  it("registers a custom endpoint via POST /api/llm/endpoints and refreshes catalog", async () => {
    const registerSpy = vi.spyOn(llmApi, "registerCustomEndpoint").mockResolvedValue({
      registered: true,
      base_url: "http://localhost:11434/v1",
      model: {
        id: "qwen2.5-coder:32b",
        provider: "custom",
        context_window: 32768,
        input_price_per_mtok: 0,
        output_price_per_mtok: 0,
        tags: ["custom"],
      },
    });
    const loadCatalogSpy = vi
      .spyOn(useSettingsStore.getState(), "loadCatalog")
      .mockResolvedValue();

    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="custom" />);

    fireEvent.change(screen.getByLabelText("Endpoint name"), {
      target: { value: "local-vllm" },
    });
    fireEvent.change(screen.getByLabelText("Base URL"), {
      target: { value: "http://localhost:11434/v1" },
    });
    fireEvent.change(screen.getByLabelText("Model ID"), {
      target: { value: "qwen2.5-coder:32b" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Register Endpoint" }));

    await waitFor(() => {
      expect(registerSpy).toHaveBeenCalledWith({
        provider: "custom",
        base_url: "http://localhost:11434/v1",
        model_id: "qwen2.5-coder:32b",
      });
      expect(loadCatalogSpy).toHaveBeenCalled();
      expect(screen.getByTestId("custom-endpoint-success")).toHaveTextContent(
        "Custom endpoint registered",
      );
    });
  });

  it("renders antigravity_cli session-quota badges without API key controls", () => {
    const base = makeCatalog();
    useSettingsStore.setState({
      catalog: {
        brands: [
          ...base.brands,
          {
            id: "antigravity_cli",
            label: "Antigravity · Session Quota",
            keyless: true,
            local: false,
            key_set: true,
            models: 2,
            status: "ok",
            fetched_at: "2026-11-15T00:00:00Z",
          },
        ],
        models: [
          ...base.models,
          {
            id: "gemini-3.8-flash-high",
            provider: "antigravity_cli",
            context_window: 1_000_000,
            input_price_per_mtok: 0,
            output_price_per_mtok: 0,
            tags: ["coding"],
          },
          {
            id: "claude-sonnet-5-5-high",
            provider: "antigravity_cli",
            context_window: 200_000,
            input_price_per_mtok: 0,
            output_price_per_mtok: 0,
            tags: ["reasoning"],
          },
        ],
      },
      routes: {
        plan: { provider: "antigravity_cli", model: "gemini-3.8-flash-high" },
        red_team: { provider: "antigravity_cli", model: "claude-sonnet-5-5-high" },
      },
    });

    const { rerender } = render(
      <SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />,
    );
    const agyRow = screen.getByTestId("provider-row-antigravity_cli");
    expect(within(agyRow).getByTestId("provider-auth-badge-antigravity_cli")).toHaveTextContent(
      "Session Quota",
    );
    expect(within(agyRow).getByTestId("key-state-antigravity_cli")).toHaveTextContent(
      "Session Quota · Ready",
    );
    expect(within(agyRow).queryByRole("button", { name: "Set key" })).not.toBeInTheDocument();
    expect(within(agyRow).queryByRole("button", { name: "Delete" })).not.toBeInTheDocument();
    expect(within(agyRow).getByRole("button", { name: "Test connection" })).toBeInTheDocument();

    rerender(<SettingsModal open={true} onClose={vi.fn()} defaultTab="models" />);
    expect(screen.getByTestId("antigravity-routing-banner")).toHaveTextContent(
      "Session Quota · Included",
    );
    expect(screen.getByTestId("brand-row-antigravity_cli")).toHaveTextContent(
      "Session Quota · Ready",
    );
  });

  it("supports session-quota CLI auth badge, live model sync, and independent G6/G6R reviewer save", async () => {
    const tools = makeCliToolCatalog();
    const agyTool: CliToolEntry = {
      tool_id: "antigravity",
      display_name: "Antigravity CLI",
      brand: "antigravity",
      binary_names: ["agy"],
      installed: true,
      resolved_path: "C:/Users/operator/AppData/Local/agy/bin/agy.exe",
      version: "1.5.9",
      default_model: "gemini-3.8-flash-high",
      available_models: [
        {
          id: "gemini-3.8-flash-high",
          display_name: "Gemini 3.8 Flash (High)",
          provider: "antigravity_cli",
          brand: "antigravity_cli",
          context_window: 1_000_000,
          input_price_per_mtok: 0,
          output_price_per_mtok: 0,
          recommended: true,
        },
        {
          id: "claude-sonnet-5-5-high",
          display_name: "Claude Sonnet 5.5 (High)",
          provider: "antigravity_cli",
          brand: "antigravity_cli",
          context_window: 200_000,
          input_price_per_mtok: 0,
          output_price_per_mtok: 0,
        },
      ],
      setup_steps: (tools[0]?.setup_steps ?? []).map((s) => ({
        ...s,
        command: s.step_number === 3 ? "agy models" : s.command,
      })),
      docs_url: "https://antigravity.google/docs/cli",
      env_var_name: "",
      auth_mode: "session_quota",
      requires_api_key: false,
    };

    vi.spyOn(workersApi, "catalog").mockResolvedValue({
      tools: [agyTool, ...tools.filter((t) => t.tool_id !== "antigravity")],
      synced_at: "2026-11-15T00:00:00Z",
    });
    vi.spyOn(workersApi, "getProjectConfig").mockResolvedValue({
      project_id: "p1",
      active_tool_id: "antigravity",
      active_model_id: "gemini-3.8-flash-high",
      auto_sync_models: true,
      reviewer_tool_id: null,
      reviewer_model_id: null,
    });
    const syncSpy = vi.spyOn(workersApi, "syncModels").mockResolvedValue({
      tool_id: "antigravity",
      sync_source: "live_cli",
      models: [
        ...agyTool.available_models,
        {
          id: "gpt-oss-120b-medium",
          display_name: "GPT-OSS 120B (Medium)",
          provider: "antigravity_cli",
          brand: "antigravity_cli",
          context_window: 128_000,
          input_price_per_mtok: 0,
          output_price_per_mtok: 0,
        },
      ],
      synced_at: "2026-11-15T01:00:00Z",
    });
    const updateCfgSpy = vi.spyOn(workersApi, "updateProjectConfig").mockResolvedValue({
      project_id: "p1",
      active_tool_id: "antigravity",
      active_model_id: "gemini-3.8-flash-high",
      auto_sync_models: true,
      reviewer_tool_id: "antigravity",
      reviewer_model_id: "claude-sonnet-5-5-high",
    });

    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="workers" />);

    await waitFor(() => {
      expect(screen.getByTestId("cli-tool-auth-badge")).toHaveTextContent(
        "No API Key Required · Session Quota",
      );
    });
    expect(screen.getByTestId("local-gates-free-badge")).toHaveTextContent(
      "Local G0–G5 Build & Tests: Always Free ($0)",
    );

    fireEvent.click(screen.getByTestId("cli-tool-sync-models-btn"));
    await waitFor(() => {
      expect(syncSpy).toHaveBeenCalledWith("antigravity");
      expect(screen.getByTestId("cli-tool-sync-status")).toHaveTextContent(
        "Synced 3 models (live CLI)",
      );
    });

    fireEvent.change(screen.getByTestId("cli-reviewer-tool-select"), {
      target: { value: "antigravity" },
    });
    fireEvent.change(screen.getByTestId("cli-reviewer-model-select"), {
      target: { value: "claude-sonnet-5-5-high" },
    });
    fireEvent.click(screen.getByTestId("cli-tool-save-btn"));

    await waitFor(() => {
      expect(updateCfgSpy).toHaveBeenCalledWith("p1", {
        active_tool_id: "antigravity",
        active_model_id: "gemini-3.8-flash-high",
        auto_sync_models: true,
        reviewer_tool_id: "antigravity",
        reviewer_model_id: "claude-sonnet-5-5-high",
      });
    });
  });

  it("deleteKey resolves canonical llm.<provider> vault name when deleting a provider key", async () => {
    const delSpy = vi.spyOn(vaultApi, "delete").mockResolvedValue({ ok: true });
    useSettingsStore.setState({
      vaultKeys: [
        { name: "llm.gemini", hasValue: true },
        { name: "webhook.123", hasValue: true },
      ],
    });

    await useSettingsStore.getState().deleteKey("gemini");

    expect(delSpy).toHaveBeenCalledWith("llm.gemini");
    expect(useSettingsStore.getState().vaultKeys).toEqual([
      { name: "webhook.123", hasValue: true },
    ]);
  });
});



describe("Antigravity & Google Gemini default visibility + optional security", () => {
  it("hides non-Antigravity and non-Google providers by default until toggled on", () => {
    useSettingsStore.setState({
      showExtraProviders: false,
      enabledProviders: ["antigravity_cli", "gemini"],
      securityGatesEnabled: false,
      advancedWorkspaceEnabled: false,
      catalog: null,
    });

    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

    expect(screen.getByTestId("provider-row-antigravity_cli")).toBeInTheDocument();
    expect(screen.getByTestId("provider-row-gemini")).toBeInTheDocument();
    expect(screen.getByTestId("provider-row-codex_cli")).toBeInTheDocument();
    expect(screen.getByTestId("provider-switch-antigravity_cli")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("provider-switch-gemini")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("provider-switch-codex_cli")).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("provider-switch-openai")).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("provider-switch-groq")).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("provider-switch-anthropic")).toHaveAttribute("aria-checked", "false");
    expect(screen.queryByTestId("settings-nav-doctor")).toBeNull();

    // Toggle ChatGPT Pro · Codex CLI ON, then OFF
    fireEvent.click(screen.getByTestId("provider-switch-codex_cli"));
    expect(screen.getByTestId("provider-switch-codex_cli")).toHaveAttribute("aria-checked", "true");
    expect(useSettingsStore.getState().enabledProviders).toContain("codex_cli");

    fireEvent.click(screen.getByTestId("provider-switch-codex_cli"));
    expect(screen.getByTestId("provider-switch-codex_cli")).toHaveAttribute("aria-checked", "false");
    expect(useSettingsStore.getState().enabledProviders).not.toContain("codex_cli");
  });

  it("renders the Google API tab with the 3 free-tier quota and embedding toggles", () => {
    cleanup();
    useSettingsStore.setState({
      geminiQuotaOnlyModels: true,
      geminiAutoRotateQuota: true,
      geminiEmbeddingsEnabled: false,
    });

    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="general" />);

    fireEvent.click(screen.getByTestId("settings-nav-google_pro"));
    expect(screen.getByTestId("tab-google-pro")).toBeInTheDocument();
    expect(screen.getByTestId("toggle-gemini-quota-only")).toBeChecked();
    expect(screen.getByTestId("toggle-gemini-auto-rotate")).toBeChecked();
    expect(screen.getByTestId("toggle-gemini-embeddings")).not.toBeChecked();
    expect(screen.queryByTestId("toggle-gemini-search-grounding")).toBeNull();
  });
});
