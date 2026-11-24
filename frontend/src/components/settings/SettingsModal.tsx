/**
 * SettingsModal, Onboarding, and MiniWidget components.
 *
 * Provides application configuration modal (Providers with secret masking,
 * Custom endpoint validation, Models & routing, Worker probes & priority,
 * Execution policy, and Doctor diagnostics), multi-step live Onboarding wizard,
 * and a compact 320x140 MiniWidget without navigation chrome.
 */

import {
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import type { ComponentType, ReactElement } from "react";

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
  ModelTiersProfile,
  PartialModelTiers,
  PatchProjectRequest,
  PrivacyConfig,
  ProbeResult,
  ProjectCliWorkerConfig,
  ProjectPermissionsConfig,
} from "../../api/types";
import {
  Bot,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  FolderGit2,
  KeyRound,
  Layers,
  PartyPopper,
  ShieldCheck,
  Sliders,
  Sparkles,
  Stethoscope,
  Terminal,
} from "lucide-react";

import { useChatsStore } from "../../store/chats";
import { isSelfUpdateProject, useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import {
  normalizeWorkerPriority,
  type DefaultExecutionPolicy,
  useSettingsStore,
} from "../../store/settings";
import {
  filterVisibleBrands,
  filterVisibleCliTools,
  filterVisibleModels,
} from "../../utils/providerVisibility";
import { BrandIcon } from "../ui/BrandIcon";
import {
  Badge,
  Button,
  Card,
  EmptyState,
} from "../ui/primitives";
import { Modal } from "../ui/primitives2";
import { DeepScanPanel } from "../doctor/DeepScanPanel";
import { ExecutionModeSection } from "./ExecutionModeSection";
import { GoogleProPanel } from "./GoogleProPanel";
import { ModelsPanel, SIMPLE_MODEL_SLOTS, TIER_METADATA } from "./ModelsPanel";

// ============================================================================
// Types & Interfaces
// ============================================================================

export function isHooksInstalled(status: Record<string, unknown> | null): boolean {
  if (!status) return false;
  const rawHooks = status["hooks"];
  if (Array.isArray(rawHooks)) {
    if (rawHooks.length === 0) return false;
    return rawHooks.every(
      (entry) =>
        entry !== null &&
        typeof entry === "object" &&
        Boolean((entry as Record<string, unknown>)["installed"]) &&
        Boolean((entry as Record<string, unknown>)["managed"]),
    );
  }
  return Boolean(status["installed"] || status["ok"]);
}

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
  id?: string | undefined;
  group?: string | undefined;
}

export interface SafetyModesConfig {
  mutation_mode: "off" | "warn" | "block";
  red_team: "off" | "advisory" | "block_high";
  visual_gate: "off" | "auto" | "on";
  strict_mode: boolean;
}

export type SettingsTabId =
  | "general"
  | "providers"
  | "custom"
  | "models"
  | "workers"
  | "project"
  | "google_pro"
  | "safety"
  | "doctor";

export interface SettingsModalProps {
  open: boolean;
  onClose: () => void;
  projectId?: string | undefined;
  defaultTab?: SettingsTabId | undefined;
  hasCustomEndpointApi?: boolean | undefined;
  hasSafetyModesApi?: boolean | undefined;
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
  if (provider === "gemini") {
    const quotaBacked = filterVisibleModels(models, true, true).filter(
      (model) => model.provider === "gemini",
    );
    const preferred = [
      "gemini-3.5-flash-lite",
      "gemini-3.1-flash-lite",
      "gemini-3.8-flash",
      "gemini-3.6-flash",
    ];
    for (const pref of preferred) {
      const hit = quotaBacked.find((m) => m.id === pref);
      if (hit) return hit.id;
    }
    return quotaBacked[0]?.id ?? "gemini-3.5-flash-lite";
  }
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
  catalogRefreshKey?: number;
}

