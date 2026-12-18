import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { llm as llmApi, workers as workersApi } from "../../api/endpoints";
import type {
  CustomCliItem,
  GlobalExecutionModeResponse,
  ProjectExecutionModeResponse,
} from "../../api/types";
import { useSettingsStore } from "../../store/settings";
import { ExecutionModeSection } from "./ExecutionModeSection";

function ensureDialogPolyfill(): void {
  if (typeof HTMLDialogElement === "undefined") return;
  if (!HTMLDialogElement.prototype.showModal) {
    HTMLDialogElement.prototype.showModal = function showModal(this: HTMLDialogElement) {
      this.setAttribute("open", "");
    };
  }
  if (!HTMLDialogElement.prototype.close) {
    HTMLDialogElement.prototype.close = function close(this: HTMLDialogElement) {
      this.removeAttribute("open");
    };
  }
}

const GLOBAL_HYBRID: GlobalExecutionModeResponse = {
  mode: "hybrid",
  available_modes: ["cli", "direct_api", "hybrid"],
  configured_api_providers: [],
  available_cli_providers: ["antigravity"],
};

const PROJECT_MISSING_CLI: ProjectExecutionModeResponse = {
  project_id: "p1",
  mode: "direct_api",
  global_mode: "hybrid",
  source: "project",
  cli_provider: null,
  preflight: {
    mode: "direct_api",
    global_mode: "hybrid",
    source: "project",
    ready: false,
    status: "action_required",
    summary: "Direct API mode requires at least one configured API key.",
    missing_requirements: ["No API provider key is configured in Vault."],
    configured_api_providers: [],
    available_cli_providers: ["antigravity"],
    available_worker_adapters: ["agy"],
    active_cli_provider: "antigravity",
    active_coder_tool: "agy",
    active_reviewer_tool: null,
  },
};

const SAMPLE_CUSTOM_CLI: CustomCliItem = {
  tool_id: "my_qwen",
  name: "my_qwen",
  display_name: "My Qwen CLI",
  command: ["qwen-cli", "--headless", "{prompt}"],
  prompt_via: "arg",
  cwd_mode: "process_cwd",
  version_args: ["--version"],
  quota_patterns: ["rate limit"],
  auth_patterns: ["not logged in"],
  timeout_s: 300,
  default_model: "qwen-coder",
  compatible_providers: ["qwen"],
  docs_url: "",
  env_var_name: "",
  requires_api_key: false,
  raw_toml: 'name = "my_qwen"\ndisplay_name = "My Qwen CLI"\ncommand = ["qwen-cli", "--headless", "{prompt}"]\n',
  installed: true,
  resolved_path: "C:/tools/qwen-cli.exe",
};

