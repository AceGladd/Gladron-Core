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
  PatchProjectRequest,
  PickFolderResponse,
  PrepareProjectStatusResponse,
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
  prepareStatus: Record<string, PrepareProjectStatusResponse>;
  loading: boolean;
  error: string | null;
  load: () => Promise<void>;
  select: (id: string | null) => Promise<void>;
  create: (body: CreateProjectRequest) => Promise<ProjectSummary>;
  updateProject: (pid: string, body: PatchProjectRequest) => Promise<ProjectSummary>;
  remove: (pid: string) => Promise<void>;
  inspect: (path: string) => Promise<FolderInspection>;
  pickFolder: () => Promise<PickFolderResponse>;
  addRoot: (path: string) => Promise<AddRootResponse>;
  loadAnalysis: (pid: string) => Promise<AnalysisState>;
  approveAnalysis: (
    pid: string,
    opts: ApproveAnalysisRequest,
  ) => Promise<void>;
  loadPrepareStatus: (pid: string) => Promise<PrepareProjectStatusResponse>;
  prepareProject: (pid: string, opts?: { force?: boolean }) => Promise<void>;
  stopAnalysisPolling: () => void;
}

export const useProjectsStore = create<ProjectsState>((set, get) => ({
  projects: [],
  activeProjectId: null,
  analysis: {},
  prepareStatus: {},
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

  remove: async (pid: string): Promise<void> => {
    clearAnalysisPoll();
    set({ error: null });
    try {
      await projectsApi.remove(pid);
      set((state) => {
        const nextAnalysis = { ...state.analysis };
        delete nextAnalysis[pid];
        return {
          projects: state.projects.filter((project) => project.id !== pid),
          activeProjectId: state.activeProjectId === pid ? null : state.activeProjectId,
          analysis: nextAnalysis,
        };
      });
    } catch (err: unknown) {
      set({
        error: err instanceof Error ? err.message : "Failed to remove project",
      });
      throw err;
    }
  },

  updateProject: async (
    pid: string,
    body: PatchProjectRequest,
  ): Promise<ProjectSummary> => {
    set({ error: null });
    try {
      const updated = await projectsApi.update(pid, body);
      set((state) => ({
        projects: state.projects.map((p) => (p.id === pid ? updated : p)),
      }));
      return updated;
    } catch (err: unknown) {
      set({
        error: err instanceof Error ? err.message : "Failed to update project settings",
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

  loadPrepareStatus: async (pid: string): Promise<PrepareProjectStatusResponse> => {
    const status = await projectsApi.prepareStatus(pid);
    set((state) => ({
      prepareStatus: { ...state.prepareStatus, [pid]: status },
      projects: status.is_prepared
        ? state.projects.map((p) => (p.id === pid ? { ...p, is_prepared: true } : p))
        : state.projects,
    }));
    return status;
  },

  prepareProject: async (pid: string, opts?: { force?: boolean }): Promise<void> => {
    const initial = await projectsApi.prepare(pid, { force: Boolean(opts?.force) });
    set((state) => ({
      prepareStatus: { ...state.prepareStatus, [pid]: initial },
    }));
    if (initial.is_prepared || initial.status === "ready" || initial.status === "failed") {
      if (initial.is_prepared) {
        set((state) => ({
          projects: state.projects.map((p) => (p.id === pid ? { ...p, is_prepared: true } : p)),
        }));
      }
      return;
    }

    const deadline = Date.now() + ANALYSIS_POLL_MAX_MS;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 600));
      const next = await get().loadPrepareStatus(pid);
      if (next.is_prepared || next.status === "ready" || next.status === "failed") {
        break;
      }
    }
  },
}));

export function isSelfUpdateProject(project: {
  id?: string | undefined;
  name?: string | undefined;
  repo_path?: string | undefined;
}): boolean {
  const idLower = (project.id ?? "").trim().toLowerCase();
  const nameLower = (project.name ?? "").trim().toLowerCase();
  const normRepo = (project.repo_path ?? "").replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
  return (
    idLower === "gladron_core" ||
    nameLower === "gladron_core" ||
    normRepo.endsWith("/gladron_core")
  );
}

export const projectsStore = useProjectsStore;
