/**
 * Zustand store for application settings, vault secrets (names/flags only), LLM routes, and worker probes.
 */

import { create } from "zustand";
import {
  DEFAULT_ENABLED_PROVIDERS,
  normalizeProviderId,
} from "../utils/providerVisibility";

import {
  doctor as doctorApi,
  llm as llmApi,
  system as systemApi,
  vault as vaultApi,
  vaultKeyFor,
  workers as workersApi,
} from "../api/endpoints";
import type {
  BudgetStatus,
  CatalogResponse,
  CreateCustomCliRequest,
  CreateCustomCliResponse,
  CustomCliItem,
  CustomCliTestResult,
  DoctorFixOutcome,
  DoctorReportNormalized,
  ExecutionMode,
  GlobalExecutionModeResponse,
  ModelTiersProfile,
  PrivacyConfig,
  ProbeResult,
  ProjectExecutionModeResponse,
  ProjectModelTiersResponse,
  ProjectUsageResponse,
  PutProjectModelTiersRequest,
  RouteEntry,
  UnifiedModelProfile,
  UpdateProjectExecutionModeRequest,
  UpdateUnifiedProfileRequest,
} from "../api/types";

export type UiMode = "focus" | "pro";
export type ThemePreference = "dark";
export type DefaultExecutionPolicy = "turbo" | "manual";

export function applyDocumentTheme(theme: ThemePreference = "dark"): void {
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.dataset.theme = theme;
  }
}

export function readInitialTheme(): ThemePreference {
  return "dark";
}

export function readInitialExecutionPolicy(): DefaultExecutionPolicy {
  return "turbo";
}

export function readInitialUiMode(): UiMode {
  try {
    if (typeof window === "undefined") {
      return "pro";
    }
    const param = new URLSearchParams(window.location.search).get("ui");
    return param === "focus" ? "focus" : "pro";
  } catch {
    return "pro";
  }
}

export type SettingsSlice =
  | "vault"
  | "models"
  | "routes"
  | "privacy"
  | "budget"
  | "workers"
  | "hooks"
  | "doctor";

export function normalizeWorkerPriority(raw: unknown): string[] {
  if (Array.isArray(raw)) {
    return raw.filter((item): item is string => typeof item === "string");
  }
  if (raw !== null && typeof raw === "object" && "priority" in raw) {
    const nested = (raw as { priority?: unknown }).priority;
    if (Array.isArray(nested)) {
      return nested.filter((item): item is string => typeof item === "string");
    }
  }
  return [];
}

export interface VaultKeyEntry {
  name: string;
  hasValue: boolean;
}

export interface SettingsState {
  vaultKeys: VaultKeyEntry[];
  models: string[];
  catalog: CatalogResponse | null;
  routes: Record<string, RouteEntry>;
  routesByProject: Record<string, Record<string, RouteEntry>>;
  unifiedProfileByProject: Record<string, UnifiedModelProfile>;
  globalModelTiers: ModelTiersProfile | null;
  projectModelTiers: Record<string, ProjectModelTiersResponse>;
  usageByProject: Record<string, ProjectUsageResponse>;
  privacy: PrivacyConfig | null;
  budget: BudgetStatus | null;
  workersProbe: Record<string, ProbeResult> | null;
  workersPriority: string[];
  hooksStatus: Record<string, unknown> | null;
  doctorResults: DoctorReportNormalized | null;
  doctorFixing: boolean;
  doctorFixOutcomes: DoctorFixOutcome[];
  uiMode: UiMode;
  theme: ThemePreference;
  defaultExecutionPolicy: DefaultExecutionPolicy;
  showExtraProviders: boolean;
  enabledProviders: string[];
  securityGatesEnabled: boolean;
  advancedWorkspaceEnabled: boolean;
  geminiQuotaOnlyModels: boolean;
  geminiAutoRotateQuota: boolean;
  geminiEmbeddingsEnabled: boolean;
  executionMode: GlobalExecutionModeResponse | null;
  projectExecutionModes: Record<string, ProjectExecutionModeResponse>;
  executionModeLoading: boolean;
  executionModeError: string | null;
  customClis: CustomCliItem[];
  customCliErrors: string[];
  customClisLoading: boolean;
  customCliError: string | null;
  loading: Record<SettingsSlice, boolean>;
  error: Record<SettingsSlice, string | null>;

