/**
 * Zustand store managing per-project run state, module snapshots, and attempts.
 */

import { create } from "zustand";

import { projects as projectsApi } from "../api/endpoints";
import type {
  AttemptStartedPayload,
  DecisionRequiredPayload,
  ModuleStatusChangedPayload,
  RunStateChangedPayload,
  StreamEvent,
  VerificationFinishedPayload,
} from "../api/events";
import type { AttemptView, ModuleRow, TaskStageEvent } from "../api/types";
import { useChatsStore } from "./chats";

export interface RunSnapshot {
  runState: string;
  runVersion: number;
  currentModuleId: string | null;
  autoPilot: boolean;
  pause: Record<string, unknown> | null;
  modules: ModuleRow[];
  attempts: Record<string, AttemptView[]>;
  lastEventSeq: number;
  pendingDecisions: DecisionRequiredPayload[];
}

export interface RunState {
  byProject: Record<string, RunSnapshot>;
  loading: boolean;
  error: string | null;
  loadState: (projectId: string) => Promise<void>;
  applyEvent: (event: StreamEvent) => void;
  setAutoPilotOptimistic: (projectId: string, enabled: boolean) => void;
}

export function createEmptySnapshot(): RunSnapshot {
  return {
    runState: "IDLE",
    runVersion: 0,
    currentModuleId: null,
    autoPilot: false,
    pause: null,
    modules: [],
    attempts: {},
    lastEventSeq: 0,
    pendingDecisions: [],
  };
}

export const useRunStore = create<RunState>((set) => ({
  byProject: {},
  loading: false,
  error: null,

  loadState: async (projectId: string): Promise<void> => {
    set({ loading: true, error: null });
    try {
      const stateRes = await projectsApi.state(projectId);
      set((state) => {
        const existing = state.byProject[projectId];
        const snapshot: RunSnapshot = {
          runState: stateRes.run_state,
          runVersion: stateRes.run_version,
          currentModuleId: stateRes.current_module_id,
          autoPilot: stateRes.auto_pilot,
          pause: stateRes.pause,
          modules: stateRes.modules,
          attempts: existing?.attempts ?? {},
          lastEventSeq: stateRes.last_event_seq,
          pendingDecisions: existing?.pendingDecisions ?? [],
        };
        return {
          byProject: {
            ...state.byProject,
            [projectId]: snapshot,
          },
          loading: false,
          error: null,
        };
      });
    } catch (err: unknown) {
      set({
        loading: false,
        error:
          err instanceof Error
            ? err.message
            : "Failed to load project run state",
      });
    }
  },

  applyEvent: (event: StreamEvent): void => {
    const pid = event.project_id;
    if (!pid) return;

    set((state) => {
      const existing = state.byProject[pid] ?? createEmptySnapshot();
      let updated: RunSnapshot = existing;

      switch (event.type) {
        case "run_state_changed": {
          const payload = event.payload as RunStateChangedPayload;
          if (payload.version <= existing.runVersion) {
            // Ignore stale or duplicate event versions
            return state;
          }
          updated = {
            ...existing,
            runState: payload.to,
            runVersion: payload.version,
            lastEventSeq: event.event_seq,
          };
          break;
        }

        case "module_status_changed": {
          const payload = event.payload as ModuleStatusChangedPayload;
          const modIdx = existing.modules.findIndex(
            (m) => m.id === payload.module_id,
          );
          let newModules: ModuleRow[];
          if (modIdx >= 0) {
            newModules = existing.modules.map((m, idx) =>
              idx === modIdx
                ? {
                    ...m,
                    status: payload.status,
                    order_index: payload.order_index,
                    code_attempts: payload.code_attempts,
                  }
                : m,
            );
          } else {
            newModules = [
              ...existing.modules,
              {
                id: payload.module_id,
                order_index: payload.order_index,
                title: payload.module_id,
                status: payload.status,
                code_attempts: payload.code_attempts,
                kind: "CODE",
              },
            ];
          }
          updated = {
            ...existing,
            modules: newModules,
            lastEventSeq: event.event_seq,
          };
          break;
        }

        case "attempt_started": {
          const payload = event.payload as AttemptStartedPayload;
          const list = existing.attempts[payload.module_id] ?? [];
          const newAttempt: AttemptView = {
            id: `att-${payload.module_id}-${payload.attempt_number}`,
            module_id: payload.module_id,
            number: payload.attempt_number,
            ladder_level: payload.ladder_level,
            passed: null,
            failure_class: null,
            failure_fingerprint: null,
            created_at: event.timestamp,
            finished_at: null,
          };
          updated = {
            ...existing,
            currentModuleId: payload.module_id,
            attempts: {
              ...existing.attempts,
              [payload.module_id]: [...list, newAttempt],
            },
            lastEventSeq: event.event_seq,
          };
          break;
        }

        case "verification_finished": {
          const payload = event.payload as VerificationFinishedPayload;
          const allAttempts = { ...existing.attempts };
          for (const [mid, list] of Object.entries(allAttempts)) {
            const matchIdx = list.findIndex(
              (a) => a.id === payload.attempt_id,
            );
            if (matchIdx >= 0) {
              allAttempts[mid] = list.map((a, idx) =>
                idx === matchIdx
                  ? {
                      ...a,
                      passed: payload.passed,
                      failure_fingerprint: payload.fingerprint,
                      finished_at: event.timestamp,
                    }
                  : a,
              );
            }
          }
          updated = {
            ...existing,
            attempts: allAttempts,
            lastEventSeq: event.event_seq,
          };
          break;
        }

        case "decision_required": {
          const payload = event.payload as DecisionRequiredPayload;
          updated = {
            ...existing,
            pendingDecisions: [...existing.pendingDecisions, payload],
            lastEventSeq: event.event_seq,
          };
          break;
        }

        case "halt_report_ready": {
          updated = {
            ...existing,
            lastEventSeq: event.event_seq,
          };
          break;
        }

        case "chat_task_stage": {
          const p = event.payload as Record<string, unknown>;
          const stageVal = typeof p.stage === "string" ? p.stage : "verifying";
          const ev: TaskStageEvent = {
            stage: stageVal as TaskStageEvent["stage"],
            attempt: typeof p.attempt === "number" ? p.attempt : 1,
            max_attempts: typeof p.max_attempts === "number" ? p.max_attempts : 3,
            message: typeof p.message === "string" ? p.message : stageVal,
            detail:
              typeof p.detail === "object" && p.detail !== null
                ? (p.detail as Record<string, unknown>)
                : {},
          };
          useChatsStore.getState().setTaskStage(pid, stageVal === "completed" || stageVal === "halted" ? null : ev);
          updated = { ...existing, lastEventSeq: event.event_seq };
          break;
        }

        default: {
          return state;
        }
      }

      return {
        ...state,
        byProject: {
          ...state.byProject,
          [pid]: updated,
        },
      };
    });
  },

  setAutoPilotOptimistic: (projectId: string, enabled: boolean): void => {
    set((state) => {
      const existing = state.byProject[projectId] ?? createEmptySnapshot();
      return {
        ...state,
        byProject: {
          ...state.byProject,
          [projectId]: {
            ...existing,
            autoPilot: enabled,
          },
        },
      };
    });
  },
}));

