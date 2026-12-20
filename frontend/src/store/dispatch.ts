/**
 * Central event dispatcher routing incoming WebSocket stream events to v2 Zustand stores.
 */

import type { StreamEvent } from "../api/events";
import { useMemoryStore } from "./memory";
import { useProjectsStore } from "./projects";
import { useSessionStore } from "./session";
import { useTelemetryStore } from "./telemetry";

export function dispatchEvent(event: StreamEvent): void {
  // 1. Monotonic sequence counter update in session store
  useSessionStore.getState().setLastSeq(event.seq);

  // 2. Project lifecycle events
  if (event.type === "project_created" || event.type === "project_updated") {
    void useProjectsStore.getState().load();
  }

  // 3. Telemetry logging and audit trail
  useTelemetryStore.getState().applyEvent(event);

  // 4. Memory proposals
  if (event.type === "proposal_created" && event.project_id) {
    void useMemoryStore.getState().loadProposals(event.project_id);
  }
}

export async function resyncAll(): Promise<void> {
  await useProjectsStore.getState().load();
}