  setUiMode: (mode: UiMode) => void;
  setTheme: (theme: ThemePreference) => void;
  setDefaultExecutionPolicy: (policy: DefaultExecutionPolicy) => void;
  loadPreferences: () => Promise<void>;
  updatePreferences: (patch: {
    showExtraProviders?: boolean;
    enabledProviders?: string[];
    securityGatesEnabled?: boolean;
    advancedWorkspaceEnabled?: boolean;
    geminiQuotaOnlyModels?: boolean;
    geminiAutoRotateQuota?: boolean;
    geminiEmbeddingsEnabled?: boolean;
  }) => Promise<void>;
  setShowExtraProviders: (enabled: boolean) => void;
  setProviderEnabled: (providerId: string, enabled: boolean) => void;
  setSecurityGatesEnabled: (enabled: boolean) => void;
  setAdvancedWorkspaceEnabled: (enabled: boolean) => void;
  setGeminiQuotaOnlyModels: (enabled: boolean) => void;
  setGeminiAutoRotateQuota: (enabled: boolean) => void;
  setGeminiEmbeddingsEnabled: (enabled: boolean) => void;
  loadGlobalExecutionMode: () => Promise<void>;
  setGlobalExecutionMode: (mode: ExecutionMode) => Promise<void>;
  loadProjectExecutionMode: (projectId: string) => Promise<void>;
  setProjectExecutionMode: (
    projectId: string,
    body: UpdateProjectExecutionModeRequest,
  ) => Promise<void>;
  loadCustomClis: () => Promise<void>;
  createCustomCli: (body: CreateCustomCliRequest) => Promise<CreateCustomCliResponse>;
  deleteCustomCli: (toolId: string) => Promise<void>;
  testCustomCli: (toolId: string) => Promise<CustomCliTestResult>;

  loadVault: () => Promise<void>;
  putKey: (provider: string, value: string) => Promise<void>;
  deleteKey: (name: string) => Promise<void>;
  loadCatalog: () => Promise<void>;
  syncModels: (provider?: string) => Promise<void>;
  loadModels: (provider?: string, tag?: string) => Promise<void>;
  loadRoutes: (projectId: string) => Promise<void>;
  loadUnifiedProfile: (projectId: string) => Promise<UnifiedModelProfile | null>;
  saveUnifiedProfile: (
    projectId: string,
    body: UpdateUnifiedProfileRequest,
  ) => Promise<UnifiedModelProfile>;
  loadGlobalModelTiers: () => Promise<ModelTiersProfile | null>;
  saveGlobalModelTiers: (profile: ModelTiersProfile) => Promise<ModelTiersProfile>;
  loadProjectModelTiers: (projectId: string) => Promise<ProjectModelTiersResponse | null>;
  saveProjectModelTiers: (
    projectId: string,
    body: PutProjectModelTiersRequest,
  ) => Promise<ProjectModelTiersResponse>;
  saveRoutes: (
    projectId: string,
    routes: Record<string, RouteEntry>,
  ) => Promise<void>;
  loadUsage: (projectId: string) => Promise<void>;
  loadPrivacy: (projectId: string) => Promise<void>;
  savePrivacy: (projectId: string, config: PrivacyConfig) => Promise<void>;
  loadBudget: (projectId: string) => Promise<void>;
  loadWorkersProbe: () => Promise<void>;
  loadWorkersPriority: () => Promise<void>;
  saveWorkersPriority: (priority: string[]) => Promise<void>;
  loadHooksStatus: (projectId: string) => Promise<void>;
  installHooks: (projectId: string) => Promise<void>;
  uninstallHooks: (projectId: string) => Promise<void>;
  runDoctor: () => Promise<void>;
  fixDoctor: () => Promise<void>;
}

const initialLoading: Record<SettingsSlice, boolean> = {
  vault: false,
  models: false,
  routes: false,
  privacy: false,
  budget: false,
  workers: false,
  hooks: false,
  doctor: false,
};

