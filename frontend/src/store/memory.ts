/**
 * Zustand store for Brain files (LRU cache of 30 files), Proposals, Rules, and ADRs.
 */

import { create } from "zustand";

import { memory as memoryApi } from "../api/endpoints";
import type {
  AdrDoc,
  BrainFileResponse,
  CreateRuleRequest,
  ProposalKind,
  ProposalStatus,
  ProposalView,
  Rule,
} from "../api/types";

const MAX_LRU_FILES = 30;

export function brainCacheKey(projectId: string, filePath: string): string {
  return `${projectId}::${filePath}`;
}

export interface MemoryState {
  tree: string[];
  treeProjectId: string | null;
  fileCache: Record<string, BrainFileResponse>;
  cacheOrder: string[];
  proposals: ProposalView[];
  adrs: AdrDoc[];
  rules: Rule[];
  loading: boolean;
  error: string | null;

  loadTree: (projectId: string) => Promise<void>;
  loadFile: (projectId: string, path: string) => Promise<BrainFileResponse>;
  getCachedFile: (projectId: string, path: string) => BrainFileResponse | undefined;
  loadProposals: (
    projectId: string,
    status?: ProposalStatus,
    kind?: ProposalKind,
  ) => Promise<void>;
  approveProposal: (
    projectId: string,
    id: string,
    editedText?: string,
  ) => Promise<void>;
  rejectProposal: (
    projectId: string,
    id: string,
    note?: string,
  ) => Promise<void>;
  saveRule: (projectId: string, body: CreateRuleRequest) => Promise<void>;
  loadRules: (projectId: string) => Promise<void>;
  loadAdrs: (projectId: string, status?: string) => Promise<void>;
  submitCorrection: (projectId: string, count: number) => Promise<void>;
}

export const useMemoryStore = create<MemoryState>((set, get) => ({
  tree: [],
  treeProjectId: null,
  fileCache: {},
  cacheOrder: [],
  proposals: [],
  adrs: [],
  rules: [],
  loading: false,
  error: null,

  getCachedFile: (projectId, filePath): BrainFileResponse | undefined => {
    const key = brainCacheKey(projectId, filePath);
    return get().fileCache[key];
  },

  loadTree: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await memoryApi.brainTree(projectId);
      set({ tree: res.files, treeProjectId: projectId, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to load brain tree",
      });
    }
  },

  loadFile: async (projectId, filePath): Promise<BrainFileResponse> => {
    const { fileCache, cacheOrder } = get();
    const cacheKey = brainCacheKey(projectId, filePath);

    // 1. If cached for this project, update LRU access order and return immediately
    const cached = fileCache[cacheKey];
    if (cached) {
      const filteredOrder = cacheOrder.filter((p) => p !== cacheKey);
      set({ cacheOrder: [...filteredOrder, cacheKey] });
      return cached;
    }

    // 2. Fetch file content
    set({ loading: true, error: null });
    try {
      const res = await memoryApi.brainFile(projectId, filePath);

      set((state) => {
        let nextOrder = state.cacheOrder.filter((p) => p !== cacheKey);
        const nextCache = { ...state.fileCache };

        // Evict oldest if exceeding limit
        if (nextOrder.length >= MAX_LRU_FILES) {
          const oldest = nextOrder[0];
          if (oldest !== undefined) {
            delete nextCache[oldest];
            nextOrder = nextOrder.slice(1);
          }
        }

        nextCache[cacheKey] = res;
        nextOrder.push(cacheKey);

        return {
          fileCache: nextCache,
          cacheOrder: nextOrder,
          loading: false,
        };
      });

      return res;
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to load brain file",
      });
      throw err;
    }
  },

  loadProposals: async (projectId, status, kind): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await memoryApi.listProposals(projectId, status, kind);
      set({ proposals: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to load proposals",
      });
    }
  },

  approveProposal: async (projectId, id, editedText): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const body = editedText !== undefined ? { text: editedText } : undefined;
      const updated = await memoryApi.approveProposal(projectId, id, body);
      set((state) => ({
        proposals: state.proposals.map((p) => (p.id === id ? updated : p)),
        loading: false,
      }));
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to approve proposal",
      });
      throw err;
    }
  },

  rejectProposal: async (projectId, id, note): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const body = note !== undefined ? { note } : undefined;
      const updated = await memoryApi.rejectProposal(projectId, id, body);
      set((state) => ({
        proposals: state.proposals.map((p) => (p.id === id ? updated : p)),
        loading: false,
      }));
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to reject proposal",
      });
      throw err;
    }
  },

  saveRule: async (projectId, body): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const created = await memoryApi.createRule(projectId, body);
      set((state) => ({
        rules: [...state.rules, created],
        loading: false,
      }));
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to save rule",
      });
      throw err;
    }
  },

  loadRules: async (projectId): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await memoryApi.rules(projectId);
      set({ rules: res.rules, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to load rules",
      });
    }
  },

  loadAdrs: async (projectId, status): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const res = await memoryApi.adrs(projectId, status);
      set({ adrs: res, loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error: err instanceof Error ? err.message : "Failed to load ADRs",
      });
    }
  },

  submitCorrection: async (projectId, count): Promise<void> => {
    set({ loading: true, error: null });
    try {
      await memoryApi.corrections(projectId, { count });
      set({ loading: false });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error ? err.message : "Failed to submit correction",
      });
      throw err;
    }
  },
}));

export const memoryStore = useMemoryStore;
