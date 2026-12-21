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
  doctor as doctorApi,
  llm as llmApi,
} from "../../api/endpoints";
import { logUiEvent } from "../../api/uiLogger";
import type {
  CatalogModel,
  ModelTiersProfile,
  PartialModelTiers,
  TierModelSlot,
  PatchProjectRequest,
  PrivacyConfig,
  ProbeResult,
  ProjectPermissionsConfig,
} from "../../api/types";
import {
  ChevronDown,
  ChevronUp,
  FolderGit2,
  KeyRound,
  Layers,
  PartyPopper,
  ShieldCheck,
  Sliders,
  Stethoscope,
  Terminal,
} from "lucide-react";

import { useAuditStore } from "../../store/useAuditStore";
import { useProjectsStore } from "../../store/projects";
import {
  normalizeWorkerPriority,
  type DefaultExecutionPolicy,
  useSettingsStore,
} from "../../store/settings";
import {
  filterVisibleBrands,
  filterVisibleModels,
} from "../../utils/providerVisibility";
import {
  Badge,
  Button,
  Card,
  EmptyState,
} from "../ui/primitives";
import { Modal } from "../ui/primitives2";
import { DeepScanPanel } from "../doctor/DeepScanPanel";
import { ModelPicker } from "./ModelPicker";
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
  "gemini",
  "codex_cli",
  "claude_cli",
  "anthropic",
  "openai",
  "deepseek",
  "zhipu",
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
  | "safety"
  | "doctor";

