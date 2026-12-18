/**
 * Execution Mode selector (CLI vs Direct API vs Hybrid), Preflight diagnostics,
 * and Custom CLI Manifest management section for Settings -> Workers.
 */

import { useEffect, useState, type ReactElement } from "react";

import type {
  CustomCliTestResult,
  ExecutionMode,
  ExecutionModePreflight,
  GlobalExecutionModeResponse,
} from "../../api/types";
import { useSettingsStore } from "../../store/settings";
import { Badge, Button } from "../ui/primitives";
import { CustomCliWizardModal } from "./CustomCliWizardModal";

export interface ExecutionModeSectionProps {
  projectId: string | null;
  onCatalogChanged?: () => void;
}

const MODE_LABELS: Record<ExecutionMode, string> = {
  cli: "CLI Subscription (No API Keys)",
  direct_api: "Direct API Keys",
  hybrid: "Hybrid (CLI + API)",
};

function deriveGlobalPreflight(globalState: GlobalExecutionModeResponse | null): ExecutionModePreflight | null {
  if (!globalState) return null;
  const mode = globalState.mode;
  const cliCount = globalState.available_cli_providers.length;
  const apiCount = globalState.configured_api_providers.length;
  const missing: string[] = [];
  if (mode === "cli" && cliCount === 0) {
    missing.push("No local CLI provider detected or signed in.");
  } else if (mode === "direct_api" && apiCount === 0) {
    missing.push("No Direct API provider keys configured.");
  } else if (mode === "hybrid" && cliCount === 0 && apiCount === 0) {
    missing.push("Configure a local CLI provider or an API provider key.");
  }
  const ready = missing.length === 0;
  return {
    mode,
    global_mode: mode,
    source: "global",
    ready,
    status: ready ? "ready" : "action_required",
    summary: ready
      ? `Global ${mode} mode ready.`
      : `Global ${mode} mode requires setup.`,
    missing_requirements: missing,
    configured_api_providers: globalState.configured_api_providers,
    available_cli_providers: globalState.available_cli_providers,
    available_worker_adapters: [],
    active_cli_provider: globalState.available_cli_providers[0] ?? null,
    active_coder_tool: null,
    active_reviewer_tool: null,
  };
}

