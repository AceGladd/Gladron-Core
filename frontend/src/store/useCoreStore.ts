import { create } from "zustand";

import { fetchHookLogs, fetchMcpInspect, fetchProjectMemory } from "../api/brainApi";
import type { McpInspectResponse } from "../api/brainApi";

interface CoreState {
  memoryFiles: Record<string, string>;
  hookLogs: Array<Record<string, unknown>>;
  mcpInspect: McpInspectResponse | null;
  loading: boolean;
  loadAll: (projectId: string) => Promise<void>;
}

export const useCoreStore = create<CoreState>((set) => ({
  memoryFiles: {},
  hookLogs: [],
  mcpInspect: null,
  loading: false,
  loadAll: async (projectId) => {
    set({ loading: true });
    try {
      const [mem, hooks, mcp] = await Promise.all([
        fetchProjectMemory(projectId).catch(() => ({ files: {} })),
        fetchHookLogs(projectId, 100).catch(() => ({ logs: [] })),
        fetchMcpInspect(projectId).catch(() => null),
      ]);
      set({
        memoryFiles: mem.files,
        hookLogs: hooks.logs,
        mcpInspect: mcp,
        loading: false,
      });
    } catch {
      set({ loading: false });
    }
  },
}));