export interface SettingsModalProps {
  open: boolean;
  onClose: () => void;
  projectId?: string | undefined;
  defaultTab?: SettingsTabId | undefined;
  studioMode?: "v2" | "legacy" | undefined;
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

// ============================================================================
// SettingsModal Component
// ============================================================================

export function SettingsModal({
  open,
  onClose,
  projectId,
  defaultTab,
  studioMode = "legacy",
  hasCustomEndpointApi = true,
  hasSafetyModesApi = true,
  hasDoctorEndpoint = true,
  className,
}: SettingsModalProps): ReactElement | null {
  const isV2Studio = studioMode === "v2";
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const projects = useProjectsStore((s) => s.projects);
  const updateProject = useProjectsStore((s) => s.updateProject);
  const initialProjectId = projectId ?? activeProjectId ?? "default";

  const resolvedDefaultTab: SettingsTabId = defaultTab ?? (isV2Studio ? "providers" : "general");
  const normalizedDefaultTab = resolvedDefaultTab === "safety" ? "project" : resolvedDefaultTab;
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
      if (!isV2Studio) {
        void loadWorkersPriority().catch(() => undefined);
        if (targetProjectId) {
          void loadHooksStatus(targetProjectId).catch(() => undefined);
        }
      }
    }
    if (activeTab === "project") {
      if (targetProjectId) {
        void loadProjectModelTiers(targetProjectId).catch(() => undefined);
        void loadHooksStatus(targetProjectId).catch(() => undefined);
      } else {
        void loadGlobalModelTiers().catch(() => undefined);
      }
    }
  }, [
    open,
    activeTab,
    targetProjectId,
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
          { id: "gemini", label: "Google API", keyless: false, key_set: false },
          { id: "codex_cli", label: "ChatGPT Pro · Codex CLI", keyless: true, key_set: false },
          { id: "claude_cli", label: "Claude Code CLI", keyless: true, key_set: false },
          ...BUILTIN_PROVIDERS.filter(
            (id) => id !== "gemini" && id !== "codex_cli" && id !== "claude_cli",
          ).map((id) => ({
            id,
            label: id,
            keyless: id === "ollama",
            key_set: false,
          })),
        ];
  const providerPriorityOrder = ["gemini", "codex_cli", "claude_cli"];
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
      void useAuditStore.getState().loadModels().catch(() => undefined);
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
      if (providerName === "codex_cli" || isV2Studio) {
        void loadCatalog().catch(() => undefined);
        void useAuditStore.getState().loadModels().catch(() => undefined);
      }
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
    void useAuditStore.getState().loadModels().catch(() => undefined);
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
      void useAuditStore.getState().loadModels().catch(() => undefined);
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
    projectSafetyDrafts[scopeProjectId] ?? {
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
      tier1_architect: { provider: "codex_cli", model: "gpt-6.3-astra" },
      tier2_coder: { provider: "claude_cli", model: "claude-sonnet-5-5" },
      tier3_reviewer: { provider: "gemini", model: "gemini-4-neon" },
      tier4_fast: { provider: "gemini", model: "gemini-3.5-flash-lite" },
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

  const navItems: {
    id: string;
    label: string;
    icon: ComponentType<{ size?: number; className?: string }>;
  }[] = isV2Studio
    ? [
        { id: "providers", label: "Providers & API Keys", icon: KeyRound },
        { id: "workers", label: "CLI & IDE Tools", icon: Terminal },
        { id: "doctor", label: "System Doctor", icon: Stethoscope },
      ]
    : [
        { id: "general", label: "General & Appearance", icon: Sliders },
        { id: "providers", label: "Providers & Keys", icon: KeyRound },
        { id: "models", label: "Models", icon: Layers },
        { id: "workers", label: "Workers (CLI)", icon: Terminal },
        { id: "project", label: "Project Settings & Permissions", icon: FolderGit2 },
        ...(advancedWorkspaceEnabled ? [{ id: "doctor", label: "Doctor", icon: Stethoscope }] : []),
      ];
  const projectScoped = !isV2Studio && ["models", "workers", "project"].includes(activeTab);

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
        className={`flex h-full min-h-0 flex-col rounded-lg bg-[var(--color-surface)]/80 backdrop-blur-md ${className ?? ""}`}
        data-testid="settings-modal"
      >
        <div className="flex min-h-0 flex-1">
          <nav
            aria-label="Settings sections"
            className="flex w-60 shrink-0 flex-col justify-between gap-4 overflow-y-auto border-r border-border p-3"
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
                    className={`flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs motion-safe:transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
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

              {!isV2Studio && projects.length > 0 && (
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
                          className={`flex w-full cursor-pointer items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-xs motion-safe:transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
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
                        className={`flex flex-col gap-1 rounded-lg border p-3 text-left motion-safe:transition-colors cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                          selected
                            ? "border-primary bg-primary/10"
                            : "border-border bg-[var(--color-surface)] hover:border-primary/50 hover:bg-raised"
                        }`}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-semibold text-foreground">{opt.title}</span>
                          {selected && <Badge tone="info">Selected</Badge>}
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
                    className="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-primary/50 bg-primary/12 px-3 py-2 text-xs font-medium text-foreground motion-safe:transition-colors duration-150 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  >
                    <span
                      aria-hidden="true"
                      className="h-3.5 w-3.5 rounded-full border border-primary/60"
                      style={{
                        background: "linear-gradient(135deg, var(--bg-canvas) 50%, var(--crimson-core) 50%)",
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
                  {isV2Studio
                    ? "Connect API keys (encrypted in Windows Credential Manager) or CLI subscriptions (Codex CLI, Claude Code CLI, Ollama). Configure two distinct model families to automatically enable Cross-Model Skeptic verification."
                    : showExtraProviders
                      ? "Configure LLM provider API credentials. Secrets are masked and stored securely in the system vault."
                      : "Configure Google API, Antigravity and Codex CLI. Secrets are stored securely in the system vault."}
                </div>
                {(isV2Studio || showExtraProviders) && (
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
                    provider === "codex_cli" || provider === "claude_cli";
                  const isProviderActive =
                    isV2Studio || showExtraProviders || enabledProviders.includes(provider);
                  const configured = Boolean(brand.key_set) || isKeyConfigured(provider);
                  const isSettingThis = activeInputProvider === provider;
                  const testRes = testResults[provider];
                  const providerLabel = provider === "gemini" ? "Google API" : brand.label;

                  const keyStateLabel = isKeyless
                    ? isSessionQuotaCli
                      ? brand.key_set
                        ? "Session Quota · Ready"
                        : provider === "codex_cli" || provider === "claude_cli"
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
                          {!isV2Studio && (
                          <button
                            type="button"
                            role="switch"
                            aria-checked={isProviderActive}
                            aria-label={`Toggle ${providerLabel} active`}
                            data-testid={`provider-switch-${provider}`}
                            onClick={() => {
                              if (showExtraProviders) {
                                setShowExtraProviders(false);
                              }
                              setProviderEnabled(provider, !isProviderActive);
                            }}
                            className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full border motion-safe:transition-colors ${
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
                          )}
                          <span className="font-medium text-sm text-[var(--color-fg)]">
                            {providerLabel}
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

              {!isV2Studio && (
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
              )}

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
              {/* Adapter Priority Reordering (Legacy view only) */}
              {!isV2Studio && advancedWorkspaceEnabled && (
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
              )}

              {/* Live Probe Status */}
              {(isV2Studio || advancedWorkspaceEnabled) && (
              <Card
                title={isV2Studio ? "Detected CLI & IDE Tools" : "Live Adapter Probes"}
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
              )}

              {isV2Studio && (
                <Card title="CLI Subscription & Local Setup">
                  <div className="space-y-2 text-[11px] text-[var(--color-fg-muted)]">
                    <div className="rounded border border-border bg-background/50 p-2.5">
                      <strong className="text-foreground">Codex CLI:</strong> Install <code className="font-mono">@openai/codex</code>, run <code className="font-mono">codex login</code> once, then verify via <strong>Test connection</strong> in Providers &amp; API Keys.
                    </div>
                    <div className="rounded border border-border bg-background/50 p-2.5">
                      <strong className="text-foreground">Claude Code CLI:</strong> Install <code className="font-mono">@anthropic-ai/claude-code</code> and sign in once with <code className="font-mono">claude</code>.
                    </div>
                    <div className="rounded border border-border bg-background/50 p-2.5">
                      <strong className="text-foreground">Local Ollama:</strong> Start <code className="font-mono">ollama serve</code> — installed local models appear automatically in Brain Studio.
                    </div>
                  </div>
                </Card>
              )}

              {/* Git Hooks Management (Legacy view only; Brain Studio manages 6-IDE gladron-edge hooks) */}
              {!isV2Studio && advancedWorkspaceEnabled && (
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
                      className={`rounded-lg border p-3 text-left motion-safe:transition-colors cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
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
                      className={`rounded-lg border p-3 text-left motion-safe:transition-colors cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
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
                    {(advancedWorkspaceEnabled
                      ? TIER_METADATA.map((tier) => ({
                          ...tier,
                          testId: "project-tier",
                          id: tier.key,
                          keys: [tier.key],
                          cliOnly: tier.key === "tier2_coder" || tier.key === "tier4_fast",
                        }))
                      : SIMPLE_MODEL_SLOTS.map((slot) => ({
                          ...slot,
                          testId: "project-simple",
                          key: slot.primaryKey,
                          keys: slot.linkedKeys,
                          cliOnly: slot.id === "coder",
                        }))
                    ).map((item) => {
                      const globalSlot = effectiveGlobalTiers[item.key];
                      const override = effectiveUseGlobalModels ? undefined : effectiveProjectTierOverrides[item.key] ?? undefined;
                      const setOverride = (value: TierModelSlot | null): void => {
                        setProjectSettingsStatus("idle");
                        setProjectTierOverrideDrafts((prev) => {
                          const next = { ...(prev[scopeProjectId] ?? effectiveProjectTierOverrides) };
                          for (const key of item.keys) next[key] = value;
                          return { ...prev, [scopeProjectId]: next };
                        });
                      };
                      return (
                        <div
                          key={item.id}
                          data-testid={item.testId + (advancedWorkspaceEnabled ? "-row-" : "-slot-") + item.id}
                          className="space-y-1.5 rounded border border-border bg-[var(--color-surface-hover)] p-2.5"
                        >
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-semibold text-foreground">{item.title}</span>
                            <Badge tone={item.badgeTone}>{item.badgeText}</Badge>
                            {!override && <Badge tone="neutral">Inherited from Global</Badge>}
                          </div>
                          <p className="text-[11px] text-[var(--color-fg-muted)]">{item.description}</p>
                          <div className="flex flex-wrap items-center gap-2">
                            <ModelPicker
                              label={"Project " + (advancedWorkspaceEnabled ? item.shortLabel : item.title)}
                              value={override}
                              inheritedFrom={globalSlot}
                              onInherit={() => setOverride(null)}
                              brands={filterVisibleBrands(catalog?.brands ?? [], showExtraProviders, enabledProviders)}
                              models={filterVisibleModels(catalog?.models ?? [], showExtraProviders, geminiQuotaOnlyModels, enabledProviders)}
                              onChange={setOverride}
                              ids={{
                                provider: item.testId + "-provider-" + item.id,
                                model: item.testId + "-model-" + item.id,
                                effort: item.testId + "-effort-" + item.id,
                              }}
                              cliOnly={item.cliOnly}
                              disabled={effectiveUseGlobalModels}
                              className="rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 text-xs text-foreground disabled:opacity-60"
                            />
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
                  {!isV2Studio && <DeepScanPanel projectId={projectId ?? null} compact />}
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
              placeholder="Absolute repository path"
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
  forceRender = false,
  initialRunState,
  initialModuleTitle,
  initialAttempt,
  className,
}: MiniWidgetProps): ReactElement | null {
  // Check location.pathname === "/mini"
  const isMiniRoute =
    typeof window !== "undefined" && window.location.pathname === "/mini";

  if (!isMiniRoute && !forceRender) {
    return null;
  }

  const runState = initialRunState ?? "IDLE";
  const moduleTitle = initialModuleTitle ?? "No active module";
  const attempts = initialAttempt ?? 0;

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

      {/* Footer Info Row */}
      <div className="flex items-center justify-between gap-2 pt-1 border-t border-[var(--color-border)] text-[var(--color-fg-muted)]">
        <span>Gladron v2</span>
        <span className="font-mono">MCP + Audit</span>
      </div>
    </div>
  );
}

