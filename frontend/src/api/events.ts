/**
 * WebSocket streaming event envelope and per-type payload models matching docs/ws-events.md.
 */

// ============================================================================
// Event Types
// ============================================================================

export const EVENT_TYPES = [
  "run_state_changed",
  "module_status_changed",
  "attempt_started",
  "preflight_result",
  "map_status",
  "worker_output",
  "gate_started",
  "gate_finished",
  "finding",
  "verification_finished",
  "decision_required",
  "proposal_created",
  "halt_report_ready",
  "cost_update",
  "notification",
  "command",
  "runner_error",
  "project_created",
  "project_updated",
  "slice_applied",
  "telemetry_updated",
  "chat_task_stage",
] as const;

export type EventType = (typeof EVENT_TYPES)[number];

export function isEventType(value: unknown): value is EventType {
  return (
    typeof value === "string" &&
    (EVENT_TYPES as readonly string[]).includes(value)
  );
}

// ============================================================================
// Canonical Envelope
// ============================================================================

export interface StreamEvent<T = unknown> {
  seq: number;
  event_seq: number;
  project_id: string | null;
  type: EventType;
  timestamp: string;
  payload: T;
}

// ============================================================================
// Payload Interfaces
// ============================================================================

export interface RunStateChangedPayload {
  from: string;
  to: string;
  reason: string;
  version: number;
}

export interface ModuleStatusChangedPayload {
  module_id: string;
  order_index: number;
  status: string;
  code_attempts: number;
}

export interface AttemptStartedPayload {
  module_id: string;
  attempt_number: number;
  ladder_level: number;
  adapter?: string | null;
}

export interface PreflightResultPayload {
  module_id: string;
  passed: boolean;
  findings_count: number;
  advisory_notes?: string[];
}

export interface MapStatusPayload {
  provider: string;
  degraded: boolean;
  commit: string;
  message: string;
}

export interface WorkerOutputPayload {
  module_id: string;
  attempt_number: number;
  text: string;
}

export interface GateStartedPayload {
  gate: string;
}

export interface GateFinishedPayload {
  gate: string;
  status: string;
  findings_count: number;
  duration_ms: number;
}

export interface FindingPayload {
  gate: string;
  severity: string;
  rule_id: string;
  file?: string | null;
  line?: number | null;
  message: string;
}

export interface VerificationFinishedPayload {
  attempt_id: string;
  passed: boolean;
  fingerprint: string;
  degraded_gates?: string[];
}

export interface DecisionRequiredPayload {
  kind: string;
  ref_id?: string | null;
  summary?: string;
}

export interface ProposalCreatedPayload {
  proposal_id: string;
  kind: string;
  text: string;
}

export interface HaltReportReadyPayload {
  module_id: string;
  path: string;
}

export interface CostUpdatePayload {
  provider: string;
  model: string;
  tokens_in: number;
  tokens_out: number;
  estimated_cost_usd: number;
  spent_today_usd: number;
  budget_usd?: number | null;
}

export interface NotificationPayload {
  kind: string;
  title: string;
  body: string;
}

export interface CommandPayload {
  name: string;
  actor: string;
  args?: Record<string, unknown>;
}

export interface RunnerErrorPayload {
  detail: string;
}

export interface ProjectCreatedPayload {
  project_id: string;
  name: string;
  repo_path: string;
  base_branch: string;
}

export interface ProjectUpdatedPayload {
  project_id: string;
  auto_pilot: boolean;
  current_module_id?: string | null;
}

export interface SliceAppliedPayload {
  module_id: string;
  child_module_ids?: string[];
  reason: string;
}

export interface TelemetryUpdatedPayload {
  module_id: string;
  attempt_number: number;
  tokens_in: number;
  tokens_out: number;
}

// ============================================================================
// Payload Guards
// ============================================================================

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isStringArray(value: unknown): value is string[] {
  return (
    Array.isArray(value) && value.every((item) => typeof item === "string")
  );
}

