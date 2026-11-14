/**
 * SettingsModal, Onboarding, and MiniWidget components.
 *
 * Provides application configuration modal (Providers with secret masking,
 * Custom endpoint validation, Models & routing, Worker probes & priority,
 * Safety modes, Daily budget, and Doctor diagnostics), multi-step live Onboarding wizard,
 * and a compact 320x140 MiniWidget without navigation chrome.
 */

import {
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import type { ReactElement } from "react";

import {
  codemap as codemapApi,
  control as controlApi,
  doctor as doctorApi,
  llm as llmApi,
  projects as projectsApi,
  workers as workersApi,
} from "../../api/endpoints";
import { logUiEvent } from "../../api/uiLogger";
import type {
  CatalogModel,
  CliToolEntry,
  CliToolVerifyResponse,
  PrivacyConfig,
  ProbeResult,
  ProjectCliWorkerConfig,
} from "../../api/types";
import { ChevronDown, ChevronUp, PartyPopper } from "lucide-react";

import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import { BrandIcon } from "../ui/BrandIcon";
import {
  Badge,
  Button,
  Card,
  EmptyState,
} from "../ui/primitives";
import { Modal } from "../ui/primitives2";
import { ModelsPanel } from "./ModelsPanel";

// ============================================================================
// Types & Interfaces
// ============================================================================

export const BUILTIN_PROVIDERS = [
  "openai",
  "groq",
  "gemini",
  "anthropic",
  "ollama",
] as const;

export type BuiltinProvider = (typeof BUILTIN_PROVIDERS)[number];

export interface CustomEndpointData {
  name: string;
  baseUrl: string;
  keyName?: string | undefined;
  keyless?: boolean | undefined;
  confirmedRemote?: boolean | undefined;
}

export interface CustomEndpointValidationResult {
  valid: boolean;
  errors: Record<string, string>;
}

export interface DoctorCheckItem {
  check: string;
  status: "OK" | "WARN" | "FAIL";
  cause?: string | undefined;
  fix_command?: string | undefined;
}

export interface SafetyModesConfig {
  mutation_mode: "off" | "warn" | "block";
  red_team: "off" | "advisory" | "block_high";
  visual_gate: "off" | "auto" | "on";
  strict_mode: boolean;
}

export interface SettingsModalProps {
  open: boolean;
  onClose: () => void;
  projectId?: string | undefined;
  defaultTab?:
    | "providers"
    | "custom"
    | "models"
    | "workers"
    | "safety"
    | "budget"
    | "doctor"
    | undefined;
  hasCustomEndpointApi?: boolean | undefined;
  hasSafetyModesApi?: boolean | undefined;
  hasBudgetEditEndpoint?: boolean | undefined;
  hasDoctorEndpoint?: boolean | undefined;
  className?: string | undefined;
}

export interface OnboardingProps {
  projectId?: string | undefined;
  onComplete?: (() => void) | undefined;
  hasDoctorEndpoint?: boolean | undefined;
  className?: string | undefined;
}

export interface MiniWidgetProps {
  projectId?: string | undefined;
  forceRender?: boolean | undefined;
  initialRunState?: string | undefined;
  initialModuleTitle?: string | undefined;
  initialAttempt?: number | undefined;
  className?: string | undefined;
}

// ============================================================================
// Validation Helpers
// ============================================================================

const CUSTOM_ENDPOINT_RE = /^[a-z][a-z0-9_-]{1,30}$/;

export function validateCustomEndpoint(
  endpoint: CustomEndpointData
): CustomEndpointValidationResult {
  const errors: Record<string, string> = {};

  // 1. Name validation
  if (!endpoint.name || !CUSTOM_ENDPOINT_RE.test(endpoint.name)) {
    errors["name"] = "Name must match ^[a-z][a-z0-9_-]{1,30}$";
  } else if (
    BUILTIN_PROVIDERS.includes(endpoint.name as BuiltinProvider)
  ) {
    errors["name"] = `Name '${endpoint.name}' collides with built-in provider name`;
  }

  // 2. Base URL validation
  if (!endpoint.baseUrl || endpoint.baseUrl.trim().length === 0) {
    errors["baseUrl"] = "Base URL is required";
  } else {
    try {
      const parsed = new URL(endpoint.baseUrl);
      const host = parsed.hostname.toLowerCase();
      const isLoopback =
        host === "localhost" ||
        host === "127.0.0.1" ||
        host === "::1" ||
        host === "[::1]";

      if (parsed.username || parsed.password) {
        errors["baseUrl"] = "URL must not contain user credentials";
      }

      if (parsed.search) {
        errors["baseUrl"] = "URL must not contain query parameters";
      }

      if (!isLoopback) {
        if (parsed.protocol !== "https:") {
          errors["baseUrl"] = "Non-loopback URL must use HTTPS";
        }
        if (!endpoint.confirmedRemote) {
          errors["confirmedRemote"] =
            "Must confirm sending data to a remote server that is not this computer";
        }
      } else {
        if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
          errors["baseUrl"] = "Loopback URL must use HTTP or HTTPS";
        }
      }
    } catch {
      errors["baseUrl"] = "Invalid URL format";
    }
  }

  return {
    valid: Object.keys(errors).length === 0,
    errors,
  };
}

function defaultModelForProvider(provider: string, models: CatalogModel[]): string {
  return models.find((model) => model.provider === provider)?.id ?? "default";
}

function monotonicNow(): number {
  return typeof performance !== "undefined" ? performance.now() : Date.now();
}

function formatMtokPrice(price: number): string {
  return `$${price.toFixed(2)}`;
}

function formatContextWindow(tokens: number): string {
  if (tokens >= 1_000_000) {
    const millions = tokens / 1_000_000;
    return Number.isInteger(millions) ? `${millions}M` : `${millions.toFixed(1)}M`;
  }
  if (tokens >= 1_000) {
    return `${Math.round(tokens / 1_000)}k`;
  }
  return String(tokens);
}

function resolvePreferredCliModel(
  tool: CliToolEntry,
  config: ProjectCliWorkerConfig | null,
): string {
  if (
    config &&
    config.active_tool_id === tool.tool_id &&
    tool.available_models.some((m) => m.id === config.active_model_id)
  ) {
    return config.active_model_id;
  }
  if (tool.available_models.some((m) => m.id === tool.default_model)) {
    return tool.default_model;
  }
  return tool.available_models[0]?.id ?? tool.default_model ?? "";
}

// ============================================================================
// Coding CLI Tool Integration & 5-Step Setup Wizard
// ============================================================================

interface CliToolWizardSectionProps {
  projectId: string | null;
}

