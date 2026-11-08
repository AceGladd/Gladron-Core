/**
 * Central event dispatcher routing incoming WebSocket stream events to Zustand stores.
 */

import type { StreamEvent } from "../api/events";
import { useMemoryStore } from "./memory";
import { usePlanningStore } from "./planning";
import { useProjectsStore } from "./projects";
import { useRunStore } from "./run";
import { useSessionStore } from "./session";
import { useTelemetryStore } from "./telemetry";

export function dispatchEvent(event: StreamEvent): void {
  // 1. Monotonic sequence counter update in session store
  useSessionStore.getState().setLastSeq(event.seq);

  // 2. Project lifecycle events
  if (event.type === "project_created" || event.type === "project_updated") {
    void useProjectsStore.getState().load();
  }

  // 3. Execution, verification, and module events
  useRunStore.getState().applyEvent(event);

  // 4. Telemetry logging and audit trail
  useTelemetryStore.getState().applyEvent(event);

  // 5. Memory proposals
  if (event.type === "proposal_created" && event.project_id) {
    void useMemoryStore.getState().loadProposals(event.project_id);
  }

  // 6. Planning and slices
  if (event.type === "slice_applied" && event.project_id) {
    void usePlanningStore.getState().loadPlan(event.project_id);
  }
}

export async function resyncAll(): Promise<void> {
  const activeProjectId = useProjectsStore.getState().activeProjectId;
  if (activeProjectId) {
    await useRunStore.getState().loadState(activeProjectId);
  }
}