export const PAYLOAD_GUARDS: Record<EventType, (v: unknown) => boolean> = {
  run_state_changed: (v: unknown): v is RunStateChangedPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["from"] === "string" &&
      typeof v["to"] === "string" &&
      typeof v["reason"] === "string" &&
      typeof v["version"] === "number"
    );
  },

  module_status_changed: (v: unknown): v is ModuleStatusChangedPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["module_id"] === "string" &&
      typeof v["order_index"] === "number" &&
      typeof v["status"] === "string" &&
      typeof v["code_attempts"] === "number"
    );
  },

  attempt_started: (v: unknown): v is AttemptStartedPayload => {
    if (!isRecord(v)) return false;
    const adapter = v["adapter"];
    const validAdapter =
      adapter === undefined || adapter === null || typeof adapter === "string";
    return (
      typeof v["module_id"] === "string" &&
      typeof v["attempt_number"] === "number" &&
      typeof v["ladder_level"] === "number" &&
      validAdapter
    );
  },

  preflight_result: (v: unknown): v is PreflightResultPayload => {
    if (!isRecord(v)) return false;
    const notes = v["advisory_notes"];
    const validNotes = notes === undefined || isStringArray(notes);
    return (
      typeof v["module_id"] === "string" &&
      typeof v["passed"] === "boolean" &&
      typeof v["findings_count"] === "number" &&
      validNotes
    );
  },

  map_status: (v: unknown): v is MapStatusPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["provider"] === "string" &&
      typeof v["degraded"] === "boolean" &&
      typeof v["commit"] === "string" &&
      typeof v["message"] === "string"
    );
  },

  worker_output: (v: unknown): v is WorkerOutputPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["module_id"] === "string" &&
      typeof v["attempt_number"] === "number" &&
      typeof v["text"] === "string"
    );
  },

  gate_started: (v: unknown): v is GateStartedPayload => {
    if (!isRecord(v)) return false;
    return typeof v["gate"] === "string";
  },

  gate_finished: (v: unknown): v is GateFinishedPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["gate"] === "string" &&
      typeof v["status"] === "string" &&
      typeof v["findings_count"] === "number" &&
      typeof v["duration_ms"] === "number"
    );
  },

  finding: (v: unknown): v is FindingPayload => {
    if (!isRecord(v)) return false;
    const file = v["file"];
    const line = v["line"];
    const validFile =
      file === undefined || file === null || typeof file === "string";
    const validLine =
      line === undefined || line === null || typeof line === "number";
    return (
      typeof v["gate"] === "string" &&
      typeof v["severity"] === "string" &&
      typeof v["rule_id"] === "string" &&
      typeof v["message"] === "string" &&
      validFile &&
      validLine
    );
  },

  verification_finished: (v: unknown): v is VerificationFinishedPayload => {
    if (!isRecord(v)) return false;
    const degraded = v["degraded_gates"];
    const validDegraded = degraded === undefined || isStringArray(degraded);
    return (
      typeof v["attempt_id"] === "string" &&
      typeof v["passed"] === "boolean" &&
      typeof v["fingerprint"] === "string" &&
      validDegraded
    );
  },

  decision_required: (v: unknown): v is DecisionRequiredPayload => {
    if (!isRecord(v)) return false;
    const refId = v["ref_id"];
    const summary = v["summary"];
    const validRef =
      refId === undefined || refId === null || typeof refId === "string";
    const validSummary = summary === undefined || typeof summary === "string";
    return typeof v["kind"] === "string" && validRef && validSummary;
  },

  proposal_created: (v: unknown): v is ProposalCreatedPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["proposal_id"] === "string" &&
      typeof v["kind"] === "string" &&
      typeof v["text"] === "string"
    );
  },

  halt_report_ready: (v: unknown): v is HaltReportReadyPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["module_id"] === "string" && typeof v["path"] === "string"
    );
  },

  cost_update: (v: unknown): v is CostUpdatePayload => {
    if (!isRecord(v)) return false;
    const budget = v["budget_usd"];
    const validBudget =
      budget === undefined || budget === null || typeof budget === "number";
    return (
      typeof v["provider"] === "string" &&
      typeof v["model"] === "string" &&
      typeof v["tokens_in"] === "number" &&
      typeof v["tokens_out"] === "number" &&
      typeof v["estimated_cost_usd"] === "number" &&
      typeof v["spent_today_usd"] === "number" &&
      validBudget
    );
  },

  notification: (v: unknown): v is NotificationPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["kind"] === "string" &&
      typeof v["title"] === "string" &&
      typeof v["body"] === "string"
    );
  },

  command: (v: unknown): v is CommandPayload => {
    if (!isRecord(v)) return false;
    const args = v["args"];
    const validArgs = args === undefined || isRecord(args);
    return (
      typeof v["name"] === "string" &&
      typeof v["actor"] === "string" &&
      validArgs
    );
  },

  runner_error: (v: unknown): v is RunnerErrorPayload => {
    if (!isRecord(v)) return false;
    return typeof v["detail"] === "string";
  },

  project_created: (v: unknown): v is ProjectCreatedPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["project_id"] === "string" &&
      typeof v["name"] === "string" &&
      typeof v["repo_path"] === "string" &&
      typeof v["base_branch"] === "string"
    );
  },

  project_updated: (v: unknown): v is ProjectUpdatedPayload => {
    if (!isRecord(v)) return false;
    const currentMid = v["current_module_id"];
    const validMid =
      currentMid === undefined ||
      currentMid === null ||
      typeof currentMid === "string";
    return (
      typeof v["project_id"] === "string" &&
      typeof v["auto_pilot"] === "boolean" &&
      validMid
    );
  },

  slice_applied: (v: unknown): v is SliceAppliedPayload => {
    if (!isRecord(v)) return false;
    const children = v["child_module_ids"];
    const validChildren = children === undefined || isStringArray(children);
    return (
      typeof v["module_id"] === "string" &&
      typeof v["reason"] === "string" &&
      validChildren
    );
  },

  telemetry_updated: (v: unknown): v is TelemetryUpdatedPayload => {
    if (!isRecord(v)) return false;
    return (
      typeof v["module_id"] === "string" &&
      typeof v["attempt_number"] === "number" &&
      typeof v["tokens_in"] === "number" &&
      typeof v["tokens_out"] === "number"
    );
  },

  chat_task_stage: (v: unknown): boolean => {
    if (!isRecord(v)) return false;
    return typeof v["stage"] === "string" && typeof v["message"] === "string";
  },
};

// ============================================================================
// Envelope Parser
// ============================================================================

export function parseEnvelope(raw: string): StreamEvent | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isRecord(parsed)) {
      return null;
    }

    const seq = parsed["seq"];
    const eventSeq = parsed["event_seq"];
    const projectId = parsed["project_id"];
    const type = parsed["type"];
    const timestamp = parsed["timestamp"];
    const payload = parsed["payload"];

    if (typeof seq !== "number" || typeof eventSeq !== "number") {
      return null;
    }
    if (projectId !== null && typeof projectId !== "string") {
      return null;
    }
    if (typeof type !== "string" || !isEventType(type)) {
      return null;
    }
    if (typeof timestamp !== "string") {
      return null;
    }
    if (payload === undefined || payload === null) {
      return null;
    }

    const guard = PAYLOAD_GUARDS[type];
    if (!guard(payload)) {
      return null;
    }

    return {
      seq,
      event_seq: eventSeq,
      project_id: projectId,
      type,
      timestamp,
      payload,
    };
  } catch {
    return null;
  }
}
