/**
 * Central event dispatcher routing incoming WebSocket stream events to v2 Zustand stores.
 */

import type { StreamEvent } from "../api/events";
import { useBrainFleetStore } from "./useBrainFleetStore";
import { useSessionStore } from "./session";
import { useTelemetryStore } from "./telemetry";

export function dispatchEvent(event: StreamEvent): void {
  // 1. Monotonic sequence counter update in session store
  useSessionStore.getState().setLastSeq(event.seq);

  // 2. Project lifecycle events
  if (event.type === "project_created" || event.type === "project_updated") {
    void useBrainFleetStore.getState().loadFleet();
  }

  // 3. Telemetry logging and audit trail
  useTelemetryStore.getState().applyEvent(event);
}

export async function resyncAll(): Promise<void> {
  await useBrainFleetStore.getState().loadFleet();
}
