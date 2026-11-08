/**
 * Zustand store managing authentication session, token bootstrap, and WebSocket stream lifecycle.
 */

import { create } from "zustand";

import { ApiError, hasToken, setToken } from "../api/client";
import { projects as projectsApi, wsTicket } from "../api/endpoints";
import { StreamClient, type StreamStatus } from "../api/ws";
import { dispatchEvent, resyncAll } from "./dispatch";

export type SessionStatus =
  | "booting"
  | "needs_token"
  | "ready"
  | "unauthorized"
  | "offline";

export interface SessionState {
  status: SessionStatus;
  wsStatus: StreamStatus;
  lastSeq: number;
  error: string | null;
  bootstrap: () => Promise<void>;
  connectStream: () => Promise<void>;
  disconnectStream: () => void;
  setLastSeq: (seq: number) => void;
}

let streamClientInstance: StreamClient | null = null;

export function getStreamClient(): StreamClient | null {
  return streamClientInstance;
}

export function resetStreamClientForTesting(): void {
  if (streamClientInstance) {
    streamClientInstance.close();
    streamClientInstance = null;
  }
}

export const useSessionStore = create<SessionState>((set, get) => ({
  status: "booting",
  wsStatus: "closed",
  lastSeq: 0,
  error: null,

  bootstrap: async (): Promise<void> => {
    // 1. Read token ONCE from location.hash (#token=<value>)
    let tokenFromHash: string | null = null;
    if (typeof window !== "undefined" && window.location.hash) {
      const hashStr = window.location.hash.startsWith("#")
        ? window.location.hash.slice(1)
        : window.location.hash;
      const params = new URLSearchParams(hashStr);
      const tokenVal = params.get("token");
      if (tokenVal && tokenVal.trim().length > 0) {
        tokenFromHash = tokenVal.trim();
      }
    }

    if (tokenFromHash) {
      setToken(tokenFromHash);
      if (typeof window !== "undefined" && window.history?.replaceState) {
        window.history.replaceState(
          null,
          "",
          window.location.pathname + window.location.search,
        );
      }
    }

    if (!hasToken()) {
      set({ status: "needs_token", error: null });
      return;
    }

    // 2. Validate token with authenticated GET endpoint (projects.list)
    try {
      await projectsApi.list();
      set({ status: "ready", error: null });
    } catch (err: unknown) {
      if (err instanceof ApiError && err.status === 401) {
        set({ status: "unauthorized", error: err.message });
      } else {
        set({
          status: "offline",
          error:
            err instanceof Error ? err.message : "Service connection failed",
        });
      }
    }
  },

  connectStream: async (): Promise<void> => {
    if (!streamClientInstance) {
      streamClientInstance = new StreamClient({
        onEvent: (event) => {
          dispatchEvent(event);
        },
        onStatus: (wsStatus) => {
          set({ wsStatus });
        },
        onResync: async () => {
          await resyncAll();
        },
        fetchTicket: async () => {
          const res = await wsTicket.create();
          return res.ticket;
        },
      });
    }

    await streamClientInstance.connect(get().lastSeq);
  },

  disconnectStream: (): void => {
    if (streamClientInstance) {
      streamClientInstance.close();
      streamClientInstance = null;
    }
    set({ wsStatus: "closed" });
  },

  setLastSeq: (lastSeq: number): void => {
    set({ lastSeq });
    streamClientInstance?.setLastSeq(lastSeq);
  },
}));

export const sessionStore = useSessionStore;