function CliToolWizardSection({ projectId }: CliToolWizardSectionProps): ReactElement {
  const modelSelectId = useId();
  const manualSelectRef = useRef<boolean>(false);

  const [tools, setTools] = useState<CliToolEntry[]>([]);
  const [syncedAt, setSyncedAt] = useState<string | null>(null);
  const [loadingCatalog, setLoadingCatalog] = useState<boolean>(true);
  const [selectedToolId, setSelectedToolId] = useState<string>("");
  const [selectedModelId, setSelectedModelId] = useState<string>("");
  const [projectConfig, setProjectConfig] = useState<ProjectCliWorkerConfig | null>(null);
  const [verifyResults, setVerifyResults] = useState<Record<string, CliToolVerifyResponse>>({});
  const [verifyingToolId, setVerifyingToolId] = useState<string | null>(null);
  const [savingConfig, setSavingConfig] = useState<boolean>(false);
  const [saveStatus, setSaveStatus] = useState<"idle" | "saved" | "error">("idle");
  const [saveError, setSaveError] = useState<string | null>(null);
  const [copiedStep, setCopiedStep] = useState<number | null>(null);
  const [copyFailedStep, setCopyFailedStep] = useState<number | null>(null);

  useEffect(() => {
    let cancelled = false;
    manualSelectRef.current = false;

    let loadedToolsCache: CliToolEntry[] = [];
    let loadedConfigCache: ProjectCliWorkerConfig | null = null;

    const applyPreferredSelection = (
      loadedTools: CliToolEntry[],
      loadedConfig: ProjectCliWorkerConfig | null,
    ): void => {
      if (manualSelectRef.current || loadedTools.length === 0) return;
      const preferredTool =
        (loadedConfig
          ? loadedTools.find((t) => t.tool_id === loadedConfig.active_tool_id)
          : undefined) ?? loadedTools[0];
      if (!preferredTool) return;
      setSelectedToolId(preferredTool.tool_id);
      setSelectedModelId(resolvePreferredCliModel(preferredTool, loadedConfig));
    };

    const catalogPromise = workersApi
      .catalog()
      .then((res) => {
        if (cancelled) return;
        loadedToolsCache = res.tools;
        setTools(res.tools);
        setSyncedAt(res.synced_at);
        applyPreferredSelection(res.tools, loadedConfigCache);
      })
      .catch(() => undefined);

    const configPromise = projectId
      ? workersApi
          .getProjectConfig(projectId)
          .then((cfg) => {
            if (cancelled) return;
            loadedConfigCache = cfg;
            setProjectConfig(cfg);
            if (loadedToolsCache.length > 0) {
              applyPreferredSelection(loadedToolsCache, cfg);
            }
          })
          .catch(() => undefined)
      : Promise.resolve();

    void Promise.all([catalogPromise, configPromise]).finally(() => {
      if (!cancelled) {
        setLoadingCatalog(false);
      }
    });

    return () => {
      cancelled = true;
    };
  }, [projectId]);

  const selectedTool =
    tools.find((t) => t.tool_id === selectedToolId) ?? tools[0] ?? null;

  const selectedModel =
    selectedTool?.available_models.find((m) => m.id === selectedModelId) ??
    selectedTool?.available_models[0] ??
    null;

  const activeVerifyResult = selectedTool ? verifyResults[selectedTool.tool_id] : undefined;

  const handleSelectTool = (tool: CliToolEntry): void => {
    manualSelectRef.current = true;
    setSelectedToolId(tool.tool_id);
    const nextModel = resolvePreferredCliModel(tool, projectConfig);
    setSelectedModelId(nextModel);
    setSaveStatus("idle");
    setSaveError(null);
    logUiEvent({
      category: "settings.workers",
      level: "INFO",
      component: "SettingsModal",
      message: `Selected CLI tool ${tool.tool_id}`,
      detail: { tool_id: tool.tool_id, model_id: nextModel },
    });
  };

  const handleSaveCliConfig = async (): Promise<void> => {
    if (!selectedTool || !projectId) return;
    const modelToSave = selectedModelId || selectedTool.default_model;
    setSavingConfig(true);
    setSaveStatus("idle");
    setSaveError(null);
    try {
      const updated = await workersApi.updateProjectConfig(projectId, {
        active_tool_id: selectedTool.tool_id,
        active_model_id: modelToSave,
        auto_sync_models: true,
      });
      setProjectConfig(updated);
      setSaveStatus("saved");
      logUiEvent({
        category: "settings.workers",
        level: "INFO",
        component: "SettingsModal",
        message: "Saved project Coding CLI tool and model configuration",
        detail: {
          project_id: projectId,
          tool_id: updated.active_tool_id,
          model_id: updated.active_model_id,
        },
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setSaveStatus("error");
      setSaveError(msg);
      logUiEvent({
        category: "settings.workers",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed saving CLI tool configuration: ${msg}`,
        detail: { project_id: projectId, tool_id: selectedTool.tool_id, error: msg },
      });
    } finally {
      setSavingConfig(false);
    }
  };

  const handleVerifyTool = async (): Promise<void> => {
    if (!selectedTool) return;
    const toolId = selectedTool.tool_id;
    setVerifyingToolId(toolId);
    try {
      const res = await workersApi.verifyTool(toolId);
      setVerifyResults((prev) => ({ ...prev, [toolId]: res }));
      setTools((prev) =>
        prev.map((item) => (item.tool_id === res.tool.tool_id ? res.tool : item)),
      );
      logUiEvent({
        category: "settings.workers",
        level: res.ready ? "INFO" : "WARN",
        component: "SettingsModal",
        message: `Verified CLI tool ${toolId}: ${res.ready ? "ready" : "setup required"}`,
        detail: { tool_id: toolId, ready: res.ready },
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setVerifyResults((prev) => ({
        ...prev,
        [toolId]: {
          tool: selectedTool,
          ready: false,
          diagnostic: msg,
        },
      }));
      logUiEvent({
        category: "settings.workers",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed verifying CLI tool ${toolId}: ${msg}`,
        detail: { tool_id: toolId, error: msg },
      });
    } finally {
      setVerifyingToolId(null);
    }
  };

  const handleCopyStepCommand = async (cmd: string, stepNumber: number): Promise<void> => {
    try {
      if (typeof navigator === "undefined" || !navigator.clipboard?.writeText) {
        throw new Error("Clipboard API unavailable");
      }
      await navigator.clipboard.writeText(cmd);
      setCopyFailedStep(null);
      setCopiedStep(stepNumber);
      logUiEvent({
        category: "settings.workers",
        level: "INFO",
        component: "SettingsModal",
        message: `Copied CLI setup step ${stepNumber} command`,
        detail: { tool_id: selectedTool?.tool_id, step_number: stepNumber },
      });
      setTimeout(() => {
        setCopiedStep((prev) => (prev === stepNumber ? null : prev));
      }, 2000);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setCopyFailedStep(stepNumber);
      logUiEvent({
        category: "settings.workers",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed copying CLI setup step ${stepNumber} command: ${msg}`,
        detail: { tool_id: selectedTool?.tool_id, step_number: stepNumber, error: msg },
      });
    }
  };

  return (
    <Card
      title="Coding CLI Tool Integration & Model Sync"
      actions={
        syncedAt ? (
          <Badge tone="neutral">{`Synced: ${syncedAt.slice(0, 10)}`}</Badge>
        ) : undefined
      }
    >
      <div className="space-y-4" data-testid="cli-tool-wizard">
        {loadingCatalog && tools.length === 0 ? (
          <div className="text-[var(--color-fg-muted)]">Loading coding CLI catalog...</div>
        ) : tools.length === 0 ? (
          <div className="text-[var(--color-fg-muted)]">
            No Coding CLI catalog entries available.
          </div>
        ) : (
          <>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
              {tools.map((tool) => {
                const isSelected = selectedTool?.tool_id === tool.tool_id;
                return (
                  <button
                    key={tool.tool_id}
                    type="button"
                    data-testid={`cli-tool-card-${tool.tool_id}`}
                    aria-pressed={isSelected}
                    onClick={() => handleSelectTool(tool)}
                    className={`cursor-pointer rounded-md border p-3 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                      isSelected
                        ? "border-primary bg-primary/10"
                        : "border-border bg-[var(--color-surface)] hover:border-primary/60 hover:bg-raised"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-2">
                        <BrandIcon brand={tool.brand} size={18} />
                        <span className="truncate font-semibold text-sm text-foreground">
                          {tool.display_name}
                        </span>
                      </div>
                      <Badge tone={tool.installed ? "success" : "warning"} className="shrink-0">
                        {tool.installed
                          ? `Installed${tool.version ? ` v${tool.version}` : ""}`
                          : "Setup Required"}
                      </Badge>
                    </div>
                    <div
                      className="mt-1.5 truncate font-mono text-[11px] text-muted"
                      title={tool.resolved_path ?? tool.binary_names.join(", ")}
                    >
                      {tool.resolved_path ?? tool.binary_names[0] ?? "Not found on PATH"}
                    </div>
                  </button>
                );
              })}
            </div>

            {selectedTool && (
              <div className="space-y-4 rounded-md border border-border bg-[var(--color-surface-hover)] p-3.5">
                <div className="flex flex-wrap items-end justify-between gap-3">
                  <div className="min-w-[260px] flex-1 space-y-1">
                    <label
                      htmlFor={modelSelectId}
                      className="block font-medium text-foreground"
                    >
                      {`Active Model for ${selectedTool.display_name}`}
                    </label>
                    <select
                      id={modelSelectId}
                      data-testid="cli-tool-model-select"
                      aria-label="Active CLI model"
                      value={selectedModel?.id ?? selectedModelId}
                      onChange={(e) => {
                        setSelectedModelId(e.target.value);
                        setSaveStatus("idle");
                        setSaveError(null);
                      }}
                      className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 text-xs text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                    >
                      {selectedTool.available_models.map((m) => (
                        <option key={m.id} value={m.id}>
                          {`${m.display_name} — ${formatMtokPrice(m.input_price_per_mtok)} / ${formatMtokPrice(m.output_price_per_mtok)} per 1M tokens · ${formatContextWindow(m.context_window)}`}
                        </option>
                      ))}
                    </select>
                    {selectedModel && (
                      <div
                        data-testid="cli-selected-model-meta"
                        className="flex flex-wrap items-center gap-2 pt-0.5 font-mono text-[11px] text-muted"
                      >
                        <span>{`Provider: ${selectedModel.provider}`}</span>
                        <span>·</span>
                        <span>{`${formatMtokPrice(selectedModel.input_price_per_mtok)} / ${formatMtokPrice(selectedModel.output_price_per_mtok)} per 1M tokens`}</span>
                        <span>·</span>
                        <span>{`Context: ${formatContextWindow(selectedModel.context_window)}`}</span>
                      </div>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      variant="primary"
                      size="sm"
                      data-testid="cli-tool-save-btn"
                      loading={savingConfig}
                      disabled={!projectId || savingConfig || selectedTool.available_models.length === 0}
                      onClick={() => {
                        void handleSaveCliConfig();
                      }}
                    >
                      Save CLI Tool & Model
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      data-testid="cli-tool-verify-btn"
                      loading={verifyingToolId === selectedTool.tool_id}
                      disabled={verifyingToolId === selectedTool.tool_id}
                      onClick={() => {
                        void handleVerifyTool();
                      }}
                    >
                      Verify & Probe CLI Now
                    </Button>
                  </div>
                </div>

                {(saveStatus === "saved" || saveStatus === "error") && (
                  <div data-testid="cli-tool-save-status" className="flex items-center gap-2">
                    {saveStatus === "saved" ? (
                      <Badge tone="success">CLI configuration saved</Badge>
                    ) : (
                      <Badge tone="danger">{`Save failed: ${saveError ?? "error"}`}</Badge>
                    )}
                  </div>
                )}

                {activeVerifyResult && (
                  <div
                    data-testid="cli-tool-verify-result"
                    className={`rounded border p-2.5 text-xs ${
                      activeVerifyResult.ready
                        ? "border-emerald-700/60 bg-emerald-950/30 text-emerald-200"
                        : "border-amber-700/60 bg-amber-950/30 text-amber-200"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold">
                        {activeVerifyResult.ready
                          ? `${activeVerifyResult.tool.display_name} Verified Ready`
                          : `${activeVerifyResult.tool.display_name} Requires Setup`}
                      </span>
                      <Badge tone={activeVerifyResult.ready ? "success" : "warning"}>
                        {activeVerifyResult.ready ? "Ready" : "Setup Required"}
                      </Badge>
                    </div>
                    <div className="mt-1 font-mono text-[11px]">{activeVerifyResult.diagnostic}</div>
                  </div>
                )}

                <div className="space-y-2" data-testid="cli-setup-steps">
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-foreground">
                      {`5-Step Setup & Integration Guide (${selectedTool.display_name})`}
                    </span>
                    <span className="font-mono text-[11px] text-muted">
                      {`Env: ${selectedTool.env_var_name}`}
                    </span>
                  </div>
                  <ol className="space-y-2">
                    {selectedTool.setup_steps.map((step) => (
                      <li
                        key={step.step_number}
                        data-testid={`cli-setup-step-${step.step_number}`}
                        className="rounded border border-border bg-[var(--color-surface)] p-2.5 space-y-1.5"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex items-center gap-2">
                            <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-primary/20 font-mono text-[11px] font-bold text-primary">
                              {step.step_number}
                            </span>
                            <span className="font-semibold text-foreground">{step.title}</span>
                          </div>
                          {copyFailedStep === step.step_number && (
                            <span className="text-[11px] text-red-400">Copy failed</span>
                          )}
                        </div>
                        <p className="text-[var(--color-fg-muted)]">{step.description}</p>
                        <div className="flex items-center justify-between gap-2 rounded border border-border bg-background px-2.5 py-1.5">
                          <code className="min-w-0 flex-1 overflow-x-auto font-mono text-[11px] text-foreground">
                            {step.command}
                          </code>
                          <Button
                            variant="ghost"
                            size="sm"
                            data-testid={`cli-step-copy-${step.step_number}`}
                            onClick={() => {
                              void handleCopyStepCommand(step.command, step.step_number);
                            }}
                          >
                            {copiedStep === step.step_number
                              ? "Copied"
                              : copyFailedStep === step.step_number
                              ? "Copy failed"
                              : "Copy"}
                          </Button>
                        </div>
                        <div className="text-[11px] text-muted">
                          {`Verify: ${step.verification_hint}`}
                        </div>
                      </li>
                    ))}
                  </ol>
                </div>
              </div>
            )}
          </>
        )}
      </div>
    </Card>
  );
}

// ============================================================================
// SettingsModal Component
// ============================================================================

export function SettingsModal({
  open,
  onClose,
  projectId,
  defaultTab = "providers",
  hasCustomEndpointApi = true,
  hasSafetyModesApi = true,
  hasBudgetEditEndpoint = true,
  hasDoctorEndpoint = true,
  className,
}: SettingsModalProps): ReactElement | null {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const projects = useProjectsStore((s) => s.projects);
  const initialProjectId = projectId ?? activeProjectId ?? "default";

  const [tabSelection, setTabSelection] = useState<{
    sessionKey: string;
    tab: string;
  } | null>(null);
  const modalSessionKey = `${String(open)}:${defaultTab}`;
  const activeTab =
    tabSelection && tabSelection.sessionKey === modalSessionKey
      ? tabSelection.tab
      : defaultTab;
  const [scopeOverride, setScopeOverride] = useState<string | null>(null);
  const targetProjectId = scopeOverride ?? projectId ?? activeProjectId ?? null;
  const scopeProjectId = scopeOverride ?? initialProjectId;

  // Settings Store bindings
  const vaultKeys = useSettingsStore((s) => s.vaultKeys);
  const catalog = useSettingsStore((s) => s.catalog);
  const privacy = useSettingsStore((s) => s.privacy);
  const budget = useSettingsStore((s) => s.budget);
  const workersProbe = useSettingsStore((s) => s.workersProbe);
  const workersPriority = useSettingsStore((s) => s.workersPriority);
  const hooksStatus = useSettingsStore((s) => s.hooksStatus);
  const doctorResults = useSettingsStore((s) => s.doctorResults);

  const loadVault = useSettingsStore((s) => s.loadVault);
  const putKey = useSettingsStore((s) => s.putKey);
  const deleteKey = useSettingsStore((s) => s.deleteKey);
  const loadCatalog = useSettingsStore((s) => s.loadCatalog);
  const loadRoutes = useSettingsStore((s) => s.loadRoutes);
  const loadPrivacy = useSettingsStore((s) => s.loadPrivacy);
  const savePrivacy = useSettingsStore((s) => s.savePrivacy);
  const loadBudget = useSettingsStore((s) => s.loadBudget);
  const loadUsage = useSettingsStore((s) => s.loadUsage);
  const loadWorkersProbe = useSettingsStore((s) => s.loadWorkersProbe);
  const loadWorkersPriority = useSettingsStore((s) => s.loadWorkersPriority);
  const saveWorkersPriority = useSettingsStore((s) => s.saveWorkersPriority);
  const loadHooksStatus = useSettingsStore((s) => s.loadHooksStatus);
  const installHooks = useSettingsStore((s) => s.installHooks);
  const uninstallHooks = useSettingsStore((s) => s.uninstallHooks);
  const runDoctor = useSettingsStore((s) => s.runDoctor);

  // Providers state
  const [activeInputProvider, setActiveInputProvider] = useState<string | null>(null);
  const [secretInput, setSecretInput] = useState<string>("");
  const [deleteTargetProvider, setDeleteTargetProvider] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<
    Record<string, { ok: boolean; statusText: string }>
  >({});
  const [testingProvider, setTestingProvider] = useState<string | null>(null);

  // Custom Endpoint Form state
  const [customForm, setCustomForm] = useState<CustomEndpointData>({
    name: "",
    baseUrl: "",
    keyName: "",
    keyless: false,
    confirmedRemote: false,
  });
  const [customModelId, setCustomModelId] = useState<string>("");
  const [customFormErrors, setCustomFormErrors] = useState<Record<string, string>>({});
  const [customFormSuccess, setCustomFormSuccess] = useState(false);
  const [customFormSubmitError, setCustomFormSubmitError] = useState<string | null>(null);
  const [isRegisteringCustom, setIsRegisteringCustom] = useState(false);

  // Models & Routing state
  // (ModelsPanel owns catalog browsing, usage, and routing drafts.)

  // Safety Modes state
  const [safetyModes, setSafetyModes] = useState<SafetyModesConfig>({
    mutation_mode: "warn",
    red_team: "advisory",
    visual_gate: "auto",
    strict_mode: true,
  });
  const [isSavingSafety, setIsSavingSafety] = useState(false);
  const [safetyStatus, setSafetyStatus] = useState<"idle" | "saved" | "error">("idle");
  const [safetyError, setSafetyError] = useState<string | null>(null);

  // Budget state
  const [editBudgetValue, setEditBudgetValue] = useState<string>("");
  const [isSavingBudget, setIsSavingBudget] = useState(false);
  const [budgetStatus, setBudgetStatus] = useState<"idle" | "saved" | "error">("idle");
  const [budgetError, setBudgetError] = useState<string | null>(null);

  // Doctor state
  const [copiedFixIndex, setCopiedFixIndex] = useState<number | null>(null);
  const [isDiagnosing, setIsDiagnosing] = useState(false);

  const customNameId = useId();
  const customUrlId = useId();
  const customModelInputId = useId();
  const customKeyNameId = useId();
  const customKeylessId = useId();
  const customRemoteId = useId();
  const budgetInputId = useId();
  const mutationModeId = useId();
  const redTeamId = useId();
  const visualGateId = useId();

  // Load store data on modal open
  useEffect(() => {
    if (!open) return;
    let cancelled = false;

    void loadVault().catch(() => undefined);
    if (activeTab === "providers" || activeTab === "models") {
      void loadCatalog().catch(() => undefined);
    }
    if (activeTab === "models") {
      void loadRoutes(scopeProjectId).catch(() => undefined);
      void loadPrivacy(scopeProjectId).catch(() => undefined);
      void loadUsage(scopeProjectId).catch(() => undefined);
    }
    if (activeTab === "budget") {
      void loadBudget(scopeProjectId).catch(() => undefined);
    }
    if (activeTab === "workers") {
      void loadWorkersProbe().catch(() => undefined);
      void loadWorkersPriority().catch(() => undefined);
      void loadHooksStatus(scopeProjectId).catch(() => undefined);
    }
    if (activeTab === "safety" && hasSafetyModesApi && targetProjectId) {
      void projectsApi
        .getSafety(targetProjectId)
        .then((cfg) => {
          if (!cancelled) {
            setSafetyModes(cfg);
          }
        })
        .catch(() => undefined);
    }

    return () => {
      cancelled = true;
    };
  }, [
    open,
    activeTab,
    scopeProjectId,
    targetProjectId,
    hasSafetyModesApi,
    loadVault,
    loadCatalog,
    loadRoutes,
    loadPrivacy,
    loadBudget,
    loadUsage,
    loadWorkersProbe,
    loadWorkersPriority,
    loadHooksStatus,
  ]);

  if (!open) return null;

  // Key check helper
  const isKeyConfigured = (providerName: string): boolean => {
    return vaultKeys.some(
      (k) =>
        k.name === providerName ||
        k.name === `llm.${providerName}` ||
        k.name.endsWith(`.${providerName}`)
    );
  };

  const keyProviders =
    catalog && Array.isArray(catalog.brands) && catalog.brands.length > 0
      ? catalog.brands
      : BUILTIN_PROVIDERS.map((id) => ({
          id,
          label: id,
          keyless: false,
          key_set: false,
        }));

  // 1. Submit password key (clears and unmounts immediately)
  const handleSaveKey = async (providerName: string): Promise<void> => {
    const valueToSubmit = secretInput;
    // Clear and unmount immediately before async network dispatch
    setSecretInput("");
    setActiveInputProvider(null);

    if (valueToSubmit.trim().length > 0) {
      await putKey(providerName, valueToSubmit);
      logUiEvent({
        category: "settings.vault",
        level: "INFO",
        component: "SettingsModal",
        message: `Updated vault key for provider ${providerName}`,
        detail: { provider: providerName },
      });
    }
  };

  // 2. Test Connection
  const handleTestConnection = async (providerName: string): Promise<void> => {
    setTestingProvider(providerName);
    const start = monotonicNow();
    try {
      const res = await llmApi.test({
        provider: providerName,
        model: defaultModelForProvider(
          providerName,
          Array.isArray(catalog?.models) ? catalog.models : [],
        ),
      });
      const latencyMs = Math.round(monotonicNow() - start);
      setTestResults((prev) => ({
        ...prev,
        [providerName]: {
          ok: res.ok,
          statusText: res.ok ? `OK (${latencyMs}ms)` : `FAILED (${latencyMs}ms)`,
        },
      }));
      logUiEvent({
        category: "settings.providers",
        level: res.ok ? "INFO" : "WARN",
        component: "SettingsModal",
        message: `Provider test ${providerName}: ${res.ok ? "ok" : "failed"}`,
        detail: { provider: providerName, ok: res.ok, latency_ms: latencyMs },
      });
    } catch (err: unknown) {
      const latencyMs = Math.round(monotonicNow() - start);
      let errCode = "FAILED";
      if (err && typeof err === "object" && "status" in err) {
        const statusVal = err.status;
        if (typeof statusVal === "number" || typeof statusVal === "string") {
          errCode = `HTTP ${statusVal}`;
        }
      }
      // Never render raw provider error text
      setTestResults((prev) => ({
        ...prev,
        [providerName]: {
          ok: false,
          statusText: `ERROR ${errCode} (${latencyMs}ms)`,
        },
      }));
      logUiEvent({
        category: "settings.providers",
        level: "ERROR",
        component: "SettingsModal",
        message: `Provider test ${providerName} failed (${errCode})`,
        detail: { provider: providerName, error_code: errCode, latency_ms: latencyMs },
      });
    } finally {
      setTestingProvider(null);
    }
  };

  // 3. Delete Key
  const handleConfirmDelete = async (): Promise<void> => {
    if (!deleteTargetProvider) return;
    const target = deleteTargetProvider;
    setDeleteTargetProvider(null);
    await deleteKey(target);
    logUiEvent({
      category: "settings.vault",
      level: "INFO",
      component: "SettingsModal",
      message: `Removed vault key for provider ${target}`,
      detail: { provider: target },
    });
  };

  // 4. Custom Endpoint Form Submit
  const handleCustomFormSubmit = async (e: React.FormEvent): Promise<void> => {
    e.preventDefault();
    const res = validateCustomEndpoint(customForm);
    if (!res.valid) {
      setCustomFormErrors(res.errors);
      setCustomFormSuccess(false);
      setCustomFormSubmitError(null);
      return;
    }
    setCustomFormErrors({});
    setCustomFormSubmitError(null);
    setCustomFormSuccess(false);

    const modelId = customModelId.trim() || customForm.name.trim();
    if (!hasCustomEndpointApi) {
      setCustomFormSuccess(true);
      return;
    }

    setIsRegisteringCustom(true);
    try {
      await llmApi.registerCustomEndpoint({
        provider: "custom",
        base_url: customForm.baseUrl.trim(),
        model_id: modelId,
      });
      void loadCatalog().catch(() => undefined);
      setCustomFormSuccess(true);
      logUiEvent({
        category: "settings.custom",
        level: "INFO",
        component: "SettingsModal",
        message: `Registered custom endpoint model ${modelId}`,
        detail: { provider: "custom", model_id: modelId },
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setCustomFormSubmitError(msg);
      logUiEvent({
        category: "settings.custom",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed registering custom endpoint: ${msg}`,
        detail: { provider: "custom", model_id: modelId, error: msg },
      });
    } finally {
      setIsRegisteringCustom(false);
    }
  };

  // 4b. Save Safety Modes
  const handleSaveSafety = async (): Promise<void> => {
    if (!targetProjectId) {
      setSafetyStatus("error");
      setSafetyError("No active project selected");
      return;
    }
    setIsSavingSafety(true);
    setSafetyStatus("idle");
    setSafetyError(null);
    try {
      const updated = await projectsApi.updateSafety(targetProjectId, safetyModes);
      setSafetyModes(updated);
      setSafetyStatus("saved");
      logUiEvent({
        category: "settings.safety",
        level: "INFO",
        component: "SettingsModal",
        message: "Saved project safety modes",
        detail: {
          project_id: targetProjectId,
          mutation_mode: updated.mutation_mode,
          red_team: updated.red_team,
          visual_gate: updated.visual_gate,
          strict_mode: updated.strict_mode,
        },
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setSafetyStatus("error");
      setSafetyError(msg);
      logUiEvent({
        category: "settings.safety",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed saving project safety modes: ${msg}`,
        detail: { project_id: targetProjectId, error: msg },
      });
    } finally {
      setIsSavingSafety(false);
    }
  };

  // 4c. Save Daily Budget
  const handleSaveBudget = async (): Promise<void> => {
    const parsedBudget = Number.parseFloat(editBudgetValue);
    if (!Number.isFinite(parsedBudget) || parsedBudget < 0) {
      setBudgetStatus("error");
      setBudgetError("Enter a valid non-negative USD amount");
      return;
    }
    if (!targetProjectId) {
      setBudgetStatus("error");
      setBudgetError("No active project selected");
      return;
    }
    setIsSavingBudget(true);
    setBudgetStatus("idle");
    setBudgetError(null);
    try {
      const updated = await llmApi.updateProjectBudget(targetProjectId, parsedBudget);
      useSettingsStore.setState({ budget: updated });
      setBudgetStatus("saved");
      logUiEvent({
        category: "settings.budget",
        level: "INFO",
        component: "SettingsModal",
        message: `Saved project daily budget ($${parsedBudget.toFixed(2)})`,
        detail: { project_id: targetProjectId, budget: parsedBudget },
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setBudgetStatus("error");
      setBudgetError(msg);
      logUiEvent({
        category: "settings.budget",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed saving project daily budget: ${msg}`,
        detail: { project_id: targetProjectId, error: msg },
      });
    } finally {
      setIsSavingBudget(false);
    }
  };

  // 5. Worker Priority Reordering
  const handleMovePriority = async (
    index: number,
    direction: "up" | "down"
  ): Promise<void> => {
    const list = [...workersPriority];
    const targetIndex = direction === "up" ? index - 1 : index + 1;
    if (targetIndex < 0 || targetIndex >= list.length) return;

    const item = list[index];
    const neighbor = list[targetIndex];
    if (item === undefined || neighbor === undefined) return;

    list[index] = neighbor;
    list[targetIndex] = item;
    await saveWorkersPriority(list);
    logUiEvent({
      category: "settings.workers",
      level: "INFO",
      component: "SettingsModal",
      message: `Reordered worker priority (${item} ${direction})`,
      detail: { adapter: item, direction },
    });
  };

  // 6. Copy Fix Command
  const handleCopyFix = async (cmd: string, index: number): Promise<void> => {
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(cmd);
        setCopiedFixIndex(index);
        logUiEvent({
          category: "settings.doctor",
          level: "INFO",
          component: "SettingsModal",
          message: "Copied doctor fix command",
          detail: { index },
        });
        setTimeout(() => setCopiedFixIndex(null), 2000);
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      logUiEvent({
        category: "settings.doctor",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed copying doctor fix command: ${msg}`,
        detail: { index, error: msg },
      });
    }
  };

  // 7. Diagnostics trigger
  const handleRunDoctor = async (): Promise<void> => {
    setIsDiagnosing(true);
    try {
      await runDoctor();
      logUiEvent({
        category: "settings.doctor",
        level: "INFO",
        component: "SettingsModal",
        message: "Executed system diagnostics",
      });
    } finally {
      setIsDiagnosing(false);
    }
  };

  const navItems: { id: string; label: string }[] = [
    { id: "models", label: "Project models" },
    { id: "providers", label: "API keys" },
    { id: "custom", label: "Custom endpoint" },
    { id: "workers", label: "Workers (CLI)" },
    { id: "safety", label: "Safety" },
    { id: "budget", label: "Budget" },
    { id: "doctor", label: "Doctor" },
  ];
  const projectScoped = ["models", "workers", "safety", "budget"].includes(activeTab);

  return (
    <Modal
      open={open}
      title="System Settings"
      size="xl"
      onClose={onClose}
      footer={
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            Close
          </Button>
        </div>
      }
    >
      <div
        className={`flex h-[72vh] min-h-[540px] flex-col ${className ?? ""}`}
        data-testid="settings-modal"
      >
        <div className="flex min-h-0 flex-1">
          <nav
            aria-label="Settings sections"
            className="w-48 shrink-0 space-y-1 border-r border-border pr-2"
          >
            {navItems.map((item) => (
              <button
                key={item.id}
                type="button"
                data-testid={`settings-nav-${item.id}`}
                aria-current={activeTab === item.id ? "page" : undefined}
                onClick={() => {
                  setTabSelection({ sessionKey: modalSessionKey, tab: item.id });
                  setBudgetStatus("idle");
                  setBudgetError(null);
                  setSafetyStatus("idle");
                  setSafetyError(null);
                  logUiEvent({
                    category: "settings.nav",
                    level: "INFO",
                    component: "SettingsModal",
                    message: `Switched settings tab to ${item.id}`,
                    detail: { tab: item.id },
                  });
                }}
                className={`w-full rounded px-2 py-1.5 text-left text-xs transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                  activeTab === item.id
                    ? "bg-muted-bg font-medium text-foreground"
                    : "text-muted hover:bg-muted-bg hover:text-foreground"
                }`}
              >
                {item.label}
              </button>
            ))}
          </nav>

          <div className="min-w-0 flex-1 space-y-3 overflow-y-auto pl-4">
            {projectScoped && (
              <label className="flex items-center gap-2 text-xs text-muted">
                Project scope
                <select
                  aria-label="Project scope"
                  value={scopeProjectId}
                  onChange={(event) => {
                    setScopeOverride(event.target.value);
                    setBudgetStatus("idle");
                    setBudgetError(null);
                    setSafetyStatus("idle");
                    setSafetyError(null);
                  }}
                  className="rounded border border-border bg-background px-2 py-1 text-xs text-foreground"
                >
                  {projects.length === 0 && (
                    <option value={scopeProjectId}>{scopeProjectId}</option>
                  )}
                  {projects.map((project) => (
                    <option key={project.id} value={project.id}>
                      {project.name}
                    </option>
                  ))}
                </select>
              </label>
            )}
          {/* ================================================================
              TAB 1: PROVIDERS
              ================================================================ */}
          {activeTab === "providers" && (
            <div className="space-y-4" data-testid="tab-providers">
              <div className="text-xs text-[var(--color-fg-muted)]">
                Configure LLM provider API credentials. Secrets are masked and stored securely in the system vault.
              </div>

              <div className="space-y-3">
                {keyProviders.map((brand) => {
                  const provider = brand.id;
                  const configured = Boolean(brand.key_set) || isKeyConfigured(provider);
                  const isSettingThis = activeInputProvider === provider;
                  const testRes = testResults[provider];

                  return (
                    <div
                      key={provider}
                      data-testid={`provider-row-${provider}`}
                      className="p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md space-y-2 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-3">
                          <span className="font-medium text-sm text-[var(--color-fg)]">
                            {brand.label}
                          </span>
                          <span
                            data-testid={`key-state-${provider}`}
                            className="font-mono text-xs text-[var(--color-fg-muted)]"
                          >
                            {configured ? "••••••••••••" : "not set"}
                          </span>
                          {testRes && (
                            <span
                              data-testid={`test-result-${provider}`}
                              className={`font-mono text-xs font-semibold ${
                                testRes.ok ? "text-emerald-400" : "text-red-400"
                              }`}
                            >
                              {testRes.statusText}
                            </span>
                          )}
                        </div>

                        <div className="flex items-center gap-2">
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => {
                              setActiveInputProvider(isSettingThis ? null : provider);
                              setSecretInput("");
                            }}
                          >
                            {configured ? "Replace key" : "Set key"}
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            loading={testingProvider === provider}
                            disabled={testingProvider === provider}
                            onClick={() => {
                              void handleTestConnection(provider);
                            }}
                          >
                            Test connection
                          </Button>
                          <Button
                            variant="danger"
                            size="sm"
                            disabled={!configured}
                            onClick={() => setDeleteTargetProvider(provider)}
                          >
                            Delete
                          </Button>
                        </div>
                      </div>

                      {/* Password input shown strictly in local component state */}
                      {isSettingThis && (
                        <div
                          data-testid={`key-input-container-${provider}`}
                          className="pt-2 border-t border-[var(--color-border)] flex gap-2 items-center"
                        >
                          <input
                            type="password"
                            autoComplete="off"
                            spellCheck={false}
                            aria-label={`API key for ${provider}`}
                            value={secretInput}
                            onChange={(e) => setSecretInput(e.target.value)}
                            placeholder={`Enter API key for ${provider}...`}
                            className="flex-1 px-3 py-1.5 text-xs bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                          />
                          <Button
                            variant="primary"
                            size="sm"
                            disabled={secretInput.trim().length === 0}
                            onClick={() => {
                              void handleSaveKey(provider);
                            }}
                          >
                            Save
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => {
                              setSecretInput("");
                              setActiveInputProvider(null);
                            }}
                          >
                            Cancel
                          </Button>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>

              {/* Confirm Delete Key Modal */}
              <Modal
                open={deleteTargetProvider !== null}
                title="Delete Provider API Key?"
                onClose={() => setDeleteTargetProvider(null)}
                footer={
                  <div className="flex justify-end gap-2">
                    <Button variant="secondary" onClick={() => setDeleteTargetProvider(null)}>
                      Cancel
                    </Button>
                    <Button
                      variant="danger"
                      onClick={() => {
                        void handleConfirmDelete();
                      }}
                    >
                      Delete key
                    </Button>
                  </div>
                }
              >
                <p className="text-sm text-[var(--color-fg-muted)]">
                  Are you sure you want to delete the stored API key for{" "}
                  <strong className="text-[var(--color-fg)] capitalize">
                    {deleteTargetProvider}
                  </strong>
                  ? This will revoke access for all modules using this provider.
                </p>
              </Modal>
            </div>
          )}

          {/* ================================================================
              TAB 2: CUSTOM ENDPOINT
              ================================================================ */}
          {activeTab === "custom" && (
            <div className="space-y-4" data-testid="tab-custom">
              {!hasCustomEndpointApi ? (
                <div
                  data-testid="custom-endpoint-note"
                  className="p-4 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md text-xs text-[var(--color-fg-muted)] space-y-2"
                >
                  <div className="font-semibold text-sm text-[var(--color-fg)]">
                    Custom Endpoints Managed Locally
                  </div>
                  <p>
                    Custom endpoint registration is not exposed via OpenAPI. Custom endpoints are configured
                    in <code>policy.toml</code> or registered directly on the server runtime.
                  </p>
                </div>
              ) : (
                <form
                  onSubmit={(e) => {
                    void handleCustomFormSubmit(e);
                  }}
                  className="space-y-4 text-xs"
                  data-testid="custom-endpoint-form"
                >
                  <div className="space-y-1">
                    <label htmlFor={customNameId} className="block font-medium text-[var(--color-fg)]">
                      Endpoint Name (lowercase a-z, 0-9, hyphen, underscore)
                    </label>
                    <input
                      id={customNameId}
                      type="text"
                      aria-label="Endpoint name"
                      value={customForm.name}
                      onChange={(e) =>
                        setCustomForm({ ...customForm, name: e.target.value.toLowerCase() })
                      }
                      placeholder="e.g. my-vllm-server"
                      className="w-full px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                    />
                    {customFormErrors["name"] && (
                      <p className="text-red-400 text-xs" data-testid="error-name">
                        {customFormErrors["name"]}
                      </p>
                    )}
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={customUrlId} className="block font-medium text-[var(--color-fg)]">
                      Base URL (HTTPS required for remote; HTTP allowed for localhost)
                    </label>
                    <input
                      id={customUrlId}
                      type="text"
                      aria-label="Base URL"
                      value={customForm.baseUrl}
                      onChange={(e) =>
                        setCustomForm({ ...customForm, baseUrl: e.target.value })
                      }
                      placeholder="https://api.my-endpoint.com/v1"
                      className="w-full px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                    />
                    {customFormErrors["baseUrl"] && (
                      <p className="text-red-400 text-xs" data-testid="error-baseUrl">
                        {customFormErrors["baseUrl"]}
                      </p>
                    )}
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={customModelInputId} className="block font-medium text-[var(--color-fg)]">
                      Model ID
                    </label>
                    <input
                      id={customModelInputId}
                      type="text"
                      aria-label="Model ID"
                      value={customModelId}
                      onChange={(e) => setCustomModelId(e.target.value)}
                      placeholder="e.g. qwen2.5-coder:32b"
                      className="w-full px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                    />
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={customKeyNameId} className="block font-medium text-[var(--color-fg)]">
                      Vault Key Name (Optional)
                    </label>
                    <input
                      id={customKeyNameId}
                      type="text"
                      aria-label="Vault key name"
                      value={customForm.keyName ?? ""}
                      onChange={(e) =>
                        setCustomForm({ ...customForm, keyName: e.target.value })
                      }
                      placeholder="e.g. custom_token"
                      className="w-full px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                    />
                  </div>

                  <div className="flex items-center gap-2">
                    <input
                      id={customKeylessId}
                      type="checkbox"
                      aria-label="Keyless toggle"
                      checked={Boolean(customForm.keyless)}
                      onChange={(e) =>
                        setCustomForm({ ...customForm, keyless: e.target.checked })
                      }
                    />
                    <label htmlFor={customKeylessId} className="text-[var(--color-fg)]">
                      Keyless endpoint (no Authorization header sent)
                    </label>
                  </div>

                  <div className="p-3 bg-amber-950/30 border border-amber-800/80 rounded space-y-2">
                    <div className="flex items-start gap-2">
                      <input
                        id={customRemoteId}
                        type="checkbox"
                        aria-label="Confirmed remote"
                        checked={Boolean(customForm.confirmedRemote)}
                        onChange={(e) =>
                          setCustomForm({ ...customForm, confirmedRemote: e.target.checked })
                        }
                        className="mt-0.5"
                      />
                      <label htmlFor={customRemoteId} className="text-amber-200 text-xs leading-relaxed">
                        This sends your project data to a remote server that is not this computer
                      </label>
                    </div>
                    {customFormErrors["confirmedRemote"] && (
                      <p className="text-red-400 text-xs" data-testid="error-confirmedRemote">
                        {customFormErrors["confirmedRemote"]}
                      </p>
                    )}
                  </div>

                  <div className="flex justify-end">
                    <Button
                      variant="primary"
                      size="sm"
                      type="submit"
                      loading={isRegisteringCustom}
                      disabled={isRegisteringCustom}
                    >
                      Register Endpoint
                    </Button>
                  </div>

                  {customFormSubmitError && (
                    <div
                      data-testid="custom-endpoint-error"
                      className="p-3 bg-red-950/50 border border-red-800 text-red-300 rounded text-xs"
                    >
                      {customFormSubmitError}
                    </div>
                  )}

                  {customFormSuccess && (
                    <div
                      data-testid="custom-endpoint-success"
                      className="p-3 bg-emerald-950/50 border border-emerald-800 text-emerald-300 rounded text-xs"
                    >
                      Custom endpoint registered successfully.
                    </div>
                  )}
                </form>
              )}
            </div>
          )}

          {/* ================================================================
              TAB 3: MODELS & ROUTING
              ================================================================ */}
          {activeTab === "models" && (
            <div className="space-y-4 text-xs" data-testid="tab-models">
              <ModelsPanel key={scopeProjectId} projectId={scopeProjectId} />

              <Card title="Privacy Settings">
                <div className="space-y-4">
                  <div className="flex items-center justify-between p-2.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                    <div>
                      <div className="font-semibold text-[var(--color-fg)]">Local-only inference</div>
                      <div className="text-[var(--color-fg-muted)]">
                        Restrict model calls strictly to local runners (e.g. Ollama).
                      </div>
                    </div>
                    <input
                      type="checkbox"
                      aria-label="Local-only switch"
                      data-testid="local-only-switch"
                      checked={Boolean(privacy?.local_only)}
                      onChange={(e) => {
                        const updated: PrivacyConfig = {
                          ...privacy,
                          local_only: e.target.checked,
                        };
                        void savePrivacy(scopeProjectId, updated);
                      }}
                      className="w-4 h-4"
                    />
                  </div>

                  <div className="space-y-2">
                    <div className="font-semibold text-[var(--color-fg)]">
                      Acknowledged Free-Tier Providers
                    </div>
                    <div className="flex flex-wrap gap-4">
                      {["gemini", "groq"].map((p) => {
                        const ackList = privacy?.acknowledged_providers ?? [];
                        const isChecked = ackList.includes(p);
                        return (
                          <label
                            key={p}
                            className="flex items-center gap-2 cursor-pointer text-[var(--color-fg)]"
                          >
                            <input
                              type="checkbox"
                              aria-label={`Acknowledge ${p}`}
                              data-testid={`ack-${p}`}
                              checked={isChecked}
                              onChange={(e) => {
                                const nextAck = e.target.checked
                                  ? [...ackList, p]
                                  : ackList.filter((item) => item !== p);
                                void savePrivacy(scopeProjectId, {
                                  ...privacy,
                                  acknowledged_providers: nextAck,
                                });
                              }}
                            />
                            <span className="capitalize">{p}</span>
                          </label>
                        );
                      })}
                    </div>
                  </div>
                </div>
              </Card>
            </div>
          )}

          {/* ================================================================
              TAB 4: WORKERS
              ================================================================ */}
          {activeTab === "workers" && (
            <div className="space-y-4 text-xs" data-testid="tab-workers">
              {/* Coding CLI Tool Integration, Model Sync & 5-Step Setup Wizard */}
              <CliToolWizardSection
                key={targetProjectId ?? "none"}
                projectId={targetProjectId}
              />

              {/* Adapter Priority Reordering */}
              <Card title="Adapter Priority Hierarchy">
                <div className="space-y-2" data-testid="workers-priority-list">
                  {workersPriority.length === 0 ? (
                    <div className="text-[var(--color-fg-muted)]">No adapters configured.</div>
                  ) : (
                    workersPriority.map((adapter, idx) => (
                      <div
                        key={adapter}
                        data-testid={`priority-row-${adapter}`}
                        className="flex items-center justify-between p-2.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md"
                      >
                        <div className="flex items-center gap-3">
                          <span className="font-mono text-xs font-semibold text-[var(--color-accent)]">
                            #{idx + 1}
                          </span>
                          <span className="font-medium text-[var(--color-fg)]">{adapter}</span>
                        </div>
                        <div className="flex items-center gap-1">
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={idx === 0}
                            aria-label={`Move ${adapter} up`}
                            onClick={() => {
                              void handleMovePriority(idx, "up");
                            }}
                          >
                            <ChevronUp size={14} aria-hidden="true" />
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={idx === workersPriority.length - 1}
                            aria-label={`Move ${adapter} down`}
                            onClick={() => {
                              void handleMovePriority(idx, "down");
                            }}
                          >
                            <ChevronDown size={14} aria-hidden="true" />
                          </Button>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </Card>

              {/* Live Probe Status */}
              <Card
                title="Live Adapter Probes"
                actions={
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => {
                      logUiEvent({
                        category: "settings.workers",
                        level: "INFO",
                        component: "SettingsModal",
                        message: "Triggered live worker probes",
                      });
                      void loadWorkersProbe().catch(() => undefined);
                    }}
                  >
                    Probe all
                  </Button>
                }
              >
                {workersProbe === null || Object.keys(workersProbe).length === 0 ? (
                  <div className="text-[var(--color-fg-muted)]">No probe records available.</div>
                ) : (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3" data-testid="probe-grid">
                    {Object.entries(workersProbe).map(([name, res]: [string, ProbeResult]) => (
                      <div
                        key={name}
                        data-testid={`probe-card-${name}`}
                        className="p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md space-y-1.5"
                      >
                        <div className="flex items-center justify-between">
                          <span className="font-medium text-sm text-[var(--color-fg)]">{name}</span>
                          <Badge tone={res.ok ? "success" : "danger"}>
                            {res.ok ? "OK" : "FAIL"}
                          </Badge>
                        </div>
                        <div className="text-[var(--color-fg-muted)] text-xs">{res.detail}</div>
                        {res.version && (
                          <div className="font-mono text-[var(--color-fg)] text-[11px]">
                            v{res.version}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </Card>

              {/* Git Hooks Management */}
              <Card title="Git Verification Hooks">
                <div className="flex flex-wrap items-center justify-between gap-3 p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md">
                  <div>
                    <div className="font-medium text-[var(--color-fg)]">Pre-commit and push gates</div>
                    <div className="text-[var(--color-fg-muted)]">
                      Status:{" "}
                      <span className="font-semibold text-[var(--color-fg)]" data-testid="hooks-status">
                        {hooksStatus && (hooksStatus["installed"] || hooksStatus["ok"])
                          ? "Installed"
                          : "Not installed"}
                      </span>
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <Button
                      variant="primary"
                      size="sm"
                      onClick={() => {
                        logUiEvent({
                          category: "settings.hooks",
                          level: "INFO",
                          component: "SettingsModal",
                          message: "Installing git verification hooks",
                          detail: { project_id: scopeProjectId },
                        });
                        void installHooks(scopeProjectId).catch(() => undefined);
                      }}
                    >
                      Install/Repair hooks
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => {
                        logUiEvent({
                          category: "settings.hooks",
                          level: "INFO",
                          component: "SettingsModal",
                          message: "Removing git verification hooks",
                          detail: { project_id: scopeProjectId },
                        });
                        void uninstallHooks(scopeProjectId).catch(() => undefined);
                      }}
                    >
                      Remove hooks
                    </Button>
                  </div>
                </div>
              </Card>
            </div>
          )}

          {/* ================================================================
              TAB 5: SAFETY MODES
              ================================================================ */}
          {activeTab === "safety" && (
            <div className="space-y-4 text-xs" data-testid="tab-safety">
              {!hasSafetyModesApi ? (
                /* Read-only display with source citation */
                <Card
                  title="Active Safety Configurations"
                  actions={<Badge tone="neutral">set in policy.toml</Badge>}
                >
                  <div className="space-y-3" data-testid="safety-readonly-panel">
                    <div className="flex justify-between p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                      <span>Mutation mode</span>
                      <span className="font-mono font-medium">{safetyModes.mutation_mode}</span>
                    </div>
                    <div className="flex justify-between p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                      <span>Red team evaluation</span>
                      <span className="font-mono font-medium">{safetyModes.red_team}</span>
                    </div>
                    <div className="flex justify-between p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                      <span>Visual inspection gate</span>
                      <span className="font-mono font-medium">{safetyModes.visual_gate}</span>
                    </div>
                    <div className="flex justify-between p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                      <span>Strict architecture mode</span>
                      <span className="font-mono font-medium">
                        {safetyModes.strict_mode ? "ON" : "OFF"}
                      </span>
                    </div>
                  </div>
                </Card>
              ) : (
                /* Editable controls when API exists */
                <Card title="Configure Safety Modes">
                  <div className="space-y-3" data-testid="safety-controls-panel">
                    <div>
                      <label htmlFor={mutationModeId} className="block text-[var(--color-fg-muted)] mb-1">
                        Mutation mode
                      </label>
                      <select
                        id={mutationModeId}
                        aria-label="Mutation mode"
                        value={safetyModes.mutation_mode}
                        onChange={(e) =>
                          setSafetyModes({
                            ...safetyModes,
                            mutation_mode: e.target.value as "off" | "warn" | "block",
                          })
                        }
                        className="w-full px-2 py-1 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                      >
                        <option value="off">off</option>
                        <option value="warn">warn</option>
                        <option value="block">block</option>
                      </select>
                    </div>

                    <div>
                      <label htmlFor={redTeamId} className="block text-[var(--color-fg-muted)] mb-1">
                        Red team
                      </label>
                      <select
                        id={redTeamId}
                        aria-label="Red team"
                        value={safetyModes.red_team}
                        onChange={(e) =>
                          setSafetyModes({
                            ...safetyModes,
                            red_team: e.target.value as "off" | "advisory" | "block_high",
                          })
                        }
                        className="w-full px-2 py-1 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                      >
                        <option value="off">off</option>
                        <option value="advisory">advisory</option>
                        <option value="block_high">block_high</option>
                      </select>
                    </div>

                    <div>
                      <label htmlFor={visualGateId} className="block text-[var(--color-fg-muted)] mb-1">
                        Visual gate
                      </label>
                      <select
                        id={visualGateId}
                        aria-label="Visual gate"
                        value={safetyModes.visual_gate}
                        onChange={(e) =>
                          setSafetyModes({
                            ...safetyModes,
                            visual_gate: e.target.value as "off" | "auto" | "on",
                          })
                        }
                        className="w-full px-2 py-1 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                      >
                        <option value="off">off</option>
                        <option value="auto">auto</option>
                        <option value="on">on</option>
                      </select>
                    </div>

                    <div className="flex items-center justify-between pt-2">
                      <span className="text-[var(--color-fg)]">Strict mode</span>
                      <input
                        type="checkbox"
                        aria-label="Strict mode"
                        checked={safetyModes.strict_mode}
                        onChange={(e) => {
                          setSafetyStatus("idle");
                          setSafetyModes({ ...safetyModes, strict_mode: e.target.checked });
                        }}
                        className="w-4 h-4"
                      />
                    </div>

                    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--color-border)] pt-3">
                      <div className="flex items-center gap-2">
                        {safetyStatus === "saved" && (
                          <span data-testid="safety-save-status">
                            <Badge tone="success">Safety policy saved</Badge>
                          </span>
                        )}
                        {safetyStatus === "error" && (
                          <span data-testid="safety-save-status">
                            <Badge tone="danger">{safetyError ?? "Save failed"}</Badge>
                          </span>
                        )}
                      </div>
                      <Button
                        variant="primary"
                        size="sm"
                        data-testid="safety-save-btn"
                        loading={isSavingSafety}
                        disabled={isSavingSafety}
                        onClick={() => {
                          void handleSaveSafety();
                        }}
                      >
                        Save Safety Modes
                      </Button>
                    </div>
                  </div>
                </Card>
              )}
            </div>
          )}

          {/* ================================================================
              TAB 6: BUDGET
              ================================================================ */}
          {activeTab === "budget" && (
            <div className="space-y-4 text-xs" data-testid="tab-budget">
              <Card
                title="Daily Spending Quota"
                actions={!hasBudgetEditEndpoint ? <Badge tone="neutral">set in policy.toml</Badge> : undefined}
              >
                <div className="space-y-3">
                  <div className="flex justify-between p-2.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                    <span className="text-[var(--color-fg-muted)]">Daily budget:</span>
                    <span className="font-mono font-medium text-[var(--color-fg)]" data-testid="budget-display">
                      {budget?.budget !== null && budget?.budget !== undefined
                        ? `$${budget.budget.toFixed(2)}`
                        : "No budget set"}
                    </span>
                  </div>
                  <div className="flex justify-between p-2.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                    <span className="text-[var(--color-fg-muted)]">Spent today:</span>
                    <span className="font-mono font-medium text-[var(--color-fg)]">
                      ${(budget?.spent_today ?? 0).toFixed(2)}
                    </span>
                  </div>

                  {hasBudgetEditEndpoint && (
                    <div className="space-y-2 pt-2">
                      <div className="flex gap-2 items-center" data-testid="budget-edit-form">
                        <label htmlFor={budgetInputId} className="sr-only">
                          Daily budget amount
                        </label>
                        <input
                          id={budgetInputId}
                          type="number"
                          step="0.50"
                          min="0"
                          aria-label="Daily budget amount"
                          value={editBudgetValue}
                          onChange={(e) => {
                            setBudgetStatus("idle");
                            setBudgetError(null);
                            setEditBudgetValue(e.target.value);
                          }}
                          placeholder="Enter daily USD budget..."
                          className="flex-1 px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                        />
                        <Button
                          variant="primary"
                          size="sm"
                          data-testid="budget-save-btn"
                          loading={isSavingBudget}
                          disabled={isSavingBudget}
                          onClick={() => {
                            void handleSaveBudget();
                          }}
                        >
                          Save budget
                        </Button>
                      </div>
                      {budgetStatus === "saved" && (
                        <div data-testid="budget-save-status">
                          <Badge tone="success">Budget saved</Badge>
                        </div>
                      )}
                      {budgetStatus === "error" && (
                        <div data-testid="budget-save-status">
                          <Badge tone="danger">{budgetError ?? "Save failed"}</Badge>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </Card>
            </div>
          )}

          {/* ================================================================
              TAB 7: DOCTOR
              ================================================================ */}
          {activeTab === "doctor" && (
            <div className="space-y-4 text-xs" data-testid="tab-doctor">
              {!hasDoctorEndpoint ? (
                <div
                  data-testid="doctor-cli-note"
                  className="p-6 text-center bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md space-y-2"
                >
                  <div className="text-sm font-semibold text-[var(--color-fg)]">
                    Doctor CLI Diagnostics
                  </div>
                  <p className="text-[var(--color-fg-muted)]">
                    Run <code className="text-[var(--color-accent)] font-mono">gladron doctor</code> from the command line.
                  </p>
                </div>
              ) : (
                <div className="space-y-4" data-testid="doctor-panel">
                  <div className="flex justify-between items-center">
                    <span className="text-[var(--color-fg-muted)]">
                      Run automated health checks for system runtimes, tools, and vaults.
                    </span>
                    <Button
                      variant="primary"
                      size="sm"
                      loading={isDiagnosing}
                      disabled={isDiagnosing}
                      onClick={() => {
                        void handleRunDoctor();
                      }}
                    >
                      Run diagnostics
                    </Button>
                  </div>

                  {doctorResults?.checks && doctorResults.checks.length > 0 ? (
                    <div className="overflow-x-auto">
                      <table className="w-full text-left text-xs border-collapse">
                        <thead>
                          <tr className="border-b border-[var(--color-border)] text-[var(--color-fg-muted)]">
                            <th className="py-2 px-3 font-semibold">Check</th>
                            <th className="py-2 px-3 font-semibold">Status</th>
                            <th className="py-2 px-3 font-semibold">Cause</th>
                            <th className="py-2 px-3 font-semibold text-right">Fix Command</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-[var(--color-border)] text-[var(--color-fg)]">
                          {(doctorResults.checks as DoctorCheckItem[]).map((chk, idx) => (
                            <tr key={idx} data-testid={`doctor-row-${chk.check}`}>
                              <td className="py-2 px-3 font-medium">{chk.check}</td>
                              <td className="py-2 px-3">
                                <Badge
                                  tone={
                                    chk.status === "OK"
                                      ? "success"
                                      : chk.status === "WARN"
                                      ? "warning"
                                      : "danger"
                                  }
                                >
                                  {chk.status}
                                </Badge>
                              </td>
                              <td className="py-2 px-3 text-[var(--color-fg-muted)]">
                                {chk.cause ?? "-"}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {chk.fix_command ? (
                                  <div className="inline-flex items-center gap-2">
                                    <code className="text-[11px] font-mono bg-zinc-950 px-2 py-0.5 rounded border border-zinc-800">
                                      {chk.fix_command}
                                    </code>
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      onClick={() => {
                                        void handleCopyFix(chk.fix_command ?? "", idx);
                                      }}
                                    >
                                      {copiedFixIndex === idx ? "Copied" : "Copy"}
                                    </Button>
                                  </div>
                                ) : (
                                  <span className="text-[var(--color-fg-muted)]">-</span>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <EmptyState
                      title="No diagnostic checks run yet"
                      description="Click 'Run diagnostics' to evaluate runtime dependencies."
                    />
                  )}
                </div>
              )}
            </div>
          )}
          </div>
        </div>
      </div>
    </Modal>
  );
}

// ============================================================================
// Onboarding Component
// ============================================================================

export function Onboarding({
  projectId = "default",
  onComplete,
  hasDoctorEndpoint = false,
  className,
}: OnboardingProps): ReactElement {
  const [currentStep, setCurrentStep] = useState<number>(1);

  const vaultKeys = useSettingsStore((s) => s.vaultKeys);
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const hooksStatus = useSettingsStore((s) => s.hooksStatus);

  const putKey = useSettingsStore((s) => s.putKey);
  const installHooks = useSettingsStore((s) => s.installHooks);
  const createProject = useProjectsStore((s) => s.create);

  const [providerKeyInput, setProviderKeyInput] = useState("");
  const [repoPathInput, setRepoPathInput] = useState("");
  const [isRunningDiag, setIsRunningDiag] = useState(false);
  const [diagDone, setDiagDone] = useState(false);
  const [isInstallingHooks, setIsInstallingHooks] = useState(false);
  const [isBuildingMap, setIsBuildingMap] = useState(false);
  const [mapDone, setMapDone] = useState(false);

  // Live data derivations
  const hasProviderKey = vaultKeys.length > 0;
  const hasProject = projects.length > 0 || activeProjectId !== null;
  const hasHooks = Boolean(hooksStatus && (hooksStatus["installed"] || hooksStatus["ok"]));

  const handleRunDiagnostics = async (): Promise<void> => {
    setIsRunningDiag(true);
    try {
      if (hasDoctorEndpoint) {
        await doctorApi.diagnose();
      }
      setDiagDone(true);
      setCurrentStep(2);
    } finally {
      setIsRunningDiag(false);
    }
  };

  const handleSaveKey = async (): Promise<void> => {
    if (providerKeyInput.trim().length > 0) {
      await putKey("openai", providerKeyInput.trim());
      setProviderKeyInput("");
      setCurrentStep(3);
    }
  };

  const handleCreateProject = async (): Promise<void> => {
    if (repoPathInput.trim().length > 0) {
      await createProject({
        name: "starter-project",
        repo_path: repoPathInput.trim(),
      });
      setCurrentStep(4);
    }
  };

  const handleInstallHooks = async (): Promise<void> => {
    setIsInstallingHooks(true);
    try {
      await installHooks(projectId);
      setCurrentStep(5);
    } finally {
      setIsInstallingHooks(false);
    }
  };

  const handleBuildCodeMap = async (): Promise<void> => {
    setIsBuildingMap(true);
    try {
      await codemapApi.refresh(projectId);
      setMapDone(true);
      setCurrentStep(6);
    } finally {
      setIsBuildingMap(false);
    }
  };

  const steps = [
    { num: 1, label: "Diagnostics", done: diagDone },
    { num: 2, label: "Add a provider key", done: hasProviderKey },
    { num: 3, label: "Choose the target repository", done: hasProject },
    { num: 4, label: "Install hooks", done: hasHooks },
    { num: 5, label: "Build the first code map", done: mapDone },
  ];

  return (
    <div
      data-testid="onboarding-wizard"
      className={`max-w-xl mx-auto p-6 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-lg space-y-6 text-xs ${
        className ?? ""
      }`}
    >
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-[var(--color-fg)]">
          Welcome to Gladron Core Setup
        </h2>
        <div className="text-[var(--color-fg-muted)]">
          Complete the foundational preflight checklist before orchestrating pipelines.
        </div>
      </div>

      {/* Stepper Header */}
      <div className="flex items-center justify-between border-b border-[var(--color-border)] pb-3">
        {steps.map((st) => (
          <div
            key={st.num}
            data-testid={`step-indicator-${st.num}`}
            className={`flex items-center gap-1.5 ${
              currentStep === st.num
                ? "text-[var(--color-accent)] font-semibold"
                : st.done
                ? "text-emerald-400"
                : "text-[var(--color-fg-muted)]"
            }`}
          >
            <span
              className={`w-5 h-5 rounded-full flex items-center justify-center text-[10px] font-mono border ${
                currentStep === st.num
                  ? "border-[var(--color-accent)] bg-[var(--color-accent)] text-[var(--color-bg)]"
                  : st.done
                  ? "border-emerald-500 bg-emerald-950 text-emerald-300"
                  : "border-[var(--color-border)] bg-[var(--color-surface-hover)]"
              }`}
            >
              {st.done ? "✓" : st.num}
            </span>
            <span className="hidden sm:inline">{st.label}</span>
          </div>
        ))}
      </div>

      {/* Step 1: Diagnostics (NO Skip button) */}
      {currentStep === 1 && (
        <div className="space-y-4" data-testid="onboarding-step-1">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">Step 1: Diagnostics</div>
            <p className="text-[var(--color-fg-muted)]">
              Verify platform environment, python runtime, and security sandboxes.
            </p>
          </div>
          <div className="flex justify-end">
            <Button
              variant="primary"
              loading={isRunningDiag}
              onClick={() => {
                void handleRunDiagnostics();
              }}
            >
              Run diagnostics
            </Button>
          </div>
        </div>
      )}

      {/* Step 2: Add Provider Key */}
      {currentStep === 2 && (
        <div className="space-y-4" data-testid="onboarding-step-2">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">
              Step 2: Add a provider key
            </div>
            <p className="text-[var(--color-fg-muted)]">
              Enter an LLM provider key to empower automated code and review workers.
            </p>
          </div>
          <div className="space-y-2">
            <input
              type="password"
              autoComplete="off"
              spellCheck={false}
              aria-label="Provider key input"
              value={providerKeyInput}
              onChange={(e) => setProviderKeyInput(e.target.value)}
              placeholder="Enter OpenAI or Anthropic API key..."
              className="w-full px-3 py-1.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
            />
          </div>
          <div className="flex justify-between items-center">
            <Button variant="ghost" onClick={() => setCurrentStep(3)}>
              Skip for now
            </Button>
            <Button
              variant="primary"
              disabled={providerKeyInput.trim().length === 0}
              onClick={() => {
                void handleSaveKey();
              }}
            >
              Save key
            </Button>
          </div>
        </div>
      )}

      {/* Step 3: Choose target repository */}
      {currentStep === 3 && (
        <div className="space-y-4" data-testid="onboarding-step-3">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">
              Step 3: Choose the target repository
            </div>
            <p className="text-[var(--color-fg-muted)]">
              Provide the absolute path to your local git repository.
            </p>
          </div>
          <div className="space-y-2">
            <input
              type="text"
              aria-label="Repository path input"
              value={repoPathInput}
              onChange={(e) => setRepoPathInput(e.target.value)}
              placeholder="e.g. C:\Users\repos\my-project"
              className="w-full px-3 py-1.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
            />
          </div>
          <div className="flex justify-between items-center">
            <Button variant="ghost" onClick={() => setCurrentStep(4)}>
              Skip for now
            </Button>
            <Button
              variant="primary"
              disabled={repoPathInput.trim().length === 0}
              onClick={() => {
                void handleCreateProject();
              }}
            >
              Continue
            </Button>
          </div>
        </div>
      )}

      {/* Step 4: Install hooks */}
      {currentStep === 4 && (
        <div className="space-y-4" data-testid="onboarding-step-4">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">Step 4: Install hooks</div>
            <p className="text-[var(--color-fg-muted)]">
              Install pre-commit and pre-push verification gates in your repository.
            </p>
          </div>
          <div className="flex justify-between items-center">
            <Button variant="ghost" onClick={() => setCurrentStep(5)}>
              Skip for now
            </Button>
            <Button
              variant="primary"
              loading={isInstallingHooks}
              onClick={() => {
                void handleInstallHooks();
              }}
            >
              Install hooks
            </Button>
          </div>
        </div>
      )}

      {/* Step 5: Build code map */}
      {currentStep === 5 && (
        <div className="space-y-4" data-testid="onboarding-step-5">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">
              Step 5: Build the first code map
            </div>
            <p className="text-[var(--color-fg-muted)]">
              Index the repository symbols and dependency graph for architectural navigation.
            </p>
          </div>
          <div className="flex justify-between items-center">
            <Button variant="ghost" onClick={() => setCurrentStep(6)}>
              Skip for now
            </Button>
            <Button
              variant="primary"
              loading={isBuildingMap}
              onClick={() => {
                void handleBuildCodeMap();
              }}
            >
              Build code map
            </Button>
          </div>
        </div>
      )}

      {/* Step 6: Done */}
      {currentStep === 6 && (
        <div className="space-y-4 text-center py-4" data-testid="onboarding-done">
          <PartyPopper size={28} aria-hidden="true" className="mx-auto text-primary" />
          <div className="space-y-1">
            <div className="text-sm font-semibold text-[var(--color-fg)]">Setup Completed</div>
            <p className="text-[var(--color-fg-muted)]">
              Your Gladron workspace is configured. You can now start inception and verification runs.
            </p>
          </div>
          <Button
            variant="primary"
            onClick={() => {
              if (onComplete) onComplete();
            }}
          >
            Launch workspace
          </Button>
        </div>
      )}
    </div>
  );
}

// ============================================================================
// MiniWidget Component
// ============================================================================

export function MiniWidget({
  projectId = "default",
  forceRender = false,
  initialRunState,
  initialModuleTitle,
  initialAttempt,
  className,
}: MiniWidgetProps): ReactElement | null {
  // Call hooks unconditionally at the top level
  const snapshot = useRunStore((s) => s.byProject[projectId]);
  const [showStopModal, setShowStopModal] = useState(false);
  const [isStopping, setIsStopping] = useState(false);
  const [isApproving, setIsApproving] = useState(false);

  // Check location.pathname === "/mini"
  const isMiniRoute =
    typeof window !== "undefined" && window.location.pathname === "/mini";

  if (!isMiniRoute && !forceRender) {
    return null;
  }

  const runState = initialRunState ?? snapshot?.runState ?? "IDLE";
  const currentModuleId = snapshot?.currentModuleId;
  const currentModule = snapshot?.modules?.find((m) => m.id === currentModuleId);
  const moduleTitle = initialModuleTitle ?? currentModule?.title ?? "No active module";
  const attempts = initialAttempt ?? currentModule?.code_attempts ?? 0;

  const canApprove =
    runState === "AWAITING_APPROVAL" || runState === "AWAITING_DECISION";

  const handleStop = async (): Promise<void> => {
    setIsStopping(true);
    try {
      await controlApi.send(projectId, "stop");
      setShowStopModal(false);
    } finally {
      setIsStopping(false);
    }
  };

  const handleApprove = async (): Promise<void> => {
    if (!canApprove) return;
    setIsApproving(true);
    try {
      await controlApi.send(projectId, "approve");
    } finally {
      setIsApproving(false);
    }
  };

  const renderBadgeTone = (): "neutral" | "info" | "success" | "warning" | "danger" => {
    if (runState === "RUNNING") return "info";
    if (runState === "AWAITING_APPROVAL" || runState === "AWAITING_DECISION") return "warning";
    if (runState.startsWith("HALTED") || runState === "FAILED") return "danger";
    if (runState === "PASSED" || runState === "COMPLETED") return "success";
    return "neutral";
  };

  return (
    <div
      data-testid="mini-widget"
      className={`w-[320px] h-[140px] max-w-[320px] max-h-[140px] p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md shadow-md flex flex-col justify-between text-xs select-none ${
        className ?? ""
      }`}
    >
      {/* Top Header Row */}
      <div className="flex items-center justify-between">
        <Badge tone={renderBadgeTone()}>{runState}</Badge>
        <span className="font-mono text-[var(--color-fg-muted)]" data-testid="mini-attempts">
          Attempt {attempts}/5
        </span>
      </div>

      {/* Middle Module Title */}
      <div
        className="font-medium text-sm text-[var(--color-fg)] truncate"
        title={moduleTitle}
        data-testid="mini-module-title"
      >
        {moduleTitle}
      </div>

      {/* Action Buttons Row */}
      <div className="flex items-center justify-between gap-2 pt-1 border-t border-[var(--color-border)]">
        <Button
          variant="danger"
          size="sm"
          onClick={() => setShowStopModal(true)}
        >
          Stop
        </Button>
        <Button
          variant="primary"
          size="sm"
          loading={isApproving}
          disabled={!canApprove || isApproving}
          onClick={() => {
            void handleApprove();
          }}
        >
          Approve
        </Button>
      </div>

      {/* Stop Confirmation Dialog */}
      <Modal
        open={showStopModal}
        title="Stop Run?"
        size="sm"
        onClose={() => setShowStopModal(false)}
        footer={
          <div className="flex justify-end gap-2">
            <Button
              variant="secondary"
              disabled={isStopping}
              onClick={() => setShowStopModal(false)}
            >
              Cancel
            </Button>
            <Button
              variant="danger"
              loading={isStopping}
              disabled={isStopping}
              onClick={() => {
                void handleStop();
              }}
            >
              Confirm Stop
            </Button>
          </div>
        }
      >
        <p className="text-xs text-[var(--color-fg-muted)]">
          Are you sure you want to stop the active pipeline execution?
        </p>
      </Modal>
    </div>
  );
}