export const runStore = useRunStore;

// ============================================================================
// Selectors
// ============================================================================

export function selectActiveRun(
  state: RunState,
  activeProjectId: string | null,
): RunSnapshot | null {
  if (!activeProjectId) {
    return null;
  }
  return state.byProject[activeProjectId] ?? null;
}

export type BadgeTone = "neutral" | "info" | "success" | "warning" | "danger";

const RETRY_STATES = new Set([
  "PREPARING",
  "DISPATCHED",
  "WORKING",
  "VERIFYING",
  "DIAGNOSING",
]);

const STATE_BADGES: Record<string, { label: string; tone: BadgeTone }> = {
  IDLE: { label: "Idle", tone: "neutral" },
  INCEPTION: { label: "Inception", tone: "info" },
  AWAITING_DECISION: { label: "Awaiting decision", tone: "warning" },
  PREPARING: { label: "Preparing", tone: "info" },
  DISPATCHED: { label: "Dispatched", tone: "info" },
  WORKING: { label: "Waiting for worker", tone: "info" },
  VERIFYING: { label: "Verifying", tone: "info" },
  DIAGNOSING: { label: "Diagnosing", tone: "info" },
  AWAITING_APPROVAL: { label: "Awaiting approval", tone: "warning" },
  PAUSED: { label: "Paused", tone: "warning" },
  BLOCKED_INFRA: { label: "Blocked (infra)", tone: "danger" },
  HALTED_MAX_ATTEMPTS: { label: "Halted 5/5", tone: "danger" },
  HALTED_STALLED: { label: "Halted (stalled)", tone: "danger" },
  HALTED_POLICY: { label: "Halted (policy)", tone: "danger" },
  COMPLETED: { label: "Completed", tone: "success" },
  ABORTED: { label: "Aborted", tone: "danger" },
};

export function selectBadge(run: RunSnapshot | null | undefined): {
  label: string;
  tone: BadgeTone;
} {
  if (!run) {
    return { label: "Idle", tone: "neutral" };
  }

  // Rule: while a module is in a fix cycle the label is Retry <n>/5 (from code_attempts)
  // for states PREPARING/DISPATCHED/WORKING/VERIFYING/DIAGNOSING when code_attempts > 0.
  if (RETRY_STATES.has(run.runState) && run.currentModuleId) {
    const currentModule = run.modules.find(
      (m) => m.id === run.currentModuleId,
    );
    if (currentModule && currentModule.code_attempts > 0) {
      return {
        label: `Retry ${currentModule.code_attempts}/5`,
        tone: "warning",
      };
    }
  }

  return (
    STATE_BADGES[run.runState] ?? {
      label: run.runState,
      tone: "neutral",
    }
  );
}
