import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  codemap as codemapApi,
  doctor as doctorApi,
  llm as llmApi,
  projects as projectsApi,
  vault as vaultApi,
} from "../../api/endpoints";
import { useProjectsStore } from "../../store/projects";
import { useSettingsStore } from "../../store/settings";
import type { CatalogResponse, RouteEntry } from "../../api/types";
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

    // Mock endpoints
    vi.spyOn(vaultApi, "put").mockResolvedValue({ ok: true });
    vi.spyOn(vaultApi, "delete").mockResolvedValue({ ok: true });
    vi.spyOn(vaultApi, "list").mockResolvedValue(["openai"]);
    vi.spyOn(llmApi, "test").mockResolvedValue({ ok: true, response: "pong" });
    vi.spyOn(llmApi, "putPrivacy").mockResolvedValue({ local_only: true, acknowledged_providers: ["gemini"] });
    vi.spyOn(doctorApi, "diagnose").mockResolvedValue({
      ok: true,
      checks: [
        { check: "python_runtime", status: "OK", cause: "", fix_command: "" },
        { check: "ripgrep_tool", status: "WARN", cause: "Version is outdated", fix_command: "winget install BurntSushi.ripgrep.MSVC" },
      ],
    });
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

      const deepseekRow = screen.getByTestId("provider-row-deepseek");
      const setKeyBtn = within(deepseekRow).getByRole("button", { name: /set key|replace key/i });
      fireEvent.click(setKeyBtn);

      const passwordInput = screen.getByLabelText("API key for deepseek");
      expect(passwordInput).toBeInTheDocument();
      expect(passwordInput).toHaveAttribute("type", "password");
      expect(passwordInput).toHaveAttribute("autocomplete", "off");
      expect(passwordInput).toHaveAttribute("spellcheck", "false");
    });

    it("after submit the input is gone and the secret string appears nowhere in DOM nor in store state", async () => {
      const SECRET_KEY = "sk-super-secret-vault-token-xyz-9876";

      render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

      const deepseekRow = screen.getByTestId("provider-row-deepseek");
      const setKeyBtn = within(deepseekRow).getByRole("button", { name: /set key|replace key/i });
      fireEvent.click(setKeyBtn);

      const passwordInput = screen.getByLabelText("API key for deepseek");
      fireEvent.change(passwordInput, { target: { value: SECRET_KEY } });

      const saveBtn = screen.getByRole("button", { name: "Save" });
      fireEvent.click(saveBtn);

      // Input is unmounted immediately
      await waitFor(() => {
        expect(screen.queryByLabelText("API key for deepseek")).toBeNull();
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

  });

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
    const openai = catalog.brands.find((brand) => brand.id === "openai");
    if (openai) openai.key_set = true;
    catalog.brands.push({
      id: "codex_cli", label: "Codex CLI", keyless: true, local: false,
      key_set: true, models: 2, status: "ok", fetched_at: null,
    });
    catalog.models.push(...["gemini-4-neon-high", "gemini-4-neon-low"].map((id) => ({
      id, provider: "codex_cli", context_window: null, input_price_per_mtok: null,
      output_price_per_mtok: null, tags: [],
    })));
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

    expect(screen.getAllByTestId(/^brand-row-/)).toHaveLength(11);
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

    render(<ModelsPanel projectId="p1" />);

    fireEvent.click(screen.getByTestId("auto-select-optimal-4-tiers-btn"));

    await waitFor(() => {
      expect(putGlobalSpy).toHaveBeenCalledWith(
        expect.objectContaining({
          tier2_coder: {
            provider: "codex_cli",
            model: expect.any(String) as unknown as string,
          },
        }),
      );
    });
  });

  it("API keys section lists the 10 catalog brands", () => {
    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="providers" />);

    expect(screen.getAllByTestId(/^provider-row-/)).toHaveLength(11);
    expect(screen.getByTestId("provider-row-anthropic")).toBeInTheDocument();
    expect(screen.getByTestId("provider-row-ollama")).toBeInTheDocument();
  });

  it("defaults the project scope to the active project", () => {
    render(<SettingsModal open={true} onClose={vi.fn()} defaultTab="models" />);

    expect(screen.getByLabelText("Project scope")).toHaveValue("p1");
    expect(screen.getByTestId("models-panel")).toBeInTheDocument();
  });
});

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
