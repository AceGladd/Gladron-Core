/**
 * Zustand store for streaming telemetry, line formatting, ring-buffer eviction, and filtering.
 */

import { create } from "zustand";

import type {
  CommandPayload,
  FindingPayload,
  GateFinishedPayload,
  GateStartedPayload,
  MapStatusPayload,
  NotificationPayload,
  RunnerErrorPayload,
  StreamEvent,
  VerificationFinishedPayload,
  WorkerOutputPayload,
} from "../api/events";

export type TelemetryLevel = "info" | "warn" | "error" | "success";
export type TelemetrySource =
  | "worker"
  | "gate"
  | "finding"
  | "system"
  | "command";

export interface TelemetryLine {
  id: number;
  ts: string;
  level: TelemetryLevel;
  source: TelemetrySource;
  text: string;
  gate?: string;
  severity?: string;
}

export interface TelemetryFilters {
  levels: TelemetryLevel[];
  sources: TelemetrySource[];
  text: string;
}

export interface ProjectTelemetry {
  lines: TelemetryLine[];
  queue: TelemetryLine[];
  paused: boolean;
  counters: Record<TelemetryLevel, number>;
}

export interface TelemetryState {
  byProject: Record<string, ProjectTelemetry>;
  filters: TelemetryFilters;
  setFilters: (filters: Partial<TelemetryFilters>) => void;
  setPaused: (projectId: string, paused: boolean) => void;
  clear: (projectId: string) => void;
  applyEvent: (event: StreamEvent) => void;
}

const MAX_LINES = 5000;
let nextLineId = 1;

export function formatEventToLine(
  event: StreamEvent,
): Omit<TelemetryLine, "id"> | null {
  const ts = event.timestamp;

  switch (event.type) {
    case "worker_output": {
      const p = event.payload as WorkerOutputPayload;
      return {
        ts,
        level: "info",
        source: "worker",
        text: p.text,
      };
    }

    case "gate_started": {
      const p = event.payload as GateStartedPayload;
      return {
        ts,
        level: "info",
        source: "gate",
        gate: p.gate,
        text: `[${p.gate}] Gate started`,
      };
    }

    case "gate_finished": {
      const p = event.payload as GateFinishedPayload;
      const level: TelemetryLevel =
        p.status === "PASSED" ? "success" : "warn";
      return {
        ts,
        level,
        source: "gate",
        gate: p.gate,
        text: `[${p.gate}] Gate finished: ${p.status} (${p.duration_ms}ms, ${p.findings_count} findings)`,
      };
    }

    case "finding": {
      const p = event.payload as FindingPayload;
      const level: TelemetryLevel =
        p.severity === "HIGH" || p.severity === "CRITICAL"
          ? "error"
          : "warn";
      const filePart = p.file
        ? ` at ${p.file}${p.line !== undefined && p.line !== null ? `:${p.line}` : ""}`
        : "";
      return {
        ts,
        level,
        source: "finding",
        gate: p.gate,
        severity: p.severity,
        text: `[${p.gate} ${p.severity}] ${p.rule_id}${filePart} — ${p.message}`,
      };
    }

    case "verification_finished": {
      const p = event.payload as VerificationFinishedPayload;
      return {
        ts,
        level: p.passed ? "success" : "error",
        source: "system",
        text: `[Verification] ${p.passed ? "PASSED" : "FAILED"} (fingerprint: ${p.fingerprint})`,
      };
    }

    case "command": {
      const p = event.payload as CommandPayload;
      return {
        ts,
        level: "info",
        source: "command",
        text: `Command '${p.name}' by ${p.actor}`,
      };
    }

    case "notification": {
      const p = event.payload as NotificationPayload;
      const level: TelemetryLevel =
        p.kind === "error"
          ? "error"
          : p.kind === "warning"
            ? "warn"
            : "info";
      return {
        ts,
        level,
        source: "system",
        text: `[${p.title}] ${p.body}`,
      };
    }

    case "runner_error": {
      const p = event.payload as RunnerErrorPayload;
      return {
        ts,
        level: "error",
        source: "system",
        text: `Runner error: ${p.detail}`,
      };
    }

    case "map_status": {
      const p = event.payload as MapStatusPayload;
      return {
        ts,
        level: p.degraded ? "warn" : "info",
        source: "system",
        text: `[Map: ${p.provider}] ${p.message} (${p.commit.slice(0, 8)})`,
      };
    }

    default:
      return null;
  }
}