const initialError: Record<SettingsSlice, string | null> = {
  vault: null,
  models: null,
  routes: null,
  privacy: null,
  budget: null,
  workers: null,
  hooks: null,
  doctor: null,
};

export const useSettingsStore = create<SettingsState>((set, get) => ({
  vaultKeys: [],
  models: [],
  catalog: null,
  routes: {},
  routesByProject: {},
  unifiedProfileByProject: {},
  globalModelTiers: null,
  projectModelTiers: {},
  usageByProject: {},
  privacy: null,
  budget: null,
  workersProbe: null,
  workersPriority: [],
  hooksStatus: null,
  doctorResults: null,
  doctorFixing: false,
  doctorFixOutcomes: [],
  uiMode: readInitialUiMode(),
  theme: readInitialTheme(),
  defaultExecutionPolicy: readInitialExecutionPolicy(),
  showExtraProviders: false,
  enabledProviders: [...DEFAULT_ENABLED_PROVIDERS],
  securityGatesEnabled: false,
  advancedWorkspaceEnabled: false,
  geminiQuotaOnlyModels: true,
  geminiAutoRotateQuota: true,
  geminiEmbeddingsEnabled: false,
  executionMode: null,
  projectExecutionModes: {},
  executionModeLoading: false,
  executionModeError: null,
  customClis: [],
  customCliErrors: [],
  customClisLoading: false,
  customCliError: null,
  loading: initialLoading,
  error: initialError,

  setUiMode: (mode: UiMode): void => {
    set({ uiMode: mode });
  },

  setTheme: (theme: ThemePreference): void => {
    applyDocumentTheme(theme);
    set({ theme });
  },

  setDefaultExecutionPolicy: (policy: DefaultExecutionPolicy): void => {
    set({ defaultExecutionPolicy: policy });
  },

  loadPreferences: async (): Promise<void> => {
    if (typeof systemApi?.getPreferences !== "function") {
      return;
    }
    try {
      const prefs = await systemApi.getPreferences();
      set({
        showExtraProviders: Boolean(prefs.show_extra_providers),
        enabledProviders: Array.isArray(prefs.enabled_providers)
          ? prefs.enabled_providers.map((p) => normalizeProviderId(p)).filter(Boolean)
          : [...DEFAULT_ENABLED_PROVIDERS],
        securityGatesEnabled: Boolean(prefs.security_gates_enabled),
        advancedWorkspaceEnabled: Boolean(prefs.advanced_workspace_enabled),
        geminiQuotaOnlyModels: prefs.gemini_quota_only_models ?? true,
        geminiAutoRotateQuota: prefs.gemini_auto_rotate_quota ?? true,
        geminiEmbeddingsEnabled: Boolean(prefs.gemini_embeddings_enabled),
      });
    } catch {
      // Keep local defaults when preferences endpoint is unavailable.
    }
  },

  updatePreferences: async (patch): Promise<void> => {
    set((state) => ({
      showExtraProviders: patch.showExtraProviders ?? state.showExtraProviders,
      enabledProviders: patch.enabledProviders ?? state.enabledProviders,
      securityGatesEnabled: patch.securityGatesEnabled ?? state.securityGatesEnabled,
      advancedWorkspaceEnabled:
        patch.advancedWorkspaceEnabled ?? state.advancedWorkspaceEnabled,
      geminiQuotaOnlyModels:
        patch.geminiQuotaOnlyModels ?? state.geminiQuotaOnlyModels,
      geminiAutoRotateQuota:
        patch.geminiAutoRotateQuota ?? state.geminiAutoRotateQuota,
      geminiEmbeddingsEnabled:
        patch.geminiEmbeddingsEnabled ?? state.geminiEmbeddingsEnabled,
    }));
    if (typeof systemApi?.updatePreferences !== "function") {
      return;
    }
    try {
      const payload = {
        ...(patch.showExtraProviders !== undefined
          ? { show_extra_providers: patch.showExtraProviders }
          : {}),
        ...(patch.enabledProviders !== undefined
          ? { enabled_providers: patch.enabledProviders }
          : {}),
        ...(patch.securityGatesEnabled !== undefined
          ? { security_gates_enabled: patch.securityGatesEnabled }
          : {}),
        ...(patch.advancedWorkspaceEnabled !== undefined
          ? { advanced_workspace_enabled: patch.advancedWorkspaceEnabled }
          : {}),
        ...(patch.geminiQuotaOnlyModels !== undefined
          ? { gemini_quota_only_models: patch.geminiQuotaOnlyModels }
          : {}),
        ...(patch.geminiAutoRotateQuota !== undefined
          ? { gemini_auto_rotate_quota: patch.geminiAutoRotateQuota }
          : {}),
        ...(patch.geminiEmbeddingsEnabled !== undefined
          ? { gemini_embeddings_enabled: patch.geminiEmbeddingsEnabled }
          : {}),
      };
      const saved = await systemApi.updatePreferences(payload);
      set({
        showExtraProviders: Boolean(saved.show_extra_providers),
        enabledProviders: Array.isArray(saved.enabled_providers)
          ? saved.enabled_providers.map((p) => normalizeProviderId(p)).filter(Boolean)
          : get().enabledProviders,
        securityGatesEnabled: Boolean(saved.security_gates_enabled),
        advancedWorkspaceEnabled: Boolean(saved.advanced_workspace_enabled),
        geminiQuotaOnlyModels: saved.gemini_quota_only_models ?? true,
        geminiAutoRotateQuota: saved.gemini_auto_rotate_quota ?? true,
        geminiEmbeddingsEnabled: Boolean(saved.gemini_embeddings_enabled),
      });
    } catch {
      // Keep optimistic state if backend persistence fails.
    }
  },

  setShowExtraProviders: (enabled: boolean): void => {
    void get().updatePreferences({ showExtraProviders: enabled });
  },

  setProviderEnabled: (providerId: string, enabled: boolean): void => {
    const norm = normalizeProviderId(providerId);
    if (!norm) return;
    const current = get().enabledProviders;
    const next = enabled
      ? current.includes(norm)
        ? current
        : [...current, norm]
      : current.filter((p) => normalizeProviderId(p) !== norm);
    void get().updatePreferences({ enabledProviders: next });
  },

  setGeminiQuotaOnlyModels: (enabled: boolean): void => {
    void get().updatePreferences({ geminiQuotaOnlyModels: enabled });
  },

  setGeminiAutoRotateQuota: (enabled: boolean): void => {
    void get().updatePreferences({ geminiAutoRotateQuota: enabled });
  },

  setGeminiEmbeddingsEnabled: (enabled: boolean): void => {
    void get().updatePreferences({ geminiEmbeddingsEnabled: enabled });
  },

  setSecurityGatesEnabled: (enabled: boolean): void => {
    void get().updatePreferences({ securityGatesEnabled: enabled });
  },

  setAdvancedWorkspaceEnabled: (enabled: boolean): void => {
    void get().updatePreferences({ advancedWorkspaceEnabled: enabled });
  },

  loadVault: async (): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, vault: true },
      error: { ...state.error, vault: null },
    }));
    try {
      const names = await vaultApi.list();
      set((state) => ({
        vaultKeys: names.map((name) => ({ name, hasValue: true })),
        loading: { ...state.loading, vault: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, vault: false },
        error: {
          ...state.error,
          vault: err instanceof Error ? err.message : "Failed to list vault keys",
        },
      }));
    }
  },

  putKey: async (provider: string, value: string): Promise<void> => {
    const name = vaultKeyFor(provider);
    set((state) => ({
      loading: { ...state.loading, vault: true },
      error: { ...state.error, vault: null },
    }));
    try {
      let secretRef: string | null = value;
      await vaultApi.put(name, { value: secretRef });
      secretRef = null;

      set((state) => {
        const exists = state.vaultKeys.some((k) => k.name === name);
        const nextKeys = exists
          ? state.vaultKeys.map((k) =>
              k.name === name ? { name, hasValue: true } : k,
            )
          : [...state.vaultKeys, { name, hasValue: true }];

        return {
          vaultKeys: nextKeys,
          loading: { ...state.loading, vault: false },
        };
      });
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, vault: false },
        error: {
          ...state.error,
          vault: err instanceof Error ? err.message : "Failed to put vault key",
        },
      }));
    }
  },

  deleteKey: async (providerOrName: string): Promise<void> => {
    const currentKeys = get().vaultKeys;
    const canonical = providerOrName.includes(".")
      ? providerOrName
      : vaultKeyFor(providerOrName);
    const matchingNames = Array.from(
      new Set(
        currentKeys
          .filter(
            (k) =>
              k.name === providerOrName ||
              k.name === canonical ||
              (!providerOrName.includes(".") && k.name.endsWith(`.${providerOrName}`)),
          )
          .map((k) => k.name),
      ),
    );
    const targetNames = matchingNames.length > 0 ? matchingNames : [canonical];
    set((state) => ({
      loading: { ...state.loading, vault: true },
      error: { ...state.error, vault: null },
    }));
    try {
      for (const keyName of targetNames) {
        await vaultApi.delete(keyName);
      }
      const removed = new Set(targetNames);
      set((state) => ({
        vaultKeys: state.vaultKeys.filter((k) => !removed.has(k.name)),
        loading: { ...state.loading, vault: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, vault: false },
        error: {
          ...state.error,
          vault: err instanceof Error ? err.message : "Failed to delete vault key",
        },
      }));
    }
  },

  loadCatalog: async (): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, models: true },
      error: { ...state.error, models: null },
    }));
    try {
      const catalog = await llmApi.catalog();
      set((state) => ({
        catalog,
        models: catalog.models.map((model) => model.id),
        loading: { ...state.loading, models: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, models: false },
        error: {
          ...state.error,
          models: err instanceof Error ? err.message : "Failed to load models",
        },
      }));
    }
  },

  syncModels: async (provider?: string): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, models: true },
      error: { ...state.error, models: null },
    }));
    try {
      await llmApi.refresh(provider ? { provider, force: true } : { force: true });
      const catalog = await llmApi.catalog();
      set((state) => ({
        catalog,
        models: catalog.models.map((model) => model.id),
        loading: { ...state.loading, models: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, models: false },
        error: {
          ...state.error,
          models:
            err instanceof Error ? err.message : "Failed to synchronize models",
        },
      }));
    }
  },

  loadModels: async (provider, tag): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, models: true },
      error: { ...state.error, models: null },
    }));
    try {
      const catalog = await llmApi.catalog();
      const filtered = catalog.models.filter(
        (model) =>
          (provider === undefined || model.provider === provider) &&
          (tag === undefined || model.tags.includes(tag)),
      );
      set((state) => ({
        catalog,
        models: filtered.map((model) => model.id),
        loading: { ...state.loading, models: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, models: false },
        error: {
          ...state.error,
          models: err instanceof Error ? err.message : "Failed to load models",
        },
      }));
    }
  },

  loadRoutes: async (projectId): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, routes: true },
      error: { ...state.error, routes: null },
    }));
    try {
      const routes = await llmApi.routes(projectId);
      set((state) => ({
        routes,
        routesByProject: { ...state.routesByProject, [projectId]: routes },
        loading: { ...state.loading, routes: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, routes: false },
        error: {
          ...state.error,
          routes: err instanceof Error ? err.message : "Failed to load routes",
        },
      }));
    }
  },

  saveRoutes: async (projectId, routes): Promise<void> => {
    set((state) => ({
      routes,
      routesByProject: { ...state.routesByProject, [projectId]: routes },
      loading: { ...state.loading, routes: true },
      error: { ...state.error, routes: null },
    }));
    try {
      await llmApi.putRoutes(projectId, { routes });
      set((state) => ({
        routes,
        routesByProject: { ...state.routesByProject, [projectId]: routes },
        loading: { ...state.loading, routes: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, routes: false },
        error: {
          ...state.error,
          routes: err instanceof Error ? err.message : "Failed to save routes",
        },
      }));
    }
  },

  loadUsage: async (projectId): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, budget: true },
      error: { ...state.error, budget: null },
    }));
    try {
      const usage = await llmApi.usage(projectId);
      set((state) => ({
        usageByProject: { ...state.usageByProject, [projectId]: usage },
        loading: { ...state.loading, budget: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, budget: false },
        error: {
          ...state.error,
          budget:
            err instanceof Error ? err.message : "Failed to load token usage",
        },
      }));
    }
  },

  loadPrivacy: async (projectId): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, privacy: true },
      error: { ...state.error, privacy: null },
    }));
    try {
      const privacy = await llmApi.getPrivacy(projectId);
      set((state) => ({
        privacy,
        loading: { ...state.loading, privacy: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, privacy: false },
        error: {
          ...state.error,
          privacy:
            err instanceof Error ? err.message : "Failed to load privacy config",
        },
      }));
    }
  },

  savePrivacy: async (projectId, config): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, privacy: true },
      error: { ...state.error, privacy: null },
    }));
    try {
      const updated = await llmApi.putPrivacy(projectId, config);
      set((state) => ({
        privacy: updated,
        loading: { ...state.loading, privacy: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, privacy: false },
        error: {
          ...state.error,
          privacy:
            err instanceof Error ? err.message : "Failed to save privacy config",
        },
      }));
    }
  },

  loadBudget: async (projectId): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, budget: true },
      error: { ...state.error, budget: null },
    }));
    try {
      const budget = await llmApi.budget(projectId);
      set((state) => ({
        budget,
        loading: { ...state.loading, budget: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, budget: false },
        error: {
          ...state.error,
          budget: err instanceof Error ? err.message : "Failed to load budget",
        },
      }));
    }
  },

  loadWorkersProbe: async (): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, workers: true },
      error: { ...state.error, workers: null },
    }));
    try {
      const probes = await workersApi.probe();
      set((state) => ({
        workersProbe: probes,
        loading: { ...state.loading, workers: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, workers: false },
        error: {
          ...state.error,
          workers:
            err instanceof Error ? err.message : "Failed to probe worker adapters",
        },
      }));
    }
  },

  loadWorkersPriority: async (): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, workers: true },
      error: { ...state.error, workers: null },
    }));
    try {
      const raw = await workersApi.priority();
      const normalized = normalizeWorkerPriority(raw);
      set((state) => ({
        workersPriority: normalized,
        loading: { ...state.loading, workers: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, workers: false },
        error: {
          ...state.error,
          workers:
            err instanceof Error
              ? err.message
              : "Failed to load worker priorities",
        },
      }));
    }
  },

  saveWorkersPriority: async (priority): Promise<void> => {
    const normalized = normalizeWorkerPriority(priority);
    set((state) => ({
      loading: { ...state.loading, workers: true },
      error: { ...state.error, workers: null },
    }));
    try {
      await workersApi.putPriority({ priority: normalized });
      set((state) => ({
        workersPriority: normalized,
        loading: { ...state.loading, workers: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, workers: false },
        error: {
          ...state.error,
          workers:
            err instanceof Error
              ? err.message
              : "Failed to save worker priorities",
        },
      }));
    }
  },

  loadHooksStatus: async (projectId): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, hooks: true },
      error: { ...state.error, hooks: null },
    }));
    try {
      const status = await workersApi.hooksStatus(projectId);
      set((state) => ({
        hooksStatus: status,
        loading: { ...state.loading, hooks: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, hooks: false },
        error: {
          ...state.error,
          hooks:
            err instanceof Error ? err.message : "Failed to load hooks status",
        },
      }));
    }
  },

  installHooks: async (projectId): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, hooks: true },
      error: { ...state.error, hooks: null },
    }));
    try {
      await workersApi.installHooks(projectId);
      const status = await workersApi.hooksStatus(projectId);
      set((state) => ({
        hooksStatus: status,
        loading: { ...state.loading, hooks: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, hooks: false },
        error: {
          ...state.error,
          hooks:
            err instanceof Error ? err.message : "Failed to install hooks",
        },
      }));
    }
  },

  uninstallHooks: async (projectId): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, hooks: true },
      error: { ...state.error, hooks: null },
    }));
    try {
      await workersApi.uninstallHooks(projectId);
      const status = await workersApi.hooksStatus(projectId);
      set((state) => ({
        hooksStatus: status,
        loading: { ...state.loading, hooks: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, hooks: false },
        error: {
          ...state.error,
          hooks:
            err instanceof Error ? err.message : "Failed to uninstall hooks",
        },
      }));
    }
  },

  runDoctor: async (): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, doctor: true },
      error: { ...state.error, doctor: null },
    }));
    try {
      const res = await doctorApi.diagnose();
      set((state) => ({
        doctorResults: res,
        doctorFixOutcomes: Array.isArray(res.outcomes) ? res.outcomes : [],
        loading: { ...state.loading, doctor: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        loading: { ...state.loading, doctor: false },
        error: {
          ...state.error,
          doctor:
            err instanceof Error ? err.message : "Failed to execute doctor checks",
        },
      }));
    }
  },

  fixDoctor: async (): Promise<void> => {
    set((state) => ({
      doctorFixing: true,
      loading: { ...state.loading, doctor: true },
      error: { ...state.error, doctor: null },
    }));
    try {
      const res = await doctorApi.fixSafe();
      set((state) => ({
        doctorResults: res,
        doctorFixing: false,
        doctorFixOutcomes: Array.isArray(res.outcomes) ? res.outcomes : [],
        loading: { ...state.loading, doctor: false },
      }));
    } catch (err: unknown) {
      set((state) => ({
        doctorFixing: false,
        loading: { ...state.loading, doctor: false },
        error: {
          ...state.error,
          doctor:
            err instanceof Error ? err.message : "Failed to apply safe doctor fixes",
        },
      }));
    }
  },

  loadGlobalExecutionMode: async (): Promise<void> => {
    set({ executionModeLoading: true, executionModeError: null });
    try {
      const res = await llmApi.globalExecutionMode();
      set({ executionMode: res, executionModeLoading: false });
    } catch (err: unknown) {
      set({
        executionModeLoading: false,
        executionModeError:
          err instanceof Error ? err.message : "Failed to load global execution mode",
      });
    }
  },

  setGlobalExecutionMode: async (mode: ExecutionMode): Promise<void> => {
    set({ executionModeLoading: true, executionModeError: null });
    try {
      const res = await llmApi.setGlobalExecutionMode(mode);
      set({ executionMode: res, executionModeLoading: false });
    } catch (err: unknown) {
      set({
        executionModeLoading: false,
        executionModeError:
          err instanceof Error ? err.message : "Failed to save global execution mode",
      });
    }
  },

  loadProjectExecutionMode: async (projectId: string): Promise<void> => {
    set({ executionModeLoading: true, executionModeError: null });
    try {
      const res = await llmApi.projectExecutionMode(projectId);
      set((state) => ({
        executionModeLoading: false,
        projectExecutionModes: {
          ...state.projectExecutionModes,
          [projectId]: res,
        },
      }));
    } catch (err: unknown) {
      set({
        executionModeLoading: false,
        executionModeError:
          err instanceof Error ? err.message : "Failed to load project execution mode",
      });
    }
  },

  setProjectExecutionMode: async (
    projectId: string,
    body: UpdateProjectExecutionModeRequest,
  ): Promise<void> => {
    set({ executionModeLoading: true, executionModeError: null });
    try {
      const res = await llmApi.setProjectExecutionMode(projectId, body);
      set((state) => ({
        executionModeLoading: false,
        projectExecutionModes: {
          ...state.projectExecutionModes,
          [projectId]: res,
        },
      }));
    } catch (err: unknown) {
      set({
        executionModeLoading: false,
        executionModeError:
          err instanceof Error ? err.message : "Failed to update project execution mode",
      });
    }
  },

  loadCustomClis: async (): Promise<void> => {
    set({ customClisLoading: true, customCliError: null });
    try {
      const res = await workersApi.customClis.list();
      set({
        customClis: Array.isArray(res.items) ? res.items : [],
        customCliErrors: Array.isArray(res.errors) ? res.errors : [],
        customClisLoading: false,
      });
    } catch (err: unknown) {
      set({
        customClisLoading: false,
        customCliError:
          err instanceof Error ? err.message : "Failed to load custom CLIs",
      });
    }
  },

  createCustomCli: async (
    body: CreateCustomCliRequest,
  ): Promise<CreateCustomCliResponse> => {
    set({ customClisLoading: true, customCliError: null });
    try {
      const created = await workersApi.customClis.create(body);
      const list = await workersApi.customClis.list();
      set({
        customClis: Array.isArray(list.items) ? list.items : [created.item],
        customCliErrors: Array.isArray(list.errors) ? list.errors : [],
        customClisLoading: false,
      });
      return created;
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to save custom CLI";
      set({ customClisLoading: false, customCliError: msg });
      throw err;
    }
  },

  deleteCustomCli: async (toolId: string): Promise<void> => {
    set({ customClisLoading: true, customCliError: null });
    try {
      await workersApi.customClis.remove(toolId);
      set((state) => ({
        customClis: state.customClis.filter((item) => item.tool_id !== toolId),
        customClisLoading: false,
      }));
    } catch (err: unknown) {
      set({
        customClisLoading: false,
        customCliError:
          err instanceof Error ? err.message : "Failed to delete custom CLI",
      });
    }
  },

  testCustomCli: async (toolId: string): Promise<CustomCliTestResult> => {
    return workersApi.customClis.test(toolId);
  },

  loadUnifiedProfile: async (
    projectId: string,
  ): Promise<UnifiedModelProfile | null> => {
    try {
      const profile = await llmApi.getProfile(projectId);
      set((state) => ({
        unifiedProfileByProject: {
          ...state.unifiedProfileByProject,
          [projectId]: profile,
        },
      }));
      return profile;
    } catch {
      return null;
    }
  },

  saveUnifiedProfile: async (
    projectId: string,
    body: UpdateUnifiedProfileRequest,
  ): Promise<UnifiedModelProfile> => {
    const profile = await llmApi.putProfile(projectId, body);
    set((state) => ({
      unifiedProfileByProject: {
        ...state.unifiedProfileByProject,
        [projectId]: profile,
      },
    }));
    // Refresh routes so legacy route views stay in sync with the single source of truth
    try {
      await get().loadRoutes(projectId);
    } catch {
      // Non-fatal if routes endpoint is mocked out in isolated tests
    }
    return profile;
  },

  loadGlobalModelTiers: async (): Promise<ModelTiersProfile | null> => {
    try {
      const profile = await llmApi.getGlobalTiers();
      set({ globalModelTiers: profile });
      return profile;
    } catch {
      return null;
    }
  },

  saveGlobalModelTiers: async (
    profile: ModelTiersProfile,
  ): Promise<ModelTiersProfile> => {
    set((state) => ({
      globalModelTiers: profile,
      loading: { ...state.loading, routes: true },
      error: { ...state.error, routes: null },
    }));
    try {
      const saved = await llmApi.putGlobalTiers(profile);
      set((state) => ({
        globalModelTiers: saved,
        loading: { ...state.loading, routes: false },
      }));
      return saved;
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to save global 4-tier profile";
      set((state) => ({
        loading: { ...state.loading, routes: false },
        error: { ...state.error, routes: msg },
      }));
      throw err;
    }
  },

  loadProjectModelTiers: async (
    projectId: string,
  ): Promise<ProjectModelTiersResponse | null> => {
    try {
      const res = await llmApi.getProjectTiers(projectId);
      set((state) => ({
        globalModelTiers: res.global_profile,
        projectModelTiers: {
          ...state.projectModelTiers,
          [projectId]: res,
        },
      }));
      return res;
    } catch {
      return null;
    }
  },

  saveProjectModelTiers: async (
    projectId: string,
    body: PutProjectModelTiersRequest,
  ): Promise<ProjectModelTiersResponse> => {
    set((state) => ({
      loading: { ...state.loading, routes: true },
      error: { ...state.error, routes: null },
    }));
    try {
      const saved = await llmApi.putProjectTiers(projectId, body);
      set((state) => ({
        globalModelTiers: saved.global_profile,
        projectModelTiers: {
          ...state.projectModelTiers,
          [projectId]: saved,
        },
        loading: { ...state.loading, routes: false },
      }));
      return saved;
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to save project 4-tier profile";
      set((state) => ({
        loading: { ...state.loading, routes: false },
        error: { ...state.error, routes: msg },
      }));
      throw err;
    }
  },
}));

export const settingsStore = useSettingsStore;