export function ExecutionModeSection({
  projectId,
  onCatalogChanged,
}: ExecutionModeSectionProps): ReactElement {
  const executionMode = useSettingsStore((s) => s.executionMode);
  const projectExecutionModes = useSettingsStore((s) => s.projectExecutionModes);
  const executionModeLoading = useSettingsStore((s) => s.executionModeLoading);
  const executionModeError = useSettingsStore((s) => s.executionModeError);
  const customClis = useSettingsStore((s) => s.customClis);
  const customCliErrors = useSettingsStore((s) => s.customCliErrors);
  const customClisLoading = useSettingsStore((s) => s.customClisLoading);
  const customCliError = useSettingsStore((s) => s.customCliError);
  const showExtraProviders = useSettingsStore((s) => s.showExtraProviders);

  const loadGlobalExecutionMode = useSettingsStore((s) => s.loadGlobalExecutionMode);
  const setGlobalExecutionMode = useSettingsStore((s) => s.setGlobalExecutionMode);
  const loadProjectExecutionMode = useSettingsStore((s) => s.loadProjectExecutionMode);
  const setProjectExecutionMode = useSettingsStore((s) => s.setProjectExecutionMode);
  const loadCustomClis = useSettingsStore((s) => s.loadCustomClis);
  const deleteCustomCli = useSettingsStore((s) => s.deleteCustomCli);
  const testCustomCli = useSettingsStore((s) => s.testCustomCli);

  const [wizardOpen, setWizardOpen] = useState<boolean>(false);
  const [testingToolId, setTestingToolId] = useState<string | null>(null);
  const [deletingToolId, setDeletingToolId] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, CustomCliTestResult>>({});

  useEffect(() => {
    void loadGlobalExecutionMode();
    void loadCustomClis();
    if (projectId) {
      void loadProjectExecutionMode(projectId);
    }
  }, [loadCustomClis, loadGlobalExecutionMode, loadProjectExecutionMode, projectId]);

  const activeGlobalMode: ExecutionMode = executionMode?.mode ?? "hybrid";
  const projectModeState = projectId ? projectExecutionModes[projectId] : undefined;
  const effectivePreflight: ExecutionModePreflight | null = projectId
    ? (projectModeState?.preflight ?? deriveGlobalPreflight(executionMode))
    : deriveGlobalPreflight(executionMode);

  const refreshPreflight = async (): Promise<void> => {
    if (projectId) {
      await loadProjectExecutionMode(projectId);
      return;
    }
    await loadGlobalExecutionMode();
  };

  const handleSelectGlobalMode = async (mode: ExecutionMode): Promise<void> => {
    await setGlobalExecutionMode(mode);
    await refreshPreflight();
  };

  const handleProjectOverride = async (mode: ExecutionMode | null): Promise<void> => {
    if (!projectId) return;
    if (mode === null) {
      await setProjectExecutionMode(projectId, { use_global: true });
    } else {
      await setProjectExecutionMode(projectId, { mode, use_global: false });
    }
  };

  const handleTestCustomCli = async (toolId: string): Promise<void> => {
    setTestingToolId(toolId);
    try {
      const result = await testCustomCli(toolId);
      setTestResults((prev) => ({ ...prev, [toolId]: result }));
    } catch {
      // handled in store error state
    } finally {
      setTestingToolId(null);
    }
  };

  const handleDeleteCustomCli = async (toolId: string): Promise<void> => {
    setDeletingToolId(toolId);
    try {
      await deleteCustomCli(toolId);
      setTestResults((prev) => {
        const next = { ...prev };
        delete next[toolId];
        return next;
      });
      await refreshPreflight();
      onCatalogChanged?.();
    } catch {
      // handled in store error state
    } finally {
      setDeletingToolId(null);
    }
  };

  const projectIsOverridden = projectModeState?.source === "project";

  return (
    <section
      data-testid="execution-mode-section"
      className="space-y-3 rounded-lg border border-border bg-[var(--color-surface)] p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-xs font-semibold text-foreground">
            Execution Mode &amp; Zero-API-Key Routing
          </h3>
          <p className="text-[0.6875rem] text-[var(--color-fg-muted)]">
            Switch between local CLI subscription quota and direct cloud/local HTTP API keys without restarting.
          </p>
        </div>
        <span data-testid="global-mode-badge">
          <Badge tone={activeGlobalMode === "cli" ? "success" : "info"}>
            Global: {MODE_LABELS[activeGlobalMode]}
          </Badge>
        </span>
      </div>

      {/* Two primary mode cards + compact Hybrid toggle */}
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Global execution mode">
        <button
          type="button"
          role="radio"
          aria-checked={activeGlobalMode === "cli"}
          data-testid="mode-card-cli"
          disabled={executionModeLoading}
          onClick={() => {
            void handleSelectGlobalMode("cli");
          }}
          className={`cursor-pointer rounded-md border p-3 text-left transition-colors ${
            activeGlobalMode === "cli"
              ? "border-primary bg-primary/15 text-foreground"
              : "border-border bg-background/60 text-foreground hover:bg-raised"
          }`}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold">Use CLI Subscription / Local CLI</span>
            <Badge tone="success">No API Keys</Badge>
          </div>
          <p className="mt-1 text-[0.6875rem] text-[var(--color-fg-muted)]">
            {showExtraProviders
              ? "Routes Brain planning and coding tasks through your installed CLI session (Antigravity, Claude Code, Codex, Gemini, or Custom CLIs)."
              : "Routes Prompt Studio and coding tasks through your Antigravity or Gemini CLI session quota."}
          </p>
        </button>

        <button
          type="button"
          role="radio"
          aria-checked={activeGlobalMode === "direct_api"}
          data-testid="mode-card-direct_api"
          disabled={executionModeLoading}
          onClick={() => {
            void handleSelectGlobalMode("direct_api");
          }}
          className={`cursor-pointer rounded-md border p-3 text-left transition-colors ${
            activeGlobalMode === "direct_api"
              ? "border-primary bg-primary/15 text-foreground"
              : "border-border bg-background/60 text-foreground hover:bg-raised"
          }`}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold">Use Direct API Keys</span>
            <Badge tone="neutral">HTTP Endpoints</Badge>
          </div>
          <p className="mt-1 text-[0.6875rem] text-[var(--color-fg-muted)]">
            {showExtraProviders
              ? "Calls configured Anthropic, OpenAI, Gemini, OpenRouter, or Ollama API providers directly."
              : "Calls your Google Gemini API key directly with zero extra provider overhead."}
          </p>
        </button>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-background/50 px-2.5 py-1.5">
        <div className="text-[0.6875rem] text-[var(--color-fg-muted)]">
          Need automatic fallback across both CLI tools and API keys?
        </div>
        <Button
          variant={activeGlobalMode === "hybrid" ? "primary" : "secondary"}
          size="sm"
          disabled={executionModeLoading}
          data-testid="mode-card-hybrid"
          onClick={() => {
            void handleSelectGlobalMode("hybrid");
          }}
        >
          {activeGlobalMode === "hybrid" ? "Hybrid Active (CLI + API)" : "Use Hybrid Mode"}
        </Button>
      </div>

      {/* Per-project override controls */}
      {projectId && (
        <div
          data-testid="project-execution-mode-row"
          className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-background/40 px-2.5 py-2"
        >
          <div className="space-y-0.5">
            <div className="flex items-center gap-2">
              <span className="font-medium text-foreground">Project Override</span>
              <span data-testid="project-mode-source-badge">
                <Badge tone={projectIsOverridden ? "warning" : "neutral"}>
                  {projectIsOverridden ? "Project Override" : "Inheriting Global"}
                </Badge>
              </span>
            </div>
            <p className="text-[0.6875rem] text-[var(--color-fg-muted)]">
              Effective project mode:{" "}
              <span className="font-mono text-foreground">
                {projectModeState?.mode ?? activeGlobalMode}
              </span>
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-1">
            <Button
              variant={!projectIsOverridden ? "primary" : "ghost"}
              size="sm"
              disabled={executionModeLoading}
              data-testid="project-mode-inherit"
              onClick={() => {
                void handleProjectOverride(null);
              }}
            >
              Use Global
            </Button>
            {(["cli", "direct_api", "hybrid"] as const).map((m) => {
              const selected = projectIsOverridden && projectModeState?.mode === m;
              return (
                <Button
                  key={m}
                  variant={selected ? "primary" : "secondary"}
                  size="sm"
                  disabled={executionModeLoading}
                  data-testid={`project-mode-${m}`}
                  onClick={() => {
                    void handleProjectOverride(m);
                  }}
                >
                  {m === "cli" ? "Force CLI" : m === "direct_api" ? "Force API" : "Force Hybrid"}
                </Button>
              );
            })}
          </div>
        </div>
      )}

      {executionModeError && (
        <div
          role="alert"
          data-testid="execution-mode-error"
          className="rounded border border-rose-500/60 bg-rose-950/40 px-2.5 py-1.5 text-rose-200"
        >
          {executionModeError}
        </div>
      )}

      {/* Live Preflight Readiness Alert */}
      {effectivePreflight && (
        <div
          data-testid="execution-mode-preflight"
          className={`rounded border p-2.5 space-y-1.5 ${
            effectivePreflight.ready
              ? "border-emerald-700/60 bg-emerald-950/25 text-emerald-100"
              : "border-amber-700/60 bg-amber-950/30 text-amber-100"
          }`}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold">Preflight: {effectivePreflight.summary}</span>
            <Badge tone={effectivePreflight.ready ? "success" : "warning"}>
              {effectivePreflight.ready ? "Ready" : "Action Required"}
            </Badge>
          </div>
          {effectivePreflight.missing_requirements.length > 0 && (
            <ul
              data-testid="preflight-missing-list"
              className="list-disc pl-4 text-[0.6875rem] space-y-0.5 text-amber-200"
            >
              {effectivePreflight.missing_requirements.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          )}
          <div className="flex flex-wrap gap-2 text-[0.6875rem] text-[var(--color-fg-muted)]">
            <span>
              CLI Providers:{" "}
              <span className="font-mono text-foreground">
                {effectivePreflight.available_cli_providers.join(", ") || "none"}
              </span>
            </span>
            <span>
              API Providers:{" "}
              <span className="font-mono text-foreground">
                {effectivePreflight.configured_api_providers.join(", ") || "none"}
              </span>
            </span>
            <span>
              Workers:{" "}
              <span className="font-mono text-foreground">
                {effectivePreflight.available_worker_adapters.join(", ") || "none"}
              </span>
            </span>
          </div>
        </div>
      )}

      {/* Custom CLI Manifest Onboarding Section */}
      <div
        data-testid="custom-clis-panel"
        className="space-y-2 border-t border-border pt-2.5"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h4 className="font-semibold text-foreground">Custom CLI Manifests</h4>
            <p className="text-[0.6875rem] text-[var(--color-fg-muted)]">
              Onboard any local coding CLI via declarative TOML without writing Python code.
            </p>
          </div>
          <Button
            variant="secondary"
            size="sm"
            data-testid="open-custom-cli-wizard-btn"
            onClick={() => setWizardOpen(true)}
          >
            + Add Custom CLI
          </Button>
        </div>

        {customCliError && (
          <div
            role="alert"
            data-testid="custom-cli-error"
            className="rounded border border-rose-500/60 bg-rose-950/40 px-2.5 py-1.5 text-rose-200"
          >
            {customCliError}
          </div>
        )}

        {customCliErrors.length > 0 && (
          <div
            data-testid="custom-cli-manifest-warnings"
            className="rounded border border-amber-700/60 bg-amber-950/30 px-2.5 py-1.5 text-[0.6875rem] text-amber-200"
          >
            Manifest load warnings: {customCliErrors.join("; ")}
          </div>
        )}

        {customClisLoading && customClis.length === 0 ? (
          <div className="text-[0.6875rem] text-muted">Loading custom CLI manifests...</div>
        ) : customClis.length === 0 ? (
          <div
            data-testid="custom-cli-empty"
            className="rounded border border-dashed border-border px-2.5 py-2 text-[0.6875rem] text-muted"
          >
            No custom CLI manifests registered yet.
          </div>
        ) : (
          <ul className="space-y-1.5">
            {customClis.map((cli) => {
              const probeRes = testResults[cli.tool_id];
              return (
                <li
                  key={cli.tool_id}
                  data-testid={`custom-cli-row-${cli.tool_id}`}
                  className="rounded border border-border bg-background/50 p-2 space-y-1.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0">
                      <span className="font-semibold text-foreground">{cli.display_name}</span>
                      <span className="ml-2 font-mono text-[0.6875rem] text-muted">{cli.tool_id}</span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <Badge tone="neutral">{cli.prompt_via}</Badge>
                      <Button
                        variant="secondary"
                        size="sm"
                        loading={testingToolId === cli.tool_id}
                        data-testid={`custom-cli-test-btn-${cli.tool_id}`}
                        onClick={() => {
                          void handleTestCustomCli(cli.tool_id);
                        }}
                      >
                        Test
                      </Button>
                      <Button
                        variant="ghost"
                        size="sm"
                        loading={deletingToolId === cli.tool_id}
                        data-testid={`custom-cli-delete-btn-${cli.tool_id}`}
                        onClick={() => {
                          void handleDeleteCustomCli(cli.tool_id);
                        }}
                      >
                        Delete
                      </Button>
                    </div>
                  </div>
                  <div className="font-mono text-[0.6875rem] text-[var(--color-fg-muted)]">
                    {cli.command.join(" ")}
                  </div>
                  {probeRes && (
                    <div
                      data-testid={`custom-cli-test-result-${cli.tool_id}`}
                      className={`rounded px-2 py-1 text-[0.6875rem] ${
                        probeRes.ok
                          ? "bg-emerald-950/40 text-emerald-200"
                          : "bg-amber-950/40 text-amber-200"
                      }`}
                    >
                      {probeRes.ok
                        ? `OK${probeRes.version ? ` (${probeRes.version})` : ""}: ${probeRes.detail}`
                        : `Failed: ${probeRes.detail}`}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </div>

      <CustomCliWizardModal
        open={wizardOpen}
        onClose={() => setWizardOpen(false)}
        onCreated={() => {
          void refreshPreflight();
          onCatalogChanged?.();
        }}
      />
    </section>
  );
}
