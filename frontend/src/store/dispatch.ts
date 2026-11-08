/**
 * Central event dispatcher routing incoming WebSocket stream events to Zustand stores.
 */

import type { StreamEvent } from "../api/events";
import { useProjectsStore } from "./projects";
import { useRunStore } from "./run";
import { useSessionStore } from "./session";

export function dispatchEvent(event: StreamEvent): void {
  // 1. Monotonic sequence counter update in session store
  useSessionStore.getState().setLastSeq(event.seq);

  // 2. Project lifecycle events
  if (event.type === "project_created") {
    void useProjectsStore.getState().load();
  }

  // 3. Execution, verification, and module events
  useRunStore.getState().applyEvent(event);
}

export async function resyncAll(): Promise<void> {
  const activeProjectId = useProjectsStore.getState().activeProjectId;
  if (activeProjectId) {
    await useRunStore.getState().loadState(activeProjectId);
  }
}
