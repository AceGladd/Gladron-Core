/**
 * Zustand store managing project listing and active project selection.
 */

import { create } from "zustand";

import { projects as projectsApi } from "../api/endpoints";
import type { CreateProjectRequest, ProjectItemResponse } from "../api/types";
import { useRunStore } from "./run";

export type ProjectSummary = ProjectItemResponse;

export interface ProjectsState {
  projects: ProjectSummary[];
  activeProjectId: string | null;
  loading: boolean;
  error: string | null;
  load: () => Promise<void>;
  select: (id: string | null) => Promise<void>;
  create: (body: CreateProjectRequest) => Promise<ProjectSummary>;
}

export const useProjectsStore = create<ProjectsState>((set) => ({
  projects: [],
  activeProjectId: null,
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
    set({ activeProjectId: id });
    if (id !== null) {
      await useRunStore.getState().loadState(id);
    }
  },

  create: async (body: CreateProjectRequest): Promise<ProjectSummary> => {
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
}));

export const projectsStore = useProjectsStore;
