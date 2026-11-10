/**
 * Zustand store for application settings, vault secrets (names/flags only), LLM routes, and worker probes.
 */

import { create } from "zustand";

import {
  doctor as doctorApi,
  llm as llmApi,
  vault as vaultApi,
  vaultKeyFor,
  workers as workersApi,
} from "../api/endpoints";
import type {
  BudgetStatus,
  CatalogResponse,
  PrivacyConfig,
  ProbeResult,
  ProjectUsageResponse,
  RouteEntry,
} from "../api/types";

export type SettingsSlice =
  | "vault"
  | "models"
  | "routes"
  | "privacy"
  | "budget"
  | "workers"
  | "hooks"
  | "doctor";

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
  usageByProject: Record<string, ProjectUsageResponse>;
  privacy: PrivacyConfig | null;
  budget: BudgetStatus | null;
  workersProbe: Record<string, ProbeResult> | null;
  workersPriority: string[];
  hooksStatus: Record<string, unknown> | null;
  doctorResults: { ok: boolean; checks: unknown[] } | null;
  loading: Record<SettingsSlice, boolean>;
  error: Record<SettingsSlice, string | null>;

  loadVault: () => Promise<void>;
  putKey: (provider: string, value: string) => Promise<void>;
  deleteKey: (name: string) => Promise<void>;
  loadCatalog: () => Promise<void>;
  syncModels: (provider?: string) => Promise<void>;
  loadModels: (provider?: string, tag?: string) => Promise<void>;
  loadRoutes: (projectId: string) => Promise<void>;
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

export const useSettingsStore = create<SettingsState>((set) => ({
  vaultKeys: [],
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
  loading: initialLoading,
  error: initialError,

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

  deleteKey: async (name: string): Promise<void> => {
    set((state) => ({
      loading: { ...state.loading, vault: true },
      error: { ...state.error, vault: null },
    }));
    try {
      await vaultApi.delete(name);
      set((state) => ({
        vaultKeys: state.vaultKeys.filter((k) => k.name !== name),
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
      const priority = await workersApi.priority();
      set((state) => ({
        workersPriority: priority,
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
    set((state) => ({
      loading: { ...state.loading, workers: true },
      error: { ...state.error, workers: null },
    }));
    try {
      await workersApi.putPriority({ priority });
      set((state) => ({
        workersPriority: priority,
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
}));

export const settingsStore = useSettingsStore;
