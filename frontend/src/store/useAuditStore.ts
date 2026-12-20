import { create } from "zustand";

import {
  ALL_IDES,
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
  selectedIdes: [...ALL_IDES],
  companionEnabled: false,
  includePhaseB: false,
  selectedModel: "claude-sonnet-5-5",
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
  setCompanionEnabled: (enabled) => set({ companionEnabled: enabled }),
  setIncludePhaseB: (enabled) => set({ includePhaseB: enabled }),
  setSelectedModel: (modelId) => set({ selectedModel: modelId }),
  setEffortTier: (tier) => set({ effortTier: tier }),

  loadModels: async () => {
    try {
      const data = await fetchBrainModels();
      set({ models: data.models });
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
