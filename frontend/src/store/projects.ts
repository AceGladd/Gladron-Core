/**
 * Zustand store managing project listing and active project selection.
 */

import { create } from "zustand";

import {
  analysis as analysisApi,
  projects as projectsApi,
  workspace as workspaceApi,
} from "../api/endpoints";
import type {
  AddRootResponse,
  AnalysisState,
  ApproveAnalysisRequest,
  CreateProjectRequest,
  FolderInspection,
  PickFolderResponse,
  ProjectItemResponse,
} from "../api/types";
import { useRunStore } from "./run";

export type ProjectSummary = ProjectItemResponse;

export const ANALYSIS_POLL_INTERVAL_MS = 1_500;
export const ANALYSIS_POLL_MAX_MS = 10 * 60 * 1_000;

let analysisPollTimer: ReturnType<typeof setTimeout> | null = null;
let analysisPollGeneration = 0;

function clearAnalysisPoll(): void {
  analysisPollGeneration += 1;
  if (analysisPollTimer !== null) {
    clearTimeout(analysisPollTimer);
    analysisPollTimer = null;
  }
}

export interface ProjectsState {
  projects: ProjectSummary[];
  activeProjectId: string | null;
  analysis: Record<string, AnalysisState>;
  loading: boolean;
  error: string | null;
  load: () => Promise<void>;
  select: (id: string | null) => Promise<void>;
  create: (body: CreateProjectRequest) => Promise<ProjectSummary>;
  inspect: (path: string) => Promise<FolderInspection>;
  pickFolder: () => Promise<PickFolderResponse>;
  addRoot: (path: string) => Promise<AddRootResponse>;
  loadAnalysis: (pid: string) => Promise<AnalysisState>;
  approveAnalysis: (
    pid: string,
    opts: ApproveAnalysisRequest,
  ) => Promise<void>;
  stopAnalysisPolling: () => void;
}

export const useProjectsStore = create<ProjectsState>((set, get) => ({
  projects: [],
  activeProjectId: null,
  analysis: {},
  loading: false,
  error: null,

  load: async (): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const list = await projectsApi.list();
      set({ projects: list, loading: false, error: null });
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to load projects",
      });
    }
  },

  select: async (id: string | null): Promise<void> => {
    clearAnalysisPoll();
    set({ activeProjectId: id });
    if (id !== null) {
      await useRunStore.getState().loadState(id);
    }
  },

  create: async (body: CreateProjectRequest): Promise<ProjectSummary> => {
    clearAnalysisPoll();
    set({ loading: true, error: null });
    try {
      const created = await projectsApi.create(body);
      set((state) => ({
        projects: [...state.projects, created],
        activeProjectId: created.id,
        loading: false,
      }));
      await useRunStore.getState().loadState(created.id);
      return created;
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to create project",
      });
      throw err;
    }
  },

  inspect: async (path: string): Promise<FolderInspection> => {
    return workspaceApi.inspect(path);
  },

  pickFolder: async (): Promise<PickFolderResponse> => {
    return workspaceApi.pickFolder();
  },

  addRoot: async (path: string): Promise<AddRootResponse> => {
    return workspaceApi.addRoot(path);
  },

  loadAnalysis: async (pid: string): Promise<AnalysisState> => {
    const analysis = await analysisApi.get(pid);
    set((state) => ({
      analysis: { ...state.analysis, [pid]: analysis },
    }));
    return analysis;
  },

  approveAnalysis: async (pid, opts): Promise<void> => {
    clearAnalysisPoll();
    const generation = analysisPollGeneration;
    const expectedActive = get().activeProjectId;
    const deadline = Date.now() + ANALYSIS_POLL_MAX_MS;

    await analysisApi.approve(pid, opts);
    await get().loadAnalysis(pid);
    if (get().analysis[pid]?.status !== "analyzing") {
      return;
    }

    const finish = (): void => {
      if (generation === analysisPollGeneration) {
        clearAnalysisPoll();
      }
    };

    const schedule = (): void => {
      analysisPollTimer = setTimeout(() => {
        analysisPollTimer = null;
        void (async (): Promise<void> => {
          if (generation !== analysisPollGeneration) {
            return;
          }
          if (get().activeProjectId !== expectedActive) {
            finish();
            return;
          }
          if (Date.now() > deadline) {
            finish();
            return;
          }
          try {
            const next = await analysisApi.get(pid);
            if (generation !== analysisPollGeneration) {
              return;
            }
            set((state) => ({
              analysis: { ...state.analysis, [pid]: next },
            }));
            if (next.status !== "analyzing") {
              finish();
              return;
            }
          } catch {
            finish();
            return;
          }
          if (generation !== analysisPollGeneration) {
            return;
          }
          schedule();
        })();
      }, ANALYSIS_POLL_INTERVAL_MS);
    };

    schedule();
  },

  stopAnalysisPolling: (): void => {
    clearAnalysisPoll();
  },
}));

export const projectsStore = useProjectsStore;