function createEmptyProjectTelemetry(): ProjectTelemetry {
  return {
    lines: [],
    queue: [],
    paused: false,
    counters: {
      info: 0,
      warn: 0,
      error: 0,
      success: 0,
    },
  };
}

export const useTelemetryStore = create<TelemetryState>((set) => ({
  byProject: {},
  filters: {
    levels: [],
    sources: [],
    text: "",
  },

  setFilters: (newFilters): void => {
    set((state) => ({
      filters: {
        ...state.filters,
        ...newFilters,
      },
    }));
  },

  setPaused: (projectId: string, paused: boolean): void => {
    set((state) => {
      const proj = state.byProject[projectId] ?? createEmptyProjectTelemetry();
      if (proj.paused === paused) {
        return state;
      }

      if (!paused && proj.queue.length > 0) {
        // Resume: flush queue into active lines, keeping at most MAX_LINES
        const combined = [...proj.lines, ...proj.queue];
        const flushedLines =
          combined.length > MAX_LINES
            ? combined.slice(combined.length - MAX_LINES)
            : combined;
        return {
          byProject: {
            ...state.byProject,
            [projectId]: {
              ...proj,
              paused: false,
              lines: flushedLines,
              queue: [],
            },
          },
        };
      }

      return {
        byProject: {
          ...state.byProject,
          [projectId]: {
            ...proj,
            paused,
          },
        },
      };
    });
  },

  clear: (projectId: string): void => {
    set((state) => ({
      byProject: {
        ...state.byProject,
        [projectId]: createEmptyProjectTelemetry(),
      },
    }));
  },

  applyEvent: (event: StreamEvent): void => {
    const pid = event.project_id ?? "global";
    const lineData = formatEventToLine(event);
    if (!lineData) {
      return;
    }

    const newLine: TelemetryLine = {
      ...lineData,
      id: nextLineId++,
    };

    set((state) => {
      const proj = state.byProject[pid] ?? createEmptyProjectTelemetry();
      const updatedCounters = {
        ...proj.counters,
        [newLine.level]: proj.counters[newLine.level] + 1,
      };

      if (proj.paused) {
        const updatedQueue = [...proj.queue, newLine];
        const trimmedQueue =
          updatedQueue.length > MAX_LINES
            ? updatedQueue.slice(updatedQueue.length - MAX_LINES)
            : updatedQueue;
        return {
          byProject: {
            ...state.byProject,
            [pid]: {
              ...proj,
              queue: trimmedQueue,
              counters: updatedCounters,
            },
          },
        };
      }

      const updatedLines = [...proj.lines, newLine];
      const trimmedLines =
        updatedLines.length > MAX_LINES
          ? updatedLines.slice(updatedLines.length - MAX_LINES)
          : updatedLines;

      return {
        byProject: {
          ...state.byProject,
          [pid]: {
            ...proj,
            lines: trimmedLines,
            counters: updatedCounters,
          },
        },
      };
    });
  },
}));

export const telemetryStore = useTelemetryStore;

// ============================================================================
// Selectors
// ============================================================================

export function selectFiltered(
  state: TelemetryState,
  projectId: string | null,
): TelemetryLine[] {
  if (!projectId) {
    return [];
  }
  const proj = state.byProject[projectId];
  if (!proj) {
    return [];
  }

  const { levels, sources, text } = state.filters;
  const filterText = text.trim().toLowerCase();

  return proj.lines.filter((line) => {
    if (levels.length > 0 && !levels.includes(line.level)) {
      return false;
    }
    if (sources.length > 0 && !sources.includes(line.source)) {
      return false;
    }
    if (filterText.length > 0 && !line.text.toLowerCase().includes(filterText)) {
      return false;
    }
    return true;
  });
}
