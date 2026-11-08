/**
 * Zustand store for planning, inception, drafts, and Architecture Review Records (ARRs).
 */

import { create } from "zustand";

import { planning as planningApi } from "../api/endpoints";
import type {
  ArrView,
  InceptionAnswerRequest,
  InceptionStartRequest,
  InceptionStatusResponse,
  ModulePatchRequest,
  PlanResponse,
  SliceProposalResponse,
} from "../api/types";

export interface PlanningState {
  inception: InceptionStatusResponse | null;
  plan: PlanResponse | null;
  arrs: ArrView[];
  sliceProposals: Record<string, SliceProposalResponse>;
  draftModules: Record<string, ModulePatchRequest>;
  loading: boolean;
  error: string | null;

  startInception: (
    projectId: string,
    body: InceptionStartRequest,
  ) => Promise<void>;
  loadInceptionStatus: (projectId: string) => Promise<void>;
  answerFork: (
    projectId: string,
    body: InceptionAnswerRequest,
  ) => Promise<void>;
  loadPlan: (projectId: string) => Promise<void>;
  decompose: (projectId: string) => Promise<void>;
  setModuleDraft: (moduleId: string, patch: ModulePatchRequest) => void;
  clearModuleDraft: (moduleId: string) => void;
  saveDraft: (projectId: string, moduleId: string) => Promise<void>;
  editModule: (
    projectId: string,
    moduleId: string,
    patch: ModulePatchRequest,
  ) => Promise<void>;
  approvePlan: (projectId: string) => Promise<void>;
  loadArrs: (projectId: string, status?: string) => Promise<void>;
  decideArr: (
    projectId: string,
    arrId: string,
    approve: boolean,
    note?: string,
  ) => Promise<void>;
}

export const usePlanningStore = create<PlanningState>((set, get) => ({
  inception: null,
  plan: null,
  arrs: [],
  sliceProposals: {},
  draftModules: {},
  loading: false,
  error: null,

  startInception: async (projectId, body): Promise<void> => {
    set({ loading: true, error: null });
    try {
      await planningApi.startInception(projectId, body);
      const statusRes = await planningApi.inceptionStatus(projectId);
      set({ inception: statusRes, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error
            ? err.message
            : "Failed to start inception workflow",
      });
    }
  },

  loadInceptionStatus: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await planningApi.inceptionStatus(projectId);
      set({ inception: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error
            ? err.message
            : "Failed to load inception status",
      });
    }
  },

  answerFork: async (projectId, body): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await planningApi.answerInception(projectId, body);
      set({ inception: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to answer fork",
      });
    }
  },

  loadPlan: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const planRes = await planningApi.getPlan(projectId);
      set({ plan: planRes, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to load plan",
      });
    }
  },

  decompose: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      await planningApi.decompose(projectId);
      const planRes = await planningApi.getPlan(projectId);
      set({ plan: planRes, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to decompose plan",
      });
    }
  },

  setModuleDraft: (moduleId, patch): void => {
    set((state) => ({
      draftModules: {
        ...state.draftModules,
        [moduleId]: {
          ...(state.draftModules[moduleId] ?? {}),
          ...patch,
        },
      },
    }));
  },

  clearModuleDraft: (moduleId): void => {
    set((state) => {
      const nextDrafts = { ...state.draftModules };
      delete nextDrafts[moduleId];
      return { draftModules: nextDrafts };
    });
  },

  saveDraft: async (projectId, moduleId): Promise<void> => {
    const draft = get().draftModules[moduleId];
    if (!draft) return;

    set({ loading: true, error: null });
    try {
      const updatedModule = await planningApi.putModule(
        projectId,
        moduleId,
        draft,
      );
      set((state) => {
        const nextDrafts = { ...state.draftModules };
        delete nextDrafts[moduleId];

        let nextModules = state.plan?.modules ?? [];
        const exists = nextModules.some((m) => m.id === moduleId);
        if (exists) {
          nextModules = nextModules.map((m) =>
            m.id === moduleId ? updatedModule : m,
          );
        } else {
          nextModules = [...nextModules, updatedModule];
        }

        return {
          draftModules: nextDrafts,
          plan: state.plan ? { ...state.plan, modules: nextModules } : null,
          loading: false,
        };
      });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to save module draft",
      });
      throw err;
    }
  },

  editModule: async (projectId, moduleId, patch): Promise<void> => {
    get().setModuleDraft(moduleId, patch);
    await get().saveDraft(projectId, moduleId);
  },

  approvePlan: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await planningApi.approvePlan(projectId);
      set((state) => ({
        plan: state.plan ? { ...state.plan, state: res.status } : null,
        loading: false,
      }));
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to approve plan",
      });
      throw err;
    }
  },

  loadArrs: async (projectId, status): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await planningApi.listArrs(projectId, status);
      set({ arrs: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to load ARRs",
      });
    }
  },

  decideArr: async (projectId, arrId, approve, note): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const actionBody = note !== undefined ? { note } : undefined;
      const updated = approve
        ? await planningApi.approveArr(projectId, arrId, actionBody)
        : await planningApi.rejectArr(projectId, arrId, actionBody);

      set((state) => ({
        arrs: state.arrs.map((a) => (a.id === arrId ? updated : a)),
        loading: false,
      }));
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to decide ARR",
      });
      throw err;
    }
  },
}));

export const planningStore = usePlanningStore;
