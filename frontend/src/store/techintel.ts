/**
 * Zustand store for tech intelligence, lock components, profiles, and maintenance updates.
 */

import { create } from "zustand";

import { techintel as techintelApi } from "../api/endpoints";
import type { MaintRequestBody } from "../api/types";

export interface TechIntelState {
  lock: Record<string, unknown> | null;
  components: Record<string, unknown> | null;
  profiles: Record<string, unknown> | null;
  updates: unknown[];
  loading: boolean;
  error: string | null;

  loadLock: (projectId?: string) => Promise<void>;
  loadComponents: (projectId?: string) => Promise<void>;
  refresh: (force?: boolean) => Promise<void>;
  loadProfiles: (projectId?: string) => Promise<void>;
  createMaint: (body: MaintRequestBody) => Promise<void>;
  loadUpdates: (projectId?: string, status?: string) => Promise<void>;
}

export const useTechIntelStore = create<TechIntelState>((set) => ({
  lock: null,
  components: null,
  profiles: null,
  updates: [],
  loading: false,
  error: null,

  loadLock: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await techintelApi.lock(projectId);
      set({ lock: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to load lock file",
      });
    }
  },

  loadComponents: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await techintelApi.components(projectId);
      set({ components: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error
            ? err.message
            : "Failed to load lock components",
      });
    }
  },

  refresh: async (force = false): Promise<void> => {
    set({ loading: true, error: null });
    try {
      await techintelApi.refresh({ force });
      set({ loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to refresh tech radar",
      });
    }
  },

  loadProfiles: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await techintelApi.profiles(projectId);
      set({ profiles: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to load profiles",
      });
    }
  },

  createMaint: async (body): Promise<void> => {
    set({ loading: true, error: null });
    try {
      await techintelApi.maint(body);
      set({ loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error
            ? err.message
            : "Failed to create maintenance module",
      });
      throw err;
    }
  },

  loadUpdates: async (projectId, status): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await techintelApi.updates(projectId, status);
      set({ updates: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to load updates",
      });
    }
  },
}));

export const techintelStore = useTechIntelStore;
