import { create } from "zustand";

import {
  attachProject,
  cancelJob,
  deleteProject,
  fetchFleet,
  fetchProjectHealth,
  reverifyProject,
  rollbackProject,
  runProjectPipeline,
  streamJobEvents,
  upgradeAllFleet,
} from "../api/brainApi";
import type {
  BrainJobState,
  EffortTier,
  FleetProject,
  IdeName,
  JobEvent,
  ProjectHealthLedger,
} from "../api/brainApi";

interface BrainFleetState {
  projects: FleetProject[];
  selectedId: string | null;
  healthByProject: Record<string, ProjectHealthLedger>;
  activeJob: BrainJobState | null;
  jobLogs: JobEvent[];
  loading: boolean;
  error: string | null;
  loadFleet: () => Promise<void>;
  selectProject: (projectId: string) => void;
  attach: (repoRoot: string, selectedIdes: IdeName[], companionEnabled: boolean) => Promise<void>;
  remove: (projectId: string) => Promise<void>;
  startPipeline: (
    projectId: string,
    opts: {
      runPhaseB: boolean;
      selectedIdes: IdeName[];
      companionEnabled: boolean;
      modelId?: string;
      effortTier?: EffortTier;
    },
  ) => Promise<void>;
  cancelActiveJob: () => Promise<void>;
  reverify: (projectId: string) => Promise<void>;
  rollback: (projectId: string) => Promise<void>;
  upgradeAll: () => Promise<void>;
}

let activeAbort: AbortController | null = null;

export const useBrainFleetStore = create<BrainFleetState>((set, get) => ({
  projects: [],
  selectedId: null,
  healthByProject: {},
  activeJob: null,
  jobLogs: [],
  loading: false,
  error: null,

  loadFleet: async () => {
    set({ loading: true, error: null });
    try {
      const data = await fetchFleet();
      const firstId = get().selectedId ?? data.projects[0]?.id ?? null;
      set({ projects: data.projects, selectedId: firstId, loading: false });
      if (firstId) {
        try {
          const ledger = await fetchProjectHealth(firstId);
          set((s) => ({
            healthByProject: { ...s.healthByProject, [firstId]: ledger },
          }));
        } catch {
          // Project has not been verified yet.
        }
      }
    } catch (err) {
      set({ loading: false, error: err instanceof Error ? err.message : String(err) });
    }
  },

  selectProject: (projectId) => {
    set({ selectedId: projectId });
    void fetchProjectHealth(projectId)
      .then((ledger) => {
        set((s) => ({ healthByProject: { ...s.healthByProject, [projectId]: ledger } }));
      })
      .catch(() => undefined);
  },

  attach: async (repoRoot, selectedIdes, companionEnabled) => {
    const proj = await attachProject({
      repo_root: repoRoot,
      selected_ides: selectedIdes,
      companion_enabled: companionEnabled,
    });
    await get().loadFleet();
    set({ selectedId: proj.id });
  },

  remove: async (projectId) => {
    await deleteProject(projectId);
    await get().loadFleet();
  },

  startPipeline: async (projectId, opts) => {
    if (activeAbort) {
      activeAbort.abort();
    }
    const controller = new AbortController();
    activeAbort = controller;

    const body: {
      run_phase_b: boolean;
      selected_ides: IdeName[];
      companion_enabled: boolean;
      model_id?: string;
      effort_tier?: EffortTier;
    } = {
      run_phase_b: opts.runPhaseB,
      selected_ides: opts.selectedIdes,
      companion_enabled: opts.companionEnabled,
    };
    if (opts.modelId) {
      body.model_id = opts.modelId;
    }
    if (opts.effortTier) {
      body.effort_tier = opts.effortTier;
    }
    const job = await runProjectPipeline(projectId, body);
    set({ activeJob: job, jobLogs: job.events, error: null });

    try {
      await streamJobEvents(
        job.job_id,
        (ev) => {
          set((s) => ({
            jobLogs: [...s.jobLogs, ev],
            activeJob: s.activeJob
              ? { ...s.activeJob, stage: ev.stage, awaiting_green: ev.awaiting_green }
              : null,
          }));
        },
        (status) => {
          set((s) => ({
            activeJob: s.activeJob
              ? {
                  ...s.activeJob,
                  status: status as BrainJobState["status"],
                  awaiting_green: false,
                }
              : null,
          }));
          void fetchProjectHealth(projectId)
            .then((ledger) => {
              set((s) => ({ healthByProject: { ...s.healthByProject, [projectId]: ledger } }));
            })
            .catch(() => undefined);
          void get().loadFleet();
        },
        controller.signal,
      );
    } catch (err) {
      if (!controller.signal.aborted) {
        set({ error: err instanceof Error ? err.message : String(err) });
      }
    }
  },

  cancelActiveJob: async () => {
    const job = get().activeJob;
    if (!job) return;
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    await cancelJob(job.job_id);
    set((s) => ({
      activeJob: s.activeJob ? { ...s.activeJob, status: "cancelled", awaiting_green: false } : null,
    }));
  },

  reverify: async (projectId) => {
    const ledger = await reverifyProject(projectId);
    set((s) => ({ healthByProject: { ...s.healthByProject, [projectId]: ledger } }));
  },

  rollback: async (projectId) => {
    await rollbackProject(projectId);
    await get().reverify(projectId);
  },

  upgradeAll: async () => {
    await upgradeAllFleet();
    await get().loadFleet();
  },
}));
