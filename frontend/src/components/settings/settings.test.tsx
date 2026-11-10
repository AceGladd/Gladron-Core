import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import {
  codemap as codemapApi,
  control as controlApi,
  doctor as doctorApi,
  llm as llmApi,
  projects as projectsApi,
  vault as vaultApi,
  workers as workersApi,
} from "../../api/endpoints";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import type { CatalogResponse, RouteEntry } from "../../api/types";
import {
  MiniWidget,
  Onboarding,
  SettingsModal,
  validateCustomEndpoint,
} from "./SettingsModal";
import { ModelsPanel, PURPOSE_KEYS } from "./ModelsPanel";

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
      const setKeyBtn = groqRow.querySelector("button")!;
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
      const setKeyBtn = groqRow.querySelector("button")!;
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
  });

  // ==========================================================================
  // Safety Modes & Budget
  // ==========================================================================

  describe("Safety Modes and Budget", () => {
    it("safety modes are read-only with source 'set in policy.toml' when no endpoint exists", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="safety"
          hasSafetyModesApi={false}
        />
      );

      expect(screen.getByText("set in policy.toml")).toBeInTheDocument();
      expect(screen.getByTestId("safety-readonly-panel")).toHaveTextContent("warn");
      expect(screen.getByTestId("safety-readonly-panel")).toHaveTextContent("advisory");
      expect(screen.queryByTestId("safety-controls-panel")).toBeNull();
    });

    it("safety modes provide controls when endpoint exists", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="safety"
          hasSafetyModesApi={true}
        />
      );

      expect(screen.getByTestId("safety-controls-panel")).toBeInTheDocument();
      expect(screen.getByLabelText("Mutation mode")).toBeInTheDocument();
    });

    it("budget displays daily quota and spend", () => {
      render(
        <SettingsModal
          open={true}
          onClose={vi.fn()}
          defaultTab="budget"
          hasBudgetEditEndpoint={false}
        />
      );

      expect(screen.getByTestId("budget-display")).toHaveTextContent("$5.00");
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

      // Now at Step 2
      expect(screen.getByTestId("onboarding-step-2")).toBeInTheDocument();
      const skipBtn2 = screen.getByRole("button", { name: "Skip for now" });
      fireEvent.click(skipBtn2);

      // Now at Step 3
      expect(screen.getByTestId("onboarding-step-3")).toBeInTheDocument();
      const skipBtn3 = screen.getByRole("button", { name: "Skip for now" });
      fireEvent.click(skipBtn3);

      // Now at Step 4
      expect(screen.getByTestId("onboarding-step-4")).toBeInTheDocument();
      const skipBtn4 = screen.getByRole("button", { name: "Skip for now" });
      fireEvent.click(skipBtn4);

      // Now at Step 5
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
  let putRoutesSpy: MockInstance;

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
    putRoutesSpy = vi.spyOn(llmApi, "putRoutes").mockResolvedValue({ ok: true });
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

  it("lists the selected brand models with project usage numbers", () => {
    render(<ModelsPanel projectId="p1" />);

    fireEvent.click(screen.getByTestId("brand-row-openai"));

    expect(screen.getByTestId("model-row-openai-large")).toBeInTheDocument();
    expect(screen.getByTestId("model-usage-openai-large")).toHaveTextContent(
      "120 in · 30 out · 4 calls · $0.12",
    );
    expect(screen.getByTestId("model-row-openai-large")).toHaveTextContent(
      "$3/M in · $15/M out",
    );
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

  it("saves default primary and fallback for project A without touching project B", async () => {
    vi.useFakeTimers();
    render(<ModelsPanel projectId="p1" />);

    fireEvent.change(screen.getByLabelText("Default primary brand"), {
      target: { value: "openai" },
    });
    fireEvent.change(screen.getByLabelText("Default fallback brand"), {
      target: { value: "gemini" },
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });

    expect(putRoutesSpy).toHaveBeenCalledWith("p1", {
      routes: {
        default: {
          provider: "openai",
          model: "openai-large",
          fallback_provider: "gemini",
          fallback_model: "gemini-large",
        },
      },
    });
    expect(useSettingsStore.getState().routesByProject["p2"]?.default).toEqual({
      provider: "openai",
      model: "openai-mini",
    });
    vi.useRealTimers();
  });

  it("shows exactly the 9 real purposes and rejects fallback equal to primary inline", async () => {
    vi.useFakeTimers();
    render(<ModelsPanel projectId="p1" />);

    fireEvent.click(screen.getByRole("button", { name: "Per-purpose overrides" }));

    expect(PURPOSE_KEYS).toEqual([
      "chat",
      "decompose",
      "inception",
      "diagnose",
      "audit",
      "red_team",
      "research",
      "preflight",
      "summarize",
    ]);
    expect(screen.getAllByTestId(/^purpose-row-/)).toHaveLength(9);

    fireEvent.change(screen.getByLabelText("Default fallback brand"), {
      target: { value: "anthropic" },
    });
    fireEvent.change(screen.getByLabelText("Default fallback model"), {
      target: { value: "anthropic-large" },
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });

    expect(screen.getByTestId("route-validation-error")).toHaveTextContent(
      "Fallback must differ from the primary model.",
    );
    expect(putRoutesSpy).not.toHaveBeenCalled();
    vi.useRealTimers();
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