function CliToolWizardSection({
  projectId,
  catalogRefreshKey = 0,
}: CliToolWizardSectionProps): ReactElement {
  const modelSelectId = useId();
  const reviewerToolSelectId = useId();
  const reviewerModelSelectId = useId();
  const manualSelectRef = useRef<boolean>(false);
  const showExtraProviders = useSettingsStore((s) => s.showExtraProviders);
  const enabledProviders = useSettingsStore((s) => s.enabledProviders);
  const setShowExtraProviders = useSettingsStore((s) => s.setShowExtraProviders);

  const [tools, setTools] = useState<CliToolEntry[]>([]);
  const [syncedAt, setSyncedAt] = useState<string | null>(null);
  const [loadingCatalog, setLoadingCatalog] = useState<boolean>(true);
  const [selectedToolId, setSelectedToolId] = useState<string>("");
  const [selectedModelId, setSelectedModelId] = useState<string>("");
  const [reviewerToolId, setReviewerToolId] = useState<string>("");
  const [reviewerModelId, setReviewerModelId] = useState<string>("");
  const [projectConfig, setProjectConfig] = useState<ProjectCliWorkerConfig | null>(null);
  const [verifyResults, setVerifyResults] = useState<Record<string, CliToolVerifyResponse>>({});
  const [verifyingToolId, setVerifyingToolId] = useState<string | null>(null);
  const [connectingToolId, setConnectingToolId] = useState<string | null>(null);
  const [agentAssistStatus, setAgentAssistStatus] = useState<
    Record<string, { ok: boolean; text: string }>
  >({});
  const [setupGuideOpen, setSetupGuideOpen] = useState<boolean>(true);
  const [syncingModels, setSyncingModels] = useState<boolean>(false);
  const [syncStatusMessage, setSyncStatusMessage] = useState<string | null>(null);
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
        const visible = filterVisibleCliTools(res.tools, showExtraProviders, enabledProviders);
        loadedToolsCache = visible;
        setTools(visible);
        setSyncedAt(res.synced_at);
        applyPreferredSelection(visible, loadedConfigCache);
      })
      .catch(() => undefined);

    const configPromise = projectId
      ? workersApi
          .getProjectConfig(projectId)
          .then((cfg) => {
            if (cancelled) return;
            loadedConfigCache = cfg;
            setProjectConfig(cfg);
            setReviewerToolId(cfg.reviewer_tool_id ?? "");
            setReviewerModelId(cfg.reviewer_model_id ?? "");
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
  }, [projectId, catalogRefreshKey, showExtraProviders, enabledProviders]);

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
    setSyncStatusMessage(null);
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
    const hadReviewer = Boolean(
      projectConfig?.reviewer_tool_id || projectConfig?.reviewer_model_id,
    );
    const payload: {
      active_tool_id: string;
      active_model_id: string;
      auto_sync_models: boolean;
      reviewer_tool_id?: string | null;
      reviewer_model_id?: string | null;
    } = {
      active_tool_id: selectedTool.tool_id,
      active_model_id: modelToSave,
      auto_sync_models: true,
    };
    if (
      reviewerToolId.trim().length > 0 ||
      reviewerModelId.trim().length > 0 ||
      hadReviewer
    ) {
      payload.reviewer_tool_id = reviewerToolId.trim() || null;
      payload.reviewer_model_id = reviewerModelId.trim() || null;
    }
    setSavingConfig(true);
    setSaveStatus("idle");
    setSaveError(null);
    try {
      const updated = await workersApi.updateProjectConfig(projectId, payload);
      setProjectConfig(updated);
      setReviewerToolId(updated.reviewer_tool_id ?? "");
      setReviewerModelId(updated.reviewer_model_id ?? "");
      void useSettingsStore
        .getState()
        .saveUnifiedProfile(projectId, {
          tool_id: updated.active_tool_id,
          model: updated.active_model_id,
        })
        .catch(() => undefined);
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

  const handleSyncToolModels = async (): Promise<void> => {
    if (!selectedTool) return;
    const toolId = selectedTool.tool_id;
    setSyncingModels(true);
    setSyncStatusMessage(null);
    try {
      const res = await workersApi.syncModels(toolId);
      setTools((prev) =>
        prev.map((item) =>
          item.tool_id === res.tool_id
            ? { ...item, available_models: res.models }
            : item,
        ),
      );
      setSyncedAt(res.synced_at);
      if (
        res.models.length > 0 &&
        !res.models.some((m) => m.id === selectedModelId)
      ) {
        const recModel =
          res.models.find((m) => m.recommended)?.id ?? res.models[0]?.id ?? "";
        setSelectedModelId(recModel);
      }
      const sourceLabel = res.sync_source === "live_cli" ? "live CLI" : "catalog cache";
      setSyncStatusMessage(`Synced ${res.models.length} models (${sourceLabel})`);
      logUiEvent({
        category: "settings.workers",
        level: res.sync_source === "live_cli" ? "INFO" : "WARN",
        component: "SettingsModal",
        message: `Synced ${res.models.length} models for ${toolId} from ${sourceLabel}`,
        detail: {
          tool_id: toolId,
          synced_count: res.models.length,
          source: res.sync_source,
        },
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setSyncStatusMessage(`Sync failed: ${msg}`);
      logUiEvent({
        category: "settings.workers",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed syncing models for ${toolId}: ${msg}`,
        detail: { tool_id: toolId, error: msg },
      });
    } finally {
      setSyncingModels(false);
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

  const handleConnectWithAgent = async (tool: CliToolEntry): Promise<void> => {
    handleSelectTool(tool);
    const toolId = tool.tool_id;
    setConnectingToolId(toolId);

    const activeChatId = projectId
      ? useChatsStore.getState().byProject[projectId]?.activeId ?? null
      : null;
    let agentDispatched = false;
    if (projectId && activeChatId) {
      agentDispatched = true;
      const setupPrompt =
        `[CLI Setup & Verification] Inspect '${tool.display_name}' (${toolId}). ` +
        `Locate its executable binary (${tool.binary_names.join(", ")}), verify active ` +
        `${tool.auth_mode === "session_quota" ? "session-quota authentication" : `environment credentials (${tool.env_var_name ?? "config"})`}, ` +
        `run a non-interactive headless smoke check, and report readiness.`;
      void useChatsStore
        .getState()
        .send(projectId, activeChatId, setupPrompt, "agent")
        .catch(() => undefined);
    }

    try {
      const [verifyRes] = await Promise.all([
        workersApi.verifyTool(toolId),
        useSettingsStore.getState().loadWorkersProbe().catch(() => undefined),
      ]);
      setVerifyResults((prev) => ({ ...prev, [toolId]: verifyRes }));
      setTools((prev) =>
        prev.map((item) => (item.tool_id === verifyRes.tool.tool_id ? verifyRes.tool : item)),
      );
      setAgentAssistStatus((prev) => ({
        ...prev,
        [toolId]: {
          ok: verifyRes.ready,
          text: verifyRes.ready
            ? `${tool.display_name} Ready — ${verifyRes.diagnostic}${agentDispatched ? " (Agent setup dispatched)" : ""}`
            : `Setup Required — ${verifyRes.diagnostic}${agentDispatched ? " (Agent assist dispatched)" : ""}`,
        },
      }));
      logUiEvent({
        category: "settings.workers",
        level: verifyRes.ready ? "INFO" : "WARN",
        component: "SettingsModal",
        message: `Connect & Verify with Agent completed for ${toolId}`,
        detail: {
          tool_id: toolId,
          ready: verifyRes.ready,
          agent_dispatched: agentDispatched,
        },
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setVerifyResults((prev) => ({
        ...prev,
        [toolId]: {
          tool,
          ready: false,
          diagnostic: msg,
        },
      }));
      setAgentAssistStatus((prev) => ({
        ...prev,
        [toolId]: {
          ok: false,
          text: `${agentDispatched ? "Agent assist dispatched; probe failed: " : "Probe failed: "}${msg}`,
        },
      }));
    } finally {
      setConnectingToolId(null);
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
        <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-border/70 bg-background/50 px-2.5 py-1.5 text-[11px] text-muted">
          <span>
            {showExtraProviders
              ? "All CLI tools visible (Antigravity, Gemini CLI, Claude Code, Codex, OpenCode, Aider)."
              : "Focused on Antigravity CLI & Gemini CLI. Other CLI tools are hidden."}
          </span>
          <button
            type="button"
            data-testid="cli-show-extra-toggle"
            onClick={() => setShowExtraProviders(!showExtraProviders)}
            className="cursor-pointer font-medium text-primary hover:underline"
          >
            {showExtraProviders ? "Hide other CLI tools" : "Show other CLI tools"}
          </button>
        </div>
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
                const assistStatus = agentAssistStatus[tool.tool_id];
                return (
                  <div
                    key={tool.tool_id}
                    className={`flex flex-col justify-between rounded-lg border transition-colors ${
                      isSelected
                        ? "border-primary bg-primary/10"
                        : "border-border bg-[var(--color-surface)] hover:border-primary/60 hover:bg-raised"
                    }`}
                  >
                    <button
                      type="button"
                      data-testid={`cli-tool-card-${tool.tool_id}`}
                      aria-pressed={isSelected}
                      onClick={() => handleSelectTool(tool)}
                      className="w-full cursor-pointer p-3 text-left focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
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
                    <div className="flex flex-col gap-1.5 border-t border-border/50 px-3 py-2">
                      <Button
                        variant={tool.installed ? "secondary" : "primary"}
                        size="sm"
                        data-testid={`cli-connect-agent-${tool.tool_id}`}
                        loading={connectingToolId === tool.tool_id}
                        disabled={connectingToolId === tool.tool_id}
                        onClick={() => {
                          void handleConnectWithAgent(tool);
                        }}
                      >
                        <Bot size={12} aria-hidden="true" className="mr-1" />
                        Connect &amp; Verify with Agent
                      </Button>
                      {assistStatus && (
                        <div
                          data-testid={`cli-agent-status-${tool.tool_id}`}
                          className={`rounded border px-2 py-1 text-[11px] leading-snug ${
                            assistStatus.ok
                              ? "border-emerald-700/60 bg-emerald-950/30 text-emerald-200"
                              : "border-amber-700/60 bg-amber-950/30 text-amber-200"
                          }`}
                        >
                          {assistStatus.text}
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>

            {selectedTool && (
              <div className="space-y-4 rounded-md border border-border bg-[var(--color-surface-hover)] p-3.5">
                {selectedTool.requires_api_key === false && (
                  <div className="flex flex-wrap items-center gap-2" data-testid="cli-tool-auth-badge">
                    <Badge tone="success">
                      {selectedTool.auth_mode === "session_quota"
                        ? "No API Key Required · Session Quota"
                        : "No API Key Required"}
                    </Badge>
                    <span className="text-[11px] text-muted">
                      Uses your signed-in local CLI session quota directly.
                    </span>
                  </div>
                )}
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
                      Save CLI Tool &amp; Model
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      data-testid="cli-connect-agent-btn"
                      loading={connectingToolId === selectedTool.tool_id}
                      disabled={connectingToolId === selectedTool.tool_id}
                      onClick={() => {
                        void handleConnectWithAgent(selectedTool);
                      }}
                    >
                      <Bot size={12} aria-hidden="true" className="mr-1" />
                      Connect &amp; Verify with Agent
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
                      Verify &amp; Probe CLI Now
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      data-testid="cli-tool-sync-models-btn"
                      loading={syncingModels}
                      disabled={syncingModels}
                      onClick={() => {
                        void handleSyncToolModels();
                      }}
                    >
                      Sync Models from CLI
                    </Button>
                  </div>
                </div>

                {syncStatusMessage && (
                  <div data-testid="cli-tool-sync-status" className="flex items-center gap-2">
                    <Badge tone={syncStatusMessage.startsWith("Sync failed") ? "danger" : "info"}>
                      {syncStatusMessage}
                    </Badge>
                  </div>
                )}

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

                <div className="rounded border border-border bg-[var(--color-surface)] p-2.5">
                  <button
                    type="button"
                    data-testid="cli-setup-guide-toggle"
                    aria-expanded={setupGuideOpen}
                    onClick={() => setSetupGuideOpen((prev) => !prev)}
                    className="flex w-full cursor-pointer items-center justify-between gap-2 text-left focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  >
                    <span className="flex items-center gap-1.5 font-semibold text-foreground">
                      {setupGuideOpen ? (
                        <ChevronDown size={14} aria-hidden="true" />
                      ) : (
                        <ChevronRight size={14} aria-hidden="true" />
                      )}
                      {`Step-by-step Setup Guide (${selectedTool.display_name})`}
                    </span>
                    <span className="font-mono text-[11px] text-muted">
                      {selectedTool.env_var_name
                        ? `Env: ${selectedTool.env_var_name}`
                        : "Auth: Local Session Quota"}
                    </span>
                  </button>
                  {setupGuideOpen && (
                    <div className="mt-2.5 space-y-2" data-testid="cli-setup-steps">
                      <ol className="space-y-2">
                        {selectedTool.setup_steps.map((step) => (
                          <li
                            key={step.step_number}
                            data-testid={`cli-setup-step-${step.step_number}`}
                            className="space-y-1.5 rounded border border-border bg-raised/50 p-2.5"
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
                  )}
                </div>
              </div>
            )}

            <div
              data-testid="cli-verifier-reviewer-panel"
              className="space-y-3 rounded-md border border-border bg-[var(--color-surface)] p-3.5"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="font-semibold text-foreground">
                    Verifier &amp; Independent Reviewer (G6 / G6R)
                  </div>
                  <p className="text-[11px] text-muted">
                    Keep G6 Audit &amp; G6R RedTeam on a different model family from your Coder CLI.
                  </p>
                </div>
                <span data-testid="local-gates-free-badge">
                  <Badge tone="success">
                    Local G0–G5 Build &amp; Tests: Always Free ($0)
                  </Badge>
                </span>
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="space-y-1">
                  <label htmlFor={reviewerToolSelectId} className="block font-medium text-foreground">
                    Reviewer CLI Tool
                  </label>
                  <select
                    id={reviewerToolSelectId}
                    data-testid="cli-reviewer-tool-select"
                    aria-label="Reviewer CLI tool"
                    value={reviewerToolId}
                    onChange={(e) => {
                      const nextToolId = e.target.value;
                      setReviewerToolId(nextToolId);
                      const nextTool = tools.find((t) => t.tool_id === nextToolId);
                      setReviewerModelId(nextTool?.default_model ?? "");
                      setSaveStatus("idle");
                      setSaveError(null);
                    }}
                    className="w-full rounded border border-border bg-[var(--color-surface-hover)] px-2.5 py-1.5 text-xs text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  >
                    <option value="">Auto cross-family router (default)</option>
                    {tools.map((t) => (
                      <option key={t.tool_id} value={t.tool_id}>
                        {t.display_name}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="space-y-1">
                  <label htmlFor={reviewerModelSelectId} className="block font-medium text-foreground">
                    Reviewer Model
                  </label>
                  <select
                    id={reviewerModelSelectId}
                    data-testid="cli-reviewer-model-select"
                    aria-label="Reviewer CLI model"
                    disabled={!reviewerToolId}
                    value={reviewerModelId}
                    onChange={(e) => {
                      setReviewerModelId(e.target.value);
                      setSaveStatus("idle");
                      setSaveError(null);
                    }}
                    className="w-full rounded border border-border bg-[var(--color-surface-hover)] px-2.5 py-1.5 text-xs text-foreground disabled:opacity-60 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  >
                    <option value="">
                      {reviewerToolId ? "Select reviewer model" : "Auto cross-family model"}
                    </option>
                    {(tools.find((t) => t.tool_id === reviewerToolId)?.available_models ?? []).map((m) => (
                      <option key={m.id} value={m.id}>
                        {`${m.display_name} (${m.provider})`}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            </div>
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
  defaultTab = "general",
  hasCustomEndpointApi = true,
  hasSafetyModesApi = true,
  hasDoctorEndpoint = true,
  className,
}: SettingsModalProps): ReactElement | null {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const projects = useProjectsStore((s) => s.projects);
  const updateProject = useProjectsStore((s) => s.updateProject);
  const initialProjectId = projectId ?? activeProjectId ?? "default";

  const normalizedDefaultTab = defaultTab === "safety" ? "project" : defaultTab;
  const [tabSelection, setTabSelection] = useState<{
    sessionKey: string;
    tab: string;
  } | null>(null);
  const modalSessionKey = `${String(open)}:${normalizedDefaultTab}`;
  const activeTab =
    tabSelection && tabSelection.sessionKey === modalSessionKey
      ? tabSelection.tab
      : normalizedDefaultTab;
  const [scopeOverride, setScopeOverride] = useState<string | null>(null);
  const targetProjectId = scopeOverride ?? projectId ?? activeProjectId ?? null;
  const scopeProjectId = scopeOverride ?? initialProjectId;
  const [catalogRefreshKey, setCatalogRefreshKey] = useState<number>(0);

  // Settings Store bindings
  const theme = useSettingsStore((s) => s.theme);
  const setTheme = useSettingsStore((s) => s.setTheme);
  const defaultExecutionPolicy = useSettingsStore((s) => s.defaultExecutionPolicy);
  const setDefaultExecutionPolicy = useSettingsStore((s) => s.setDefaultExecutionPolicy);
  const vaultKeys = useSettingsStore((s) => s.vaultKeys);
  const catalog = useSettingsStore((s) => s.catalog);
  const showExtraProviders = useSettingsStore((s) => s.showExtraProviders);
  const enabledProviders = useSettingsStore((s) => s.enabledProviders);
  const geminiQuotaOnlyModels = useSettingsStore((s) => s.geminiQuotaOnlyModels);
  const securityGatesEnabled = useSettingsStore((s) => s.securityGatesEnabled);
  const advancedWorkspaceEnabled = useSettingsStore((s) => s.advancedWorkspaceEnabled);
  const setShowExtraProviders = useSettingsStore((s) => s.setShowExtraProviders);
  const setProviderEnabled = useSettingsStore((s) => s.setProviderEnabled);
  const setSecurityGatesEnabled = useSettingsStore((s) => s.setSecurityGatesEnabled);
  const setAdvancedWorkspaceEnabled = useSettingsStore((s) => s.setAdvancedWorkspaceEnabled);
  const privacy = useSettingsStore((s) => s.privacy);
  const workersProbe = useSettingsStore((s) => s.workersProbe);
  const rawWorkersPriority = useSettingsStore((s) => s.workersPriority);
  const workersPriority = normalizeWorkerPriority(rawWorkersPriority);
  const hooksStatus = useSettingsStore((s) => s.hooksStatus);
  const doctorResults = useSettingsStore((s) => s.doctorResults);
  const doctorLoading = useSettingsStore((s) => s.loading.doctor);
  const doctorFixing = useSettingsStore((s) => s.doctorFixing);
  const doctorFixOutcomes = useSettingsStore((s) => s.doctorFixOutcomes);

  const loadVault = useSettingsStore((s) => s.loadVault);
  const putKey = useSettingsStore((s) => s.putKey);
  const deleteKey = useSettingsStore((s) => s.deleteKey);
  const loadCatalog = useSettingsStore((s) => s.loadCatalog);
  const loadRoutes = useSettingsStore((s) => s.loadRoutes);
  const loadPrivacy = useSettingsStore((s) => s.loadPrivacy);
  const savePrivacy = useSettingsStore((s) => s.savePrivacy);
  const loadWorkersProbe = useSettingsStore((s) => s.loadWorkersProbe);
  const loadWorkersPriority = useSettingsStore((s) => s.loadWorkersPriority);
  const saveWorkersPriority = useSettingsStore((s) => s.saveWorkersPriority);
  const loadHooksStatus = useSettingsStore((s) => s.loadHooksStatus);
  const installHooks = useSettingsStore((s) => s.installHooks);
  const uninstallHooks = useSettingsStore((s) => s.uninstallHooks);
  const runDoctor = useSettingsStore((s) => s.runDoctor);
  const fixDoctor = useSettingsStore((s) => s.fixDoctor);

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

  const globalModelTiers = useSettingsStore((s) => s.globalModelTiers);
  const projectModelTiers = useSettingsStore((s) => s.projectModelTiers);
  const loadGlobalModelTiers = useSettingsStore((s) => s.loadGlobalModelTiers);
  const loadProjectModelTiers = useSettingsStore((s) => s.loadProjectModelTiers);
  const saveProjectModelTiers = useSettingsStore((s) => s.saveProjectModelTiers);

  const [projectUseGlobalDrafts, setProjectUseGlobalDrafts] = useState<
    Record<string, boolean>
  >({});
  const [projectTierOverrideDrafts, setProjectTierOverrideDrafts] = useState<
    Record<string, PartialModelTiers>
  >({});

  // Project Settings & Permissions state (per-project overlays)
  const [projectPolicyDrafts, setProjectPolicyDrafts] = useState<
    Record<string, "turbo" | "manual">
  >({});
  const [projectPermDrafts, setProjectPermDrafts] = useState<
    Record<string, ProjectPermissionsConfig>
  >({});
  const [projectSafetyDrafts, setProjectSafetyDrafts] = useState<
    Record<string, SafetyModesConfig>
  >({});
  const [loadedSafetyByProject, setLoadedSafetyByProject] = useState<
    Record<string, SafetyModesConfig>
  >({});
  const [isSavingProjectSettings, setIsSavingProjectSettings] = useState(false);
  const [projectSettingsStatus, setProjectSettingsStatus] = useState<"idle" | "saved" | "error">(
    "idle",
  );
  const [projectSettingsError, setProjectSettingsError] = useState<string | null>(null);

  // Doctor state
  const [copiedFixIndex, setCopiedFixIndex] = useState<number | null>(null);
  const [isDiagnosing, setIsDiagnosing] = useState(false);
  const doctorAutoAttemptedRef = useRef<boolean>(false);

  const customNameId = useId();
  const customUrlId = useId();
  const customModelInputId = useId();
  const customKeyNameId = useId();
  const customKeylessId = useId();
  const customRemoteId = useId();
  const workspaceScopeId = useId();
  const terminalSandboxId = useId();
  const mutationModeId = useId();
  const redTeamId = useId();
  const visualGateId = useId();

  // Load store data on modal open
  useEffect(() => {
    if (!open) return;
    let cancelled = false;

    void loadVault().catch(() => undefined);
    if (
      activeTab === "providers" ||
      activeTab === "models" ||
      activeTab === "project"
    ) {
      void loadCatalog().catch(() => undefined);
    }
    if (activeTab === "models" && targetProjectId) {
      void loadRoutes(targetProjectId).catch(() => undefined);
      void loadPrivacy(targetProjectId).catch(() => undefined);
    }
    if (activeTab === "workers") {
      void loadWorkersProbe().catch(() => undefined);
      void loadWorkersPriority().catch(() => undefined);
      if (targetProjectId) {
        void loadHooksStatus(targetProjectId).catch(() => undefined);
      }
    }
    if (activeTab === "project") {
      if (targetProjectId) {
        void loadProjectModelTiers(targetProjectId).catch(() => undefined);
        void loadHooksStatus(targetProjectId).catch(() => undefined);
      } else {
        void loadGlobalModelTiers().catch(() => undefined);
      }
      if (hasSafetyModesApi && targetProjectId) {
        void projectsApi
          .getSafety(targetProjectId)
          .then((cfg) => {
            if (!cancelled) {
              setLoadedSafetyByProject((prev) => ({
                ...prev,
                [targetProjectId]: cfg,
              }));
            }
          })
          .catch(() => undefined);
      }
    }

    return () => {
      cancelled = true;
    };
  }, [
    open,
    activeTab,
    targetProjectId,
    hasSafetyModesApi,
    loadVault,
    loadCatalog,
    loadRoutes,
    loadPrivacy,
    loadWorkersProbe,
    loadWorkersPriority,
    loadHooksStatus,
    loadGlobalModelTiers,
    loadProjectModelTiers,
  ]);

  // Auto-run diagnostics when Doctor tab opens and no results are cached yet
  useEffect(() => {
    if (!open) {
      doctorAutoAttemptedRef.current = false;
      return;
    }
    if (
      hasDoctorEndpoint &&
      activeTab === "doctor" &&
      doctorResults === null &&
      !doctorLoading &&
      !doctorAutoAttemptedRef.current
    ) {
      doctorAutoAttemptedRef.current = true;
      void runDoctor().catch(() => undefined);
    }
  }, [open, hasDoctorEndpoint, activeTab, doctorResults, doctorLoading, runDoctor]);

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

  const rawKeyProviders =
    catalog && Array.isArray(catalog.brands) && catalog.brands.length > 0
      ? catalog.brands
      : [
          { id: "antigravity_cli", label: "Antigravity · Session Quota", keyless: true, key_set: true },
          { id: "codex_cli", label: "ChatGPT Pro · Codex CLI", keyless: true, key_set: false },
          ...BUILTIN_PROVIDERS.map((id) => ({
            id,
            label: id === "gemini" ? "Google · Gemini" : id,
            keyless: false,
            key_set: false,
          })),
        ];
  const providerPriorityOrder = ["antigravity_cli", "gemini", "codex_cli"];
  const keyProviders = [...rawKeyProviders].sort((a, b) => {
    const ia = providerPriorityOrder.indexOf(a.id);
    const ib = providerPriorityOrder.indexOf(b.id);
    if (ia !== -1 && ib !== -1) return ia - ib;
    if (ia !== -1) return -1;
    if (ib !== -1) return 1;
    return 0;
  });
  const activeProvidersCount = keyProviders.filter((brand) =>
    showExtraProviders || enabledProviders.includes(brand.id),
  ).length;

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
    setTestResults((prev) => {
      if (!(target in prev)) return prev;
      const next = { ...prev };
      delete next[target];
      return next;
    });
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

  // Derived project settings & stage routing defaults
  const activeProject = projects.find((p) => p.id === scopeProjectId) ?? null;
  const effectivePolicy: "turbo" | "manual" =
    projectPolicyDrafts[scopeProjectId] ??
    activeProject?.execution_policy ??
    (activeProject?.auto_pilot ? "turbo" : "manual");
  const effectivePermissions: ProjectPermissionsConfig =
    projectPermDrafts[scopeProjectId] ?? {
      workspace_scope: activeProject?.permissions?.workspace_scope ?? "custom",
      allow_external_dirs: activeProject?.permissions?.allow_external_dirs ?? true,
      terminal_sandbox: activeProject?.permissions?.terminal_sandbox ?? "unrestricted",
      network_access: activeProject?.permissions?.network_access ?? true,
      enforce_git_hooks: activeProject?.permissions?.enforce_git_hooks ?? true,
    };
  const safetyModes: SafetyModesConfig =
    projectSafetyDrafts[scopeProjectId] ??
    loadedSafetyByProject[scopeProjectId] ?? {
      mutation_mode: "off",
      red_team: "advisory",
      visual_gate: "auto",
      strict_mode: true,
    };

  const setProjectSafetyModes = (next: SafetyModesConfig): void => {
    setProjectSettingsStatus("idle");
    setProjectSettingsError(null);
    setProjectSafetyDrafts((prev) => ({ ...prev, [scopeProjectId]: next }));
  };

  const loadedProjectTiers = projectModelTiers[scopeProjectId] ?? null;
  const effectiveGlobalTiers: ModelTiersProfile =
    loadedProjectTiers?.global_profile ??
    globalModelTiers ?? {
      tier1_architect: { provider: "antigravity_cli", model: "gemini-4-neon-high" },
      tier2_coder: { provider: "antigravity_cli", model: "gemini-4-neon-medium" },
      tier3_reviewer: { provider: "antigravity_cli", model: "claude-sonnet-5-5-medium" },
      tier4_fast: { provider: "antigravity_cli", model: "gemini-3.8-flash-medium" },
    };
  const effectiveUseGlobalModels: boolean =
    projectUseGlobalDrafts[scopeProjectId] ??
    loadedProjectTiers?.use_global_models ??
    true;
  const effectiveProjectTierOverrides: PartialModelTiers =
    projectTierOverrideDrafts[scopeProjectId] ??
    loadedProjectTiers?.overrides ??
    {};

  // 4b. Save Project Settings, Permissions & 4-Tier Model Inheritance
  const handleSaveProjectSettings = async (): Promise<void> => {
    if (!targetProjectId) {
      setProjectSettingsStatus("error");
      setProjectSettingsError("No active project selected");
      return;
    }
    setIsSavingProjectSettings(true);
    setProjectSettingsStatus("idle");
    setProjectSettingsError(null);
    try {
      const patchPayload: PatchProjectRequest = {
        execution_policy: effectivePolicy,
        auto_pilot: effectivePolicy === "turbo",
        permissions: effectivePermissions,
        ...(hasSafetyModesApi ? { safety: safetyModes } : {}),
      };
      await updateProject(targetProjectId, patchPayload);
      await saveProjectModelTiers(targetProjectId, {
        use_global_models: effectiveUseGlobalModels,
        tiers: effectiveUseGlobalModels ? {} : effectiveProjectTierOverrides,
      });
      setProjectSettingsStatus("saved");
      logUiEvent({
        category: "settings.project",
        level: "INFO",
        component: "SettingsModal",
        message: "Saved project permissions and 4-tier model preferences",
        detail: {
          project_id: targetProjectId,
          execution_policy: effectivePolicy,
          use_global_models: effectiveUseGlobalModels,
        },
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setProjectSettingsStatus("error");
      setProjectSettingsError(msg);
      logUiEvent({
        category: "settings.project",
        level: "ERROR",
        component: "SettingsModal",
        message: `Failed saving project settings: ${msg}`,
        detail: { project_id: targetProjectId, error: msg },
      });
    } finally {
      setIsSavingProjectSettings(false);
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

  // 7. Diagnostics trigger & safe reversible fix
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

  const handleFixSafeDoctor = async (): Promise<void> => {
    setIsDiagnosing(true);
    try {
      await fixDoctor();
      logUiEvent({
        category: "settings.doctor",
        level: "INFO",
        component: "SettingsModal",
        message: "Executed safe reversible doctor fixes",
      });
    } finally {
      setIsDiagnosing(false);
    }
  };

  const buildDoctorRepairPrompt = (issues: readonly DoctorCheckItem[]): string => {
    const lines = issues.map((chk) => {
      const checkId = chk.id ?? chk.check;
      const cause = chk.cause?.trim() || "unspecified";
      const fixCmd = chk.fix_command?.trim() || "none";
      return `- [${chk.status}] ${checkId} (${chk.check}) — Cause: ${cause} | Suggested fix: ${fixCmd}`;
    });
    return [
      "Doctor Deep Analyze & AI Bug Fix Request",
      "The following diagnostic checks require automated investigation and repair:",
      ...lines,
      "Inspect root causes, apply minimal safe fixes, and verify that all affected checks pass.",
    ].join("\n");
  };

  const dispatchDoctorAiFix = async (
    issues: readonly DoctorCheckItem[],
  ): Promise<void> => {
    if (issues.length === 0) return;
    const allProjects = useProjectsStore.getState().projects;
    const selfProject = allProjects.find((p) => isSelfUpdateProject(p));
    const targetProjectId =
      selfProject?.id ??
      projectId ??
      activeProjectId ??
      allProjects[0]?.id ??
      null;
    if (!targetProjectId) {
      logUiEvent({
        category: "settings.doctor",
        level: "WARN",
        component: "SettingsModal",
        message: "No active or self-update project available for AI doctor fix",
      });
      return;
    }

    const chatsState = useChatsStore.getState();
    const existingBucket = chatsState.byProject[targetProjectId];
    let targetChatId =
      existingBucket?.activeId ?? existingBucket?.sessions[0]?.id ?? null;
    if (!targetChatId) {
      const created = await chatsState.create(targetProjectId, {
        title: "Doctor AI Bug Fix",
      });
      targetChatId = created.id;
    }

    const prompt = buildDoctorRepairPrompt(issues);
    onClose();
    logUiEvent({
      category: "settings.doctor",
      level: "INFO",
      component: "SettingsModal",
      message: "Dispatched doctor AI bug fix prompt to agent chat",
      detail: {
        project_id: targetProjectId,
        chat_id: targetChatId,
        issue_count: issues.length,
      },
    });
    await useChatsStore.getState().send(targetProjectId, targetChatId, prompt, "agent");
  };

  const handleDeepAnalyzeAndFixDoctor = async (): Promise<void> => {
    setIsDiagnosing(true);
    try {
      await fixDoctor();
      const refreshed = useSettingsStore.getState().doctorResults;
      const remaining = Array.isArray(refreshed?.checks)
        ? (refreshed.checks as DoctorCheckItem[]).filter(
            (c) => c.status === "FAIL" || c.status === "WARN",
          )
        : [];
      if (remaining.length > 0) {
        await dispatchDoctorAiFix(remaining);
      } else {
        logUiEvent({
          category: "settings.doctor",
          level: "INFO",
          component: "SettingsModal",
          message: "All doctor issues resolved by 0-token safe repair",
        });
      }
    } finally {
      setIsDiagnosing(false);
    }
  };

  const navItems: {
    id: string;
    label: string;
    icon: ComponentType<{ size?: number; className?: string }>;
  }[] = [
    { id: "general", label: "General & Appearance", icon: Sliders },
    { id: "providers", label: "Providers & Keys", icon: KeyRound },
    { id: "models", label: "Models", icon: Layers },
    { id: "workers", label: "Workers (CLI)", icon: Terminal },
    { id: "project", label: "Project Settings & Permissions", icon: FolderGit2 },
    { id: "google_pro", label: "Google API", icon: Sparkles },
    ...(advancedWorkspaceEnabled ? [{ id: "doctor", label: "Doctor", icon: Stethoscope }] : []),
  ];
  const projectScoped = ["models", "workers", "project"].includes(activeTab);

  const hasFixableDoctorIssues = Array.isArray(doctorResults?.checks)
    ? (doctorResults.checks as DoctorCheckItem[]).some(
        (c) => c.status === "WARN" || c.status === "FAIL",
      )
    : false;

  return (
    <Modal
      open={open}
      title="Settings"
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
        className={`flex h-[68vh] min-h-[480px] flex-col rounded-lg bg-[var(--color-surface)]/80 backdrop-blur-md ${className ?? ""}`}
        data-testid="settings-modal"
      >
        <div className="flex min-h-0 flex-1">
          <nav
            aria-label="Settings sections"
            className="flex w-60 shrink-0 flex-col justify-between gap-4 overflow-y-auto border-r border-border/80 bg-background/40 p-2.5"
          >
            <div className="space-y-1">
              {navItems.map((item) => {
                const NavIcon = item.icon;
                const isSelected =
                  activeTab === item.id ||
                  (item.id === "providers" && activeTab === "custom");
                return (
                  <button
                    key={item.id}
                    type="button"
                    data-testid={`settings-nav-${item.id}`}
                    aria-current={isSelected ? "page" : undefined}
                    onClick={() => {
                      setTabSelection({ sessionKey: modalSessionKey, tab: item.id });
                      setProjectSettingsStatus("idle");
                      setProjectSettingsError(null);
                      logUiEvent({
                        category: "settings.nav",
                        level: "INFO",
                        component: "SettingsModal",
                        message: `Switched settings tab to ${item.id}`,
                        detail: { tab: item.id },
                      });
                    }}
                    className={`flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                      isSelected
                        ? "border-l-2 border-primary bg-primary/12 font-semibold text-foreground"
                        : "text-muted hover:bg-muted-bg hover:text-foreground"
                    }`}
                  >
                    <NavIcon size={14} className="shrink-0 opacity-85" />
                    <span className="truncate">{item.label}</span>
                  </button>
                );
              })}

              {projects.length > 0 && (
                <div
                  data-testid="settings-nav-projects"
                  className="mt-4 border-t border-border/70 pt-3"
                >
                  <div className="px-2.5 pb-1.5 text-[10px] font-semibold uppercase tracking-wider text-muted">
                    Projects
                  </div>
                  <div className="space-y-1">
                    {projects.map((proj) => {
                      const isProjectActive =
                        activeTab === "project" && scopeProjectId === proj.id;
                      return (
                        <button
                          key={proj.id}
                          type="button"
                          data-testid={`settings-project-link-${proj.id}`}
                          onClick={() => {
                            setScopeOverride(proj.id);
                            setTabSelection({ sessionKey: modalSessionKey, tab: "project" });
                            setProjectSettingsStatus("idle");
                            setProjectSettingsError(null);
                          }}
                          className={`flex w-full cursor-pointer items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-xs transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                            isProjectActive
                              ? "bg-muted-bg font-medium text-foreground"
                              : "text-muted hover:bg-muted-bg/60 hover:text-foreground"
                          }`}
                        >
                          <FolderGit2 size={13} className="shrink-0 opacity-75" />
                          <span className="truncate">{proj.name}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          </nav>

          <div className="min-w-0 flex-1 space-y-4 overflow-y-auto p-4">
            {projectScoped && (
              <label className="flex items-center gap-2 text-xs text-muted">
                Project scope
                <select
                  aria-label="Project scope"
                  value={scopeProjectId}
                  onChange={(event) => {
                    setScopeOverride(event.target.value);
                    setProjectSettingsStatus("idle");
                    setProjectSettingsError(null);
                  }}
                  className="rounded border border-border bg-background px-2.5 py-1 text-xs text-foreground"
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
              TAB 0: GENERAL & APPEARANCE
              ================================================================ */}
          {activeTab === "general" && (
            <div className="space-y-4 text-xs" data-testid="tab-general">
              <Card title="Focus, Providers & Optional Security">
                <div className="space-y-2.5">
                  <label className="flex cursor-pointer items-center justify-between gap-3 rounded-lg border border-border bg-background/60 p-3">
                    <div>
                      <div className="font-semibold text-foreground">
                        Optional Security &amp; Verification Gates
                      </div>
                      <div className="text-[11px] text-[var(--color-fg-muted)]">
                        When OFF (default), Chat runs Prompt Model → Coding Model directly with no test or retry loops. Enable to run full Anti-Stub, Secret Scan, Reward-Hacking, and Lint/Type/Test verification gates.
                      </div>
                    </div>
                    <input
                      type="checkbox"
                      aria-label="Enable optional security gates"
                      data-testid="toggle-security-gates"
                      checked={securityGatesEnabled}
                      onChange={(e) => setSecurityGatesEnabled(e.target.checked)}
                      className="h-4 w-4 shrink-0"
                    />
                  </label>

                  <label className="flex cursor-pointer items-center justify-between gap-3 rounded-lg border border-border bg-background/60 p-3">
                    <div>
                      <div className="font-semibold text-foreground">
                        Show Extra Providers &amp; CLI Tools
                      </div>
                      <div className="text-[11px] text-[var(--color-fg-muted)]">
                        By default only Antigravity and Google Gemini API are shown. Activate to reveal OpenAI, Anthropic, DeepSeek, Ollama, and other CLIs.
                      </div>
                    </div>
                    <input
                      type="checkbox"
                      aria-label="Show extra providers and CLI tools"
                      data-testid="toggle-extra-providers"
                      checked={showExtraProviders}
                      onChange={(e) => setShowExtraProviders(e.target.checked)}
                      className="h-4 w-4 shrink-0"
                    />
                  </label>

                  <label className="flex cursor-pointer items-center justify-between gap-3 rounded-lg border border-border bg-background/60 p-3">
                    <div>
                      <div className="font-semibold text-foreground">
                        Show Advanced Engineering Controls (Pro)
                      </div>
                      <div className="text-[11px] text-[var(--color-fg-muted)]">
                        Reveal the 4-Tier (T1–T4) model matrix, Zero-to-Done Automations Builder, Doctor tab, Verified Update (V5), and 5-stage progress bar.
                      </div>
                    </div>
                    <input
                      type="checkbox"
                      aria-label="Show advanced engineering drawers"
                      data-testid="toggle-advanced-workspace"
                      checked={advancedWorkspaceEnabled}
                      onChange={(e) => setAdvancedWorkspaceEnabled(e.target.checked)}
                      className="h-4 w-4 shrink-0"
                    />
                  </label>
                </div>
              </Card>

              <Card title="Default Execution Policy">
                <div
                  className="grid grid-cols-1 gap-3 sm:grid-cols-2"
                  data-testid="default-execution-policy"
                >
                  {(
                    [
                      {
                        id: "turbo" as DefaultExecutionPolicy,
                        title: "Turbo / Auto-pilot",
                        description:
                          "Automatically advance verified build, lint, and test stages without manual prompts.",
                      },
                      {
                        id: "manual" as DefaultExecutionPolicy,
                        title: "Manual Review",
                        description:
                          "Require explicit human confirmation before executing plans, file writes, or gate promotion.",
                      },
                    ] as const
                  ).map((opt) => {
                    const selected = defaultExecutionPolicy === opt.id;
                    return (
                      <button
                        key={opt.id}
                        type="button"
                        data-testid={`policy-card-${opt.id}`}
                        aria-pressed={selected}
                        onClick={() => {
                          setDefaultExecutionPolicy(opt.id);
                        }}
                        className={`flex flex-col gap-1 rounded-lg border p-3 text-left transition-colors cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                          selected
                            ? "border-primary bg-primary/10"
                            : "border-border bg-[var(--color-surface)] hover:border-primary/50 hover:bg-raised"
                        }`}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-semibold text-foreground">{opt.title}</span>
                          {selected && <Badge tone="success">Selected</Badge>}
                        </div>
                        <p className="text-[11px] text-[var(--color-fg-muted)]">
                          {opt.description}
                        </p>
                      </button>
                    );
                  })}
                </div>
              </Card>

              <Card title="Appearance & Theme">
                <div className="flex flex-wrap items-center gap-2.5" data-testid="theme-selector">
                  <button
                    type="button"
                    data-testid="theme-option-dark"
                    aria-pressed={theme === "dark"}
                    onClick={() => setTheme("dark")}
                    className="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-primary/50 bg-primary/12 px-3 py-2 text-xs font-medium text-foreground transition-colors duration-150 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  >
                    <span
                      aria-hidden="true"
                      className="h-3.5 w-3.5 rounded-full border border-primary/60"
                      style={{
                        background: "linear-gradient(135deg, #070709 50%, #e11d48 50%)",
                      }}
                    />
                    <span>Crimson &amp; Obsidian</span>
                  </button>
                  <span className="text-[11px] text-muted">
                    Locked single dark theme
                  </span>
                </div>
              </Card>
            </div>
          )}

          {/* ================================================================
              TAB 1: PROVIDERS
              ================================================================ */}
          {activeTab === "providers" && (
            <div className="space-y-4" data-testid="tab-providers">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="text-xs text-[var(--color-fg-muted)]">
                  {showExtraProviders
                    ? "Configure LLM provider API credentials. Secrets are masked and stored securely in the system vault."
                    : "Focused on Antigravity Session Quota and Google Gemini API. Secrets are stored securely in the system vault."}
                </div>
                {showExtraProviders && (
                  <Button
                    variant="secondary"
                    size="sm"
                    data-testid="open-custom-endpoint-btn"
                    onClick={() =>
                      setTabSelection({ sessionKey: modalSessionKey, tab: "custom" })
                    }
                  >
                    Custom OpenAI-Compatible Endpoint
                  </Button>
                )}
              </div>

              <div className="space-y-3">
                {keyProviders.map((brand) => {
                  const provider = brand.id;
                  const isKeyless = Boolean(brand.keyless);
                  const isSessionQuotaCli =
                    provider === "antigravity_cli" || provider === "codex_cli";
                  const isProviderActive =
                    showExtraProviders || enabledProviders.includes(provider);
                  const configured = Boolean(brand.key_set) || isKeyConfigured(provider);
                  const isSettingThis = activeInputProvider === provider;
                  const testRes = testResults[provider];

                  const keyStateLabel = isKeyless
                    ? isSessionQuotaCli
                      ? brand.key_set
                        ? "Session Quota · Ready"
                        : provider === "codex_cli"
                          ? "CLI Not Logged In"
                          : "CLI Not Detected"
                      : "Local · No API Key"
                    : configured
                    ? "••••••••••••"
                    : "not set";

                  return (
                    <div
                      key={provider}
                      data-testid={`provider-row-${provider}`}
                      className={`p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md space-y-2 text-xs transition-opacity ${
                        isProviderActive ? "" : "opacity-65"
                      }`}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-3">
                          <button
                            type="button"
                            role="switch"
                            aria-checked={isProviderActive}
                            aria-label={`Toggle ${brand.label} active`}
                            data-testid={`provider-switch-${provider}`}
                            onClick={() => {
                              if (showExtraProviders) {
                                setShowExtraProviders(false);
                              }
                              setProviderEnabled(provider, !isProviderActive);
                            }}
                            className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full border transition-colors ${
                              isProviderActive
                                ? "border-emerald-500/60 bg-emerald-500/80"
                                : "border-[var(--color-border)] bg-[var(--color-surface-hover)]"
                            }`}
                          >
                            <span
                              className={`inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow transition-transform ${
                                isProviderActive ? "translate-x-4" : "translate-x-0.5"
                              }`}
                            />
                          </button>
                          <span className="font-medium text-sm text-[var(--color-fg)]">
                            {brand.label}
                          </span>
                          {isKeyless && (
                            <span data-testid={`provider-auth-badge-${provider}`}>
                              <Badge
                                tone={
                                  isSessionQuotaCli
                                    ? brand.key_set
                                      ? "success"
                                      : "warning"
                                    : "neutral"
                                }
                              >
                                {isSessionQuotaCli ? "Session Quota" : "Local"}
                              </Badge>
                            </span>
                          )}
                          <span
                            data-testid={`key-state-${provider}`}
                            className="font-mono text-xs text-[var(--color-fg-muted)]"
                          >
                            {keyStateLabel}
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
                          {!isKeyless && (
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
                          )}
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
                          {!isKeyless && (
                            <Button
                              variant="danger"
                              size="sm"
                              disabled={!configured}
                              onClick={() => setDeleteTargetProvider(provider)}
                            >
                              Delete
                            </Button>
                          )}
                        </div>
                      </div>

                      {/* Password input shown strictly in local component state */}
                      {!isKeyless && isSettingThis && (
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

              <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/70 bg-background/50 px-3 py-2 text-[11px] text-muted">
                <span>
                  {`${activeProvidersCount} of ${keyProviders.length} provider(s) active in Models & Coding selectors. Toggle any switch above to show or hide its models.`}
                </span>
                <button
                  type="button"
                  data-testid="providers-show-extra-toggle"
                  onClick={() => setShowExtraProviders(!showExtraProviders)}
                  className="cursor-pointer font-medium text-primary hover:underline"
                >
                  {showExtraProviders ? "Use individual switches" : "Enable all providers"}
                </button>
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
              <ModelsPanel
                key={targetProjectId ?? "none"}
                projectId={targetProjectId ?? ""}
              />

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
              {/* Execution Mode (CLI vs Direct API), Preflight & Custom CLI Manifests */}
              <ExecutionModeSection
                projectId={targetProjectId}
                onCatalogChanged={() => {
                  setCatalogRefreshKey((k) => k + 1);
                }}
              />
              {/* Coding CLI Tool Integration, Model Sync & 5-Step Setup Wizard */}
              <CliToolWizardSection
                key={targetProjectId ?? "none"}
                projectId={targetProjectId}
                catalogRefreshKey={catalogRefreshKey}
              />

              {/* Adapter Priority Reordering & Probes (Advanced Pro view only) */}
              {advancedWorkspaceEnabled && (
                <>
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
                        {!targetProjectId
                          ? "No project selected"
                          : isHooksInstalled(hooksStatus)
                            ? "Installed"
                            : "Not installed"}
                      </span>
                      {targetProjectId && hooksStatus?.["git_initialized"] === false && (
                        <span className="ml-2 text-[11px] text-[var(--color-fg-muted)]">
                          (Git repository not initialized)
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <Button
                      variant="primary"
                      size="sm"
                      disabled={!targetProjectId}
                      onClick={() => {
                        if (!targetProjectId) return;
                        logUiEvent({
                          category: "settings.hooks",
                          level: "INFO",
                          component: "SettingsModal",
                          message: "Installing git verification hooks",
                          detail: { project_id: targetProjectId },
                        });
                        void installHooks(targetProjectId).catch(() => undefined);
                      }}
                    >
                      Install/Repair hooks
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={!targetProjectId}
                      onClick={() => {
                        if (!targetProjectId) return;
                        logUiEvent({
                          category: "settings.hooks",
                          level: "INFO",
                          component: "SettingsModal",
                          message: "Removing git verification hooks",
                          detail: { project_id: targetProjectId },
                        });
                        void uninstallHooks(targetProjectId).catch(() => undefined);
                      }}
                    >
                      Remove hooks
                    </Button>
                  </div>
                </div>
              </Card>
                </>
              )}
            </div>
          )}

          {/* ================================================================
              TAB 5: PROJECT SETTINGS & PERMISSIONS
              ================================================================ */}
          {activeTab === "project" && (
            <div className="space-y-4 text-xs" data-testid="tab-project">
              <Card
                title="Permissions & Execution Policy"
                actions={
                  <span className="inline-flex items-center gap-1 text-[11px] text-muted">
                    <ShieldCheck size={13} aria-hidden="true" />
                    {activeProject ? activeProject.name : scopeProjectId}
                  </span>
                }
              >
                <div className="space-y-4" data-testid="project-permissions-card">
                  <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                    <button
                      type="button"
                      data-testid="project-policy-turbo"
                      aria-pressed={effectivePolicy === "turbo"}
                      onClick={() => {
                        setProjectSettingsStatus("idle");
                        setProjectPolicyDrafts((prev) => ({
                          ...prev,
                          [scopeProjectId]: "turbo",
                        }));
                      }}
                      className={`rounded-lg border p-3 text-left transition-colors cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                        effectivePolicy === "turbo"
                          ? "border-primary bg-primary/12"
                          : "border-border bg-[var(--color-surface)] hover:bg-raised"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-foreground">Turbo (Auto-pilot)</span>
                        {effectivePolicy === "turbo" && <Badge tone="success">Active</Badge>}
                      </div>
                      <p className="mt-1 text-[11px] text-[var(--color-fg-muted)]">
                        Auto-proceed through verified plan &amp; gate stages for this project.
                      </p>
                    </button>

                    <button
                      type="button"
                      data-testid="project-policy-manual"
                      aria-pressed={effectivePolicy === "manual"}
                      onClick={() => {
                        setProjectSettingsStatus("idle");
                        setProjectPolicyDrafts((prev) => ({
                          ...prev,
                          [scopeProjectId]: "manual",
                        }));
                      }}
                      className={`rounded-lg border p-3 text-left transition-colors cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                        effectivePolicy === "manual"
                          ? "border-primary bg-primary/12"
                          : "border-border bg-[var(--color-surface)] hover:bg-raised"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-foreground">Manual Approval</span>
                        {effectivePolicy === "manual" && <Badge tone="info">Active</Badge>}
                      </div>
                      <p className="mt-1 text-[11px] text-[var(--color-fg-muted)]">
                        Require explicit approval before plan execution and mutations.
                      </p>
                    </button>
                  </div>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div>
                      <label
                        htmlFor={workspaceScopeId}
                        className="mb-1 block text-[var(--color-fg-muted)]"
                      >
                        Workspace folder access scope
                      </label>
                      <select
                        id={workspaceScopeId}
                        aria-label="Workspace folder access scope"
                        data-testid="perm-workspace-scope"
                        value={effectivePermissions.workspace_scope}
                        onChange={(e) => {
                          setProjectSettingsStatus("idle");
                          setProjectPermDrafts((prev) => ({
                            ...prev,
                            [scopeProjectId]: {
                              ...effectivePermissions,
                              workspace_scope: e.target.value as ProjectPermissionsConfig["workspace_scope"],
                            },
                          }));
                        }}
                        className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 text-xs text-[var(--color-fg)]"
                      >
                        <option value="repo_only">Repository folder only</option>
                        <option value="repo_and_docs">Repository + project docs</option>
                        <option value="custom">Configured allowed roots</option>
                      </select>
                    </div>

                    <div>
                      <label
                        htmlFor={terminalSandboxId}
                        className="mb-1 block text-[var(--color-fg-muted)]"
                      >
                        Terminal sandbox mode
                      </label>
                      <select
                        id={terminalSandboxId}
                        aria-label="Terminal sandbox mode"
                        data-testid="perm-terminal-sandbox"
                        value={effectivePermissions.terminal_sandbox}
                        onChange={(e) => {
                          setProjectSettingsStatus("idle");
                          setProjectPermDrafts((prev) => ({
                            ...prev,
                            [scopeProjectId]: {
                              ...effectivePermissions,
                              terminal_sandbox: e.target.value as ProjectPermissionsConfig["terminal_sandbox"],
                            },
                          }));
                        }}
                        className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 text-xs text-[var(--color-fg)]"
                      >
                        <option value="workspace_write">Workspace write sandbox</option>
                        <option value="read_only">Read-only workspace</option>
                        <option value="unrestricted">Unrestricted host terminal</option>
                      </select>
                    </div>
                  </div>

                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                    <label className="flex cursor-pointer items-center justify-between gap-2 rounded border border-border bg-[var(--color-surface-hover)] p-2.5">
                      <span className="text-[var(--color-fg)]">External dir read/write</span>
                      <input
                        type="checkbox"
                        aria-label="External directory read/write"
                        data-testid="perm-external-dirs"
                        checked={effectivePermissions.allow_external_dirs}
                        onChange={(e) => {
                          setProjectSettingsStatus("idle");
                          setProjectPermDrafts((prev) => ({
                            ...prev,
                            [scopeProjectId]: {
                              ...effectivePermissions,
                              allow_external_dirs: e.target.checked,
                            },
                          }));
                        }}
                        className="h-4 w-4"
                      />
                    </label>

                    <label className="flex cursor-pointer items-center justify-between gap-2 rounded border border-border bg-[var(--color-surface-hover)] p-2.5">
                      <span className="text-[var(--color-fg)]">Network access in sandbox</span>
                      <input
                        type="checkbox"
                        aria-label="Network access in sandbox"
                        data-testid="perm-network-access"
                        checked={effectivePermissions.network_access}
                        onChange={(e) => {
                          setProjectSettingsStatus("idle");
                          setProjectPermDrafts((prev) => ({
                            ...prev,
                            [scopeProjectId]: {
                              ...effectivePermissions,
                              network_access: e.target.checked,
                            },
                          }));
                        }}
                        className="h-4 w-4"
                      />
                    </label>

                    <label className="flex cursor-pointer items-center justify-between gap-2 rounded border border-border bg-[var(--color-surface-hover)] p-2.5">
                      <span className="text-[var(--color-fg)]">Enforce git hooks</span>
                      <input
                        type="checkbox"
                        aria-label="Enforce git hooks"
                        data-testid="perm-enforce-hooks"
                        checked={effectivePermissions.enforce_git_hooks}
                        onChange={(e) => {
                          setProjectSettingsStatus("idle");
                          setProjectPermDrafts((prev) => ({
                            ...prev,
                            [scopeProjectId]: {
                              ...effectivePermissions,
                              enforce_git_hooks: e.target.checked,
                            },
                          }));
                        }}
                        className="h-4 w-4"
                      />
                    </label>
                  </div>

                  {!hasSafetyModesApi ? (
                    <div
                      className="space-y-2 rounded border border-border bg-[var(--color-surface-hover)] p-3"
                      data-testid="safety-readonly-panel"
                    >
                      <div className="flex items-center justify-between">
                        <span className="font-semibold text-foreground">
                          Verification Safety Policy
                        </span>
                        <Badge tone="neutral">set in policy.toml</Badge>
                      </div>
                      <div className="grid grid-cols-2 gap-2 text-[11px]">
                        <div>Mutation: {safetyModes.mutation_mode}</div>
                        <div>Red team: {safetyModes.red_team}</div>
                        <div>Visual gate: {safetyModes.visual_gate}</div>
                        <div>Strict mode: {safetyModes.strict_mode ? "ON" : "OFF"}</div>
                      </div>
                    </div>
                  ) : (
                    <div className="space-y-3 border-t border-border/70 pt-3" data-testid="safety-controls-panel">
                      <div className="font-semibold text-foreground">Verification Gate Modes</div>
                      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                        <div>
                          <label htmlFor={mutationModeId} className="mb-1 block text-[var(--color-fg-muted)]">
                            Mutation mode
                          </label>
                          <select
                            id={mutationModeId}
                            aria-label="Mutation mode"
                            value={safetyModes.mutation_mode}
                            onChange={(e) =>
                              setProjectSafetyModes({
                                ...safetyModes,
                                mutation_mode: e.target.value as "off" | "warn" | "block",
                              })
                            }
                            className="w-full rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-[var(--color-fg)]"
                          >
                            <option value="off">off</option>
                            <option value="warn">warn</option>
                            <option value="block">block</option>
                          </select>
                        </div>

                        <div>
                          <label htmlFor={redTeamId} className="mb-1 block text-[var(--color-fg-muted)]">
                            Red team
                          </label>
                          <select
                            id={redTeamId}
                            aria-label="Red team"
                            value={safetyModes.red_team}
                            onChange={(e) =>
                              setProjectSafetyModes({
                                ...safetyModes,
                                red_team: e.target.value as "off" | "advisory" | "block_high",
                              })
                            }
                            className="w-full rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-[var(--color-fg)]"
                          >
                            <option value="off">off</option>
                            <option value="advisory">advisory</option>
                            <option value="block_high">block_high</option>
                          </select>
                        </div>

                        <div>
                          <label htmlFor={visualGateId} className="mb-1 block text-[var(--color-fg-muted)]">
                            Visual gate
                          </label>
                          <select
                            id={visualGateId}
                            aria-label="Visual gate"
                            value={safetyModes.visual_gate}
                            onChange={(e) =>
                              setProjectSafetyModes({
                                ...safetyModes,
                                visual_gate: e.target.value as "off" | "auto" | "on",
                              })
                            }
                            className="w-full rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-[var(--color-fg)]"
                          >
                            <option value="off">off</option>
                            <option value="auto">auto</option>
                            <option value="on">on</option>
                          </select>
                        </div>
                      </div>

                      <label className="flex cursor-pointer items-center justify-between pt-1">
                        <span className="text-[var(--color-fg)]">Strict architecture mode</span>
                        <input
                          type="checkbox"
                          aria-label="Strict mode"
                          checked={safetyModes.strict_mode}
                          onChange={(e) =>
                            setProjectSafetyModes({
                              ...safetyModes,
                              strict_mode: e.target.checked,
                            })
                          }
                          className="h-4 w-4"
                        />
                      </label>
                    </div>
                  )}
                </div>
              </Card>

              <Card
                title={
                  advancedWorkspaceEnabled
                    ? "4-Tier Model Profile"
                    : "Project Model Profile (Prompt & Coding)"
                }
              >
                <div className="space-y-3" data-testid="project-4tier-profile-card">
                  <label className="flex cursor-pointer items-center justify-between gap-2 rounded-lg border border-border bg-[var(--color-surface-hover)] p-3">
                    <div>
                      <div className="font-semibold text-foreground">
                        Use Global Model Preferences
                      </div>
                      <div className="text-[11px] text-[var(--color-fg-muted)]">
                        {advancedWorkspaceEnabled
                          ? "Inherit all 4 tiers directly from Settings → Models. Uncheck to customize specific tiers for this project."
                          : "Inherit Prompt & Coding models from Settings → Models. Uncheck to override for this project."}
                      </div>
                    </div>
                    <input
                      type="checkbox"
                      aria-label="Use Global Model Preferences"
                      data-testid="project-use-global-models-checkbox"
                      checked={effectiveUseGlobalModels}
                      onChange={(e) => {
                        setProjectSettingsStatus("idle");
                        setProjectUseGlobalDrafts((prev) => ({
                          ...prev,
                          [scopeProjectId]: e.target.checked,
                        }));
                      }}
                      className="h-4 w-4"
                    />
                  </label>

                  <div className="space-y-2.5">
                    {advancedWorkspaceEnabled
                      ? TIER_METADATA.map((tier) => {
                          const globalSlot = effectiveGlobalTiers[tier.key];
                          const overrideSlot = effectiveProjectTierOverrides[tier.key] ?? null;
                          const isInherited = effectiveUseGlobalModels || overrideSlot === null;
                          const shownSlot = isInherited ? globalSlot : overrideSlot;
                          const provModels = filterVisibleModels(
                            catalog?.models ?? [],
                            showExtraProviders,
                            geminiQuotaOnlyModels,
                            enabledProviders,
                          ).filter(
                            (m) => m.provider === shownSlot.provider,
                          );
                          const hasShownModel = provModels.some((m) => m.id === shownSlot.model);

                          return (
                            <div
                              key={tier.key}
                              data-testid={`project-tier-row-${tier.key}`}
                              className={`space-y-1.5 rounded border border-border bg-[var(--color-surface-hover)] p-2.5 ${
                                effectiveUseGlobalModels ? "opacity-75" : ""
                              }`}
                            >
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex items-center gap-2">
                                  <span className="font-semibold text-foreground">{tier.title}</span>
                                  <Badge tone={tier.badgeTone}>{tier.badgeText}</Badge>
                                  {isInherited && (
                                    <Badge tone="neutral">Inherited from Global</Badge>
                                  )}
                                </div>
                              </div>
                              <p className="text-[11px] text-[var(--color-fg-muted)]">
                                {tier.description}
                              </p>
                              <div className="flex flex-wrap items-center gap-2">
                                <select
                                  aria-label={`Project ${tier.shortLabel} provider`}
                                  data-testid={`project-tier-provider-${tier.key}`}
                                  disabled={effectiveUseGlobalModels}
                                  value={isInherited ? "__inherit__" : shownSlot.provider}
                                  onChange={(e) => {
                                    const val = e.target.value;
                                    setProjectSettingsStatus("idle");
                                    setProjectTierOverrideDrafts((prev) => {
                                      const cur = prev[scopeProjectId] ?? effectiveProjectTierOverrides;
                                      if (val === "__inherit__") {
                                        return {
                                          ...prev,
                                          [scopeProjectId]: {
                                            ...cur,
                                            [tier.key]: null,
                                          },
                                        };
                                      }
                                      const firstModel = (catalog?.models ?? []).find(
                                        (m) => m.provider === val,
                                      );
                                      return {
                                        ...prev,
                                        [scopeProjectId]: {
                                          ...cur,
                                          [tier.key]: {
                                            provider: val,
                                            model: firstModel?.id ?? globalSlot.model,
                                          },
                                        },
                                      };
                                    });
                                  }}
                                  className="rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 text-xs text-foreground disabled:cursor-not-allowed disabled:opacity-60"
                                >
                                  <option value="__inherit__">
                                    {`Inherit Global (${globalSlot.provider})`}
                                  </option>
                                  {filterVisibleBrands(catalog?.brands ?? [], showExtraProviders, enabledProviders).map((brand) => (
                                    <option key={brand.id} value={brand.id}>
                                      {brand.label}
                                    </option>
                                  ))}
                                  {!isInherited &&
                                    !(catalog?.brands ?? []).some((b) => b.id === shownSlot.provider) && (
                                      <option value={shownSlot.provider}>{shownSlot.provider}</option>
                                    )}
                                </select>

                                <select
                                  aria-label={`Project ${tier.shortLabel} model`}
                                  data-testid={`project-tier-model-${tier.key}`}
                                  disabled={effectiveUseGlobalModels || isInherited}
                                  value={shownSlot.model}
                                  onChange={(e) => {
                                    const nextModel = e.target.value;
                                    setProjectSettingsStatus("idle");
                                    setProjectTierOverrideDrafts((prev) => {
                                      const cur = prev[scopeProjectId] ?? effectiveProjectTierOverrides;
                                      return {
                                        ...prev,
                                        [scopeProjectId]: {
                                          ...cur,
                                          [tier.key]: {
                                            provider: shownSlot.provider,
                                            model: nextModel,
                                          },
                                        },
                                      };
                                    });
                                  }}
                                  className="min-w-0 flex-1 rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 font-mono text-xs text-foreground disabled:cursor-not-allowed disabled:opacity-60"
                                >
                                  {provModels.map((m) => (
                                    <option key={m.id} value={m.id}>
                                      {m.id}
                                    </option>
                                  ))}
                                  {shownSlot.model && !hasShownModel && (
                                    <option value={shownSlot.model}>{shownSlot.model}</option>
                                  )}
                                </select>
                              </div>
                            </div>
                          );
                        })
                      : SIMPLE_MODEL_SLOTS.map((simple) => {
                          const globalSlot = effectiveGlobalTiers[simple.primaryKey];
                          const overrideSlot =
                            effectiveProjectTierOverrides[simple.primaryKey] ?? null;
                          const isInherited = effectiveUseGlobalModels || overrideSlot === null;
                          const shownSlot = isInherited ? globalSlot : overrideSlot;
                          const provModels = filterVisibleModels(
                            catalog?.models ?? [],
                            showExtraProviders,
                            geminiQuotaOnlyModels,
                            enabledProviders,
                          ).filter(
                            (m) => m.provider === shownSlot.provider,
                          );
                          const hasShownModel = provModels.some((m) => m.id === shownSlot.model);
                          const [k1, k2] = simple.linkedKeys;

                          return (
                            <div
                              key={simple.id}
                              data-testid={`project-simple-slot-${simple.id}`}
                              className={`space-y-1.5 rounded border border-border bg-[var(--color-surface-hover)] p-2.5 ${
                                effectiveUseGlobalModels ? "opacity-75" : ""
                              }`}
                            >
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex items-center gap-2">
                                  <span className="font-semibold text-foreground">{simple.title}</span>
                                  <Badge tone={simple.badgeTone}>{simple.badgeText}</Badge>
                                  {isInherited && (
                                    <Badge tone="neutral">Inherited from Global</Badge>
                                  )}
                                </div>
                              </div>
                              <p className="text-[11px] text-[var(--color-fg-muted)]">
                                {simple.description}
                              </p>
                              <div className="flex flex-wrap items-center gap-2">
                                <select
                                  aria-label={`Project ${simple.title} provider`}
                                  data-testid={`project-simple-provider-${simple.id}`}
                                  disabled={effectiveUseGlobalModels}
                                  value={isInherited ? "__inherit__" : shownSlot.provider}
                                  onChange={(e) => {
                                    const val = e.target.value;
                                    setProjectSettingsStatus("idle");
                                    setProjectTierOverrideDrafts((prev) => {
                                      const cur = prev[scopeProjectId] ?? effectiveProjectTierOverrides;
                                      if (val === "__inherit__") {
                                        return {
                                          ...prev,
                                          [scopeProjectId]: {
                                            ...cur,
                                            [k1]: null,
                                            [k2]: null,
                                          },
                                        };
                                      }
                                      const firstModel = (catalog?.models ?? []).find(
                                        (m) => m.provider === val,
                                      );
                                      const nextSlot = {
                                        provider: val,
                                        model: firstModel?.id ?? globalSlot.model,
                                      };
                                      return {
                                        ...prev,
                                        [scopeProjectId]: {
                                          ...cur,
                                          [k1]: nextSlot,
                                          [k2]: nextSlot,
                                        },
                                      };
                                    });
                                  }}
                                  className="rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 text-xs text-foreground disabled:cursor-not-allowed disabled:opacity-60"
                                >
                                  <option value="__inherit__">
                                    {`Inherit Global (${globalSlot.provider})`}
                                  </option>
                                  {filterVisibleBrands(catalog?.brands ?? [], showExtraProviders, enabledProviders).map((brand) => (
                                    <option key={brand.id} value={brand.id}>
                                      {brand.label}
                                    </option>
                                  ))}
                                  {!isInherited &&
                                    !(catalog?.brands ?? []).some((b) => b.id === shownSlot.provider) && (
                                      <option value={shownSlot.provider}>{shownSlot.provider}</option>
                                    )}
                                </select>

                                <select
                                  aria-label={`Project ${simple.title} model`}
                                  data-testid={`project-simple-model-${simple.id}`}
                                  disabled={effectiveUseGlobalModels || isInherited}
                                  value={shownSlot.model}
                                  onChange={(e) => {
                                    const nextModel = e.target.value;
                                    setProjectSettingsStatus("idle");
                                    setProjectTierOverrideDrafts((prev) => {
                                      const cur = prev[scopeProjectId] ?? effectiveProjectTierOverrides;
                                      const nextSlot = {
                                        provider: shownSlot.provider,
                                        model: nextModel,
                                      };
                                      return {
                                        ...prev,
                                        [scopeProjectId]: {
                                          ...cur,
                                          [k1]: nextSlot,
                                          [k2]: nextSlot,
                                        },
                                      };
                                    });
                                  }}
                                  className="min-w-0 flex-1 rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 font-mono text-xs text-foreground disabled:cursor-not-allowed disabled:opacity-60"
                                >
                                  {provModels.map((m) => (
                                    <option key={m.id} value={m.id}>
                                      {m.id}
                                    </option>
                                  ))}
                                  {shownSlot.model && !hasShownModel && (
                                    <option value={shownSlot.model}>{shownSlot.model}</option>
                                  )}
                                </select>
                              </div>
                            </div>
                          );
                        })}
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--color-border)] pt-3">
                    <div className="flex items-center gap-2">
                      {projectSettingsStatus === "saved" && (
                        <span data-testid="project-settings-save-status">
                          <Badge tone="success">Project settings saved</Badge>
                        </span>
                      )}
                      {projectSettingsStatus === "error" && (
                        <span data-testid="project-settings-save-status">
                          <Badge tone="danger">{projectSettingsError ?? "Save failed"}</Badge>
                        </span>
                      )}
                    </div>
                    <Button
                      variant="primary"
                      size="sm"
                      data-testid="project-settings-save-btn"
                      loading={isSavingProjectSettings}
                      disabled={isSavingProjectSettings || !targetProjectId}
                      onClick={() => {
                        void handleSaveProjectSettings();
                      }}
                    >
                      Save Project Settings
                    </Button>
                  </div>
                </div>
              </Card>
            </div>
          )}

          {/* ================================================================
              TAB 6: DOCTOR
              ================================================================ */}
          {activeTab === "google_pro" && (
            <GoogleProPanel
              projectId={projectId}
              onOpenApiKeys={() =>
                setTabSelection({ sessionKey: modalSessionKey, tab: "providers" })
              }
            />
          )}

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
                  <DeepScanPanel projectId={projectId ?? null} compact />
                  <div className="flex flex-wrap justify-between items-center gap-2">
                    <span className="text-[var(--color-fg-muted)]">
                      Automated health checks for runtimes, CLIs, workspace paths, and safe self-repair.
                    </span>
                    <div className="flex flex-wrap items-center gap-2">
                      {(isDiagnosing || doctorLoading) && (
                        <Badge tone="info" data-testid="doctor-loading-badge">
                          {doctorFixing ? "Applying safe fixes..." : "Running diagnostics..."}
                        </Badge>
                      )}
                      {hasFixableDoctorIssues && (
                        <Button
                          variant="secondary"
                          size="sm"
                          data-testid="doctor-fix-safe-btn"
                          loading={doctorFixing}
                          disabled={isDiagnosing || doctorLoading || doctorFixing}
                          onClick={() => {
                            void handleFixSafeDoctor();
                          }}
                        >
                          Fix safe issues
                        </Button>
                      )}
                      <Button
                        variant="secondary"
                        size="sm"
                        data-testid="doctor-deep-analyze-fix-btn"
                        loading={isDiagnosing && !doctorFixing}
                        disabled={isDiagnosing || doctorLoading || doctorFixing}
                        onClick={() => {
                          void handleDeepAnalyzeAndFixDoctor();
                        }}
                      >
                        Deep Analyze &amp; AI Bug Fix
                      </Button>
                      <Button
                        variant="primary"
                        size="sm"
                        data-testid="doctor-run-btn"
                        loading={isDiagnosing || doctorLoading}
                        disabled={isDiagnosing || doctorLoading || doctorFixing}
                        onClick={() => {
                          void handleRunDoctor();
                        }}
                      >
                        Run diagnostics
                      </Button>
                    </div>
                  </div>

                  {doctorFixOutcomes.length > 0 && (
                    <div
                      data-testid="doctor-fix-outcomes"
                      className="space-y-1 rounded border border-emerald-700/60 bg-emerald-950/30 p-3 text-[11px] text-emerald-200"
                    >
                      <div className="font-semibold">Safe Auto-Fix Summary</div>
                      {doctorFixOutcomes.map((o, i) => (
                        <div key={`${o.check_id}-${i}`} className="font-mono">
                          {`${o.applied ? "✓" : "•"} ${o.check_id}: ${o.message}`}
                        </div>
                      ))}
                    </div>
                  )}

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
                            <tr key={chk.id ?? `${chk.check}-${idx}`} data-testid={`doctor-row-${chk.id ?? chk.check}`}>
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
                                {chk.cause || "-"}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {chk.fix_command || chk.status === "FAIL" || chk.status === "WARN" ? (
                                  <div className="inline-flex flex-wrap items-center justify-end gap-2">
                                    {chk.fix_command && (
                                      <>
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
                                      </>
                                    )}
                                    {(chk.status === "FAIL" || chk.status === "WARN") && (
                                      <Button
                                        variant="secondary"
                                        size="sm"
                                        data-testid={`doctor-row-ai-fix-${chk.id ?? chk.check}`}
                                        disabled={isDiagnosing || doctorLoading || doctorFixing}
                                        onClick={() => {
                                          void dispatchDoctorAiFix([chk]);
                                        }}
                                      >
                                        AI Fix
                                      </Button>
                                    )}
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
                  ) : isDiagnosing || doctorLoading ? (
                    <EmptyState
                      title="Running diagnostics..."
                      description="Inspecting runtimes, CLIs, and workspace configuration."
                    />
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
  const hasHooks = isHooksInstalled(hooksStatus);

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
              placeholder="Enter Google Gemini API key (or skip to use Antigravity Session Quota)..."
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
              placeholder="e.g. C:\Users\operator\repos\my-project"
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