describe("ExecutionModeSection & CustomCliWizardModal", () => {
  beforeEach(() => {
    ensureDialogPolyfill();
    useSettingsStore.setState({
      uiMode: "focus",
      executionMode: null,
      projectExecutionModes: {},
      executionModeLoading: false,
      executionModeError: null,
      customClis: [],
      customCliErrors: [],
      customClisLoading: false,
      customCliError: null,
    });
    vi.spyOn(llmApi, "globalExecutionMode").mockResolvedValue(GLOBAL_HYBRID);
    vi.spyOn(llmApi, "projectExecutionMode").mockResolvedValue(PROJECT_MISSING_CLI);
    vi.spyOn(workersApi.customClis, "list").mockResolvedValue({
      items: [SAMPLE_CUSTOM_CLI],
      errors: [],
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders global mode cards, project override badge, and preflight missing requirements", async () => {
    render(<ExecutionModeSection projectId="p1" />);

    expect(await screen.findByTestId("mode-card-cli")).toBeInTheDocument();
    expect(screen.getByTestId("mode-card-direct_api")).toBeInTheDocument();
    expect(screen.getByTestId("mode-card-hybrid")).toBeInTheDocument();

    expect(await screen.findByTestId("preflight-missing-list")).toHaveTextContent(
      "No API provider key is configured in Vault.",
    );
    expect(screen.getByTestId("project-mode-source-badge")).toHaveTextContent("Project Override");
  });

  it("switches global mode to CLI and supports resetting project override to Inheriting Global", async () => {
    const setGlobalSpy = vi.spyOn(llmApi, "setGlobalExecutionMode").mockResolvedValue({
      ...GLOBAL_HYBRID,
      mode: "cli",
    });
    const setProjSpy = vi.spyOn(llmApi, "setProjectExecutionMode").mockResolvedValue({
      ...PROJECT_MISSING_CLI,
      mode: "cli",
      global_mode: "cli",
      source: "global",
      preflight: {
        ...PROJECT_MISSING_CLI.preflight,
        mode: "cli",
        global_mode: "cli",
        source: "global",
        ready: true,
        status: "ready",
        summary: "CLI Subscription mode ready via antigravity.",
        missing_requirements: [],
      },
    });

    render(<ExecutionModeSection projectId="p1" />);
    await screen.findByTestId("mode-card-cli");

    fireEvent.click(screen.getByTestId("mode-card-cli"));
    await waitFor(() => {
      expect(setGlobalSpy).toHaveBeenCalledWith("cli");
    });

    fireEvent.click(screen.getByTestId("project-mode-inherit"));
    await waitFor(() => {
      expect(setProjSpy).toHaveBeenCalledWith("p1", { use_global: true });
    });
    expect(screen.getByTestId("project-mode-source-badge")).toHaveTextContent("Inheriting Global");
  });

  it("validates forbidden shells in CustomCliWizardModal and supports create, test, and delete", async () => {
    const onCatalogChanged = vi.fn();
    const createdItem: CustomCliItem = {
      ...SAMPLE_CUSTOM_CLI,
      tool_id: "new_coder",
      name: "new_coder",
      display_name: "New Coder CLI",
      command: ["new-coder", "exec"],
    };
    const createSpy = vi.spyOn(workersApi.customClis, "create").mockResolvedValue({
      created: true,
      manifest_path: "C:/data/custom_clis/new_coder.toml",
      item: createdItem,
      tool: {
        tool_id: "new_coder",
        display_name: "New Coder CLI",
        brand: "custom",
        binary_names: ["new-coder"],
        installed: true,
        resolved_path: "C:/tools/new-coder.exe",
        version: "1.0.0",
        default_model: "default",
        available_models: [],
        setup_steps: [],
        docs_url: "",
        env_var_name: "",
        requires_api_key: false,
        is_custom: true,
      },
    });
    const testSpy = vi.spyOn(workersApi.customClis, "test").mockResolvedValue({
      tool_id: "my_qwen",
      ok: true,
      detail: "Binary responded cleanly",
      version: "1.2.0",
      resolved_path: "C:/tools/qwen-cli.exe",
      probe_command: ["qwen-cli", "--version"],
      dispatch_preview: ["qwen-cli", "--headless", "{prompt}"],
      prompt_via: "arg",
    });
    const removeSpy = vi.spyOn(workersApi.customClis, "remove").mockResolvedValue({
      deleted: true,
      tool_id: "my_qwen",
    });

    render(<ExecutionModeSection projectId="p1" onCatalogChanged={onCatalogChanged} />);
    await screen.findByTestId("custom-cli-row-my_qwen");

    // Test existing custom CLI row
    fireEvent.click(screen.getByTestId("custom-cli-test-btn-my_qwen"));
    await waitFor(() => {
      expect(testSpy).toHaveBeenCalledWith("my_qwen");
    });
    expect(await screen.findByTestId("custom-cli-test-result-my_qwen")).toHaveTextContent("1.2.0");

    // Open wizard and verify client-side forbidden shell guard
    fireEvent.click(screen.getByTestId("open-custom-cli-wizard-btn"));
    expect(await screen.findByTestId("custom-cli-wizard-form")).toBeInTheDocument();

    fireEvent.change(screen.getByTestId("custom-cli-input-name"), {
      target: { value: "bad_shell" },
    });
    fireEvent.change(screen.getByTestId("custom-cli-input-command"), {
      target: { value: "cmd.exe\n/c" },
    });
    fireEvent.submit(screen.getByTestId("custom-cli-wizard-form"));

    expect(await screen.findByTestId("custom-cli-wizard-error")).toHaveTextContent(
      /Shell executables .* are forbidden/i,
    );
    expect(createSpy).not.toHaveBeenCalled();

    // Fix command and submit valid manifest
    fireEvent.change(screen.getByTestId("custom-cli-input-name"), {
      target: { value: "new_coder" },
    });
    fireEvent.change(screen.getByTestId("custom-cli-input-display"), {
      target: { value: "New Coder CLI" },
    });
    fireEvent.change(screen.getByTestId("custom-cli-input-command"), {
      target: { value: "new-coder\nexec" },
    });
    fireEvent.submit(screen.getByTestId("custom-cli-wizard-form"));

    await waitFor(() => {
      expect(createSpy).toHaveBeenCalledTimes(1);
      expect(onCatalogChanged).toHaveBeenCalled();
    });

    // Delete existing custom CLI row
    fireEvent.click(screen.getByTestId("custom-cli-delete-btn-my_qwen"));
    await waitFor(() => {
      expect(removeSpy).toHaveBeenCalledWith("my_qwen");
    });
    expect(screen.queryByTestId("custom-cli-row-my_qwen")).not.toBeInTheDocument();
  });
});
