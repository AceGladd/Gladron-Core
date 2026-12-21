import { create } from "zustand";

import {
  applyFindingPatch,
  fetchBrainModels,
  fetchFindings,
  fetchTechRadar,
} from "../api/brainApi";
import type {
  AuditFinding,
  BrainModelInfo,
  EffortTier,
  IdeName,
  PhaseAReport,
  PhaseBReport,
} from "../api/brainApi";

interface AuditState {
  selectedIdes: IdeName[];
  companionEnabled: boolean;
  includePhaseB: boolean;
  selectedModel: string;
  effortTier: EffortTier;
  models: BrainModelInfo[];
  techRadar: PhaseAReport | null;
  findingsReport: PhaseBReport | null;
  diffModalFinding: AuditFinding | null;
  toggleIde: (ide: IdeName) => void;
  setSelectedIdes: (ides: IdeName[]) => void;
  setCompanionEnabled: (enabled: boolean) => void;
  setIncludePhaseB: (enabled: boolean) => void;
  setSelectedModel: (modelId: string) => void;
  setEffortTier: (tier: EffortTier) => void;
  loadModels: () => Promise<void>;
  loadTechRadar: (projectId: string, refresh?: boolean) => Promise<void>;
  loadFindings: (projectId: string) => Promise<void>;
  openDiffModal: (finding: AuditFinding) => void;
  closeDiffModal: () => void;
  approveAndApplyFinding: (projectId: string, findingId: string, content: string) => Promise<boolean>;
}

export const useAuditStore = create<AuditState>((set, get) => ({
  selectedIdes: [],
  companionEnabled: false,
  includePhaseB: true,
  selectedModel: "anthropic:claude-sonnet-5-5",
  effortTier: "medium",
  models: [],
  techRadar: null,
  findingsReport: null,
  diffModalFinding: null,

  toggleIde: (ide) => {
    const cur = get().selectedIdes;
    const next = cur.includes(ide) ? cur.filter((x) => x !== ide) : [...cur, ide];
    set({ selectedIdes: next });
  },
  setSelectedIdes: (ides) => set({ selectedIdes: [...ides] }),
  setCompanionEnabled: (enabled) => set({ companionEnabled: enabled }),
  setIncludePhaseB: (enabled) => set({ includePhaseB: enabled }),
  setSelectedModel: (modelId) => set({ selectedModel: modelId }),
  setEffortTier: (tier) => set({ effortTier: tier }),

  loadModels: async () => {
    try {
      const data = await fetchBrainModels();
      const loaded = Array.isArray(data.models) ? data.models : [];
      const cur = get().selectedModel;
      const matches = loaded.some(
        (m) => `${m.provider}:${m.id}` === cur || m.id === cur,
      );
      let nextModel = cur;
      if (loaded.length === 0) {
        nextModel = "";
      } else if (!matches) {
        const preferred =
          loaded.find((m) => m.provider === "anthropic" && m.id === "claude-sonnet-5-5") ??
          loaded[0];
        if (preferred) {
          nextModel = `${preferred.provider}:${preferred.id}`;
        }
      }
      set({ models: loaded, selectedModel: nextModel });
    } catch {
      set({ models: [] });
    }
  },

  loadTechRadar: async (projectId, refresh = false) => {
    try {
      const report = await fetchTechRadar(projectId, refresh);
      set({ techRadar: report });
    } catch {
      set({ techRadar: null });
    }
  },

  loadFindings: async (projectId) => {
    try {
      const rep = await fetchFindings(projectId);
      set({ findingsReport: rep });
    } catch {
      set({ findingsReport: null });
    }
  },

  openDiffModal: (finding) => set({ diffModalFinding: finding }),
  closeDiffModal: () => set({ diffModalFinding: null }),

  approveAndApplyFinding: async (projectId, findingId, content) => {
    const res = await applyFindingPatch(projectId, findingId, content);
    if (res.ok) {
      set({ diffModalFinding: null });
      await get().loadFindings(projectId);
    }
    return res.ok;
  },
}));
