# WebSocket Event Protocol and REST API Directory

This document defines the Gladron Core event streaming envelope,
event sequence tracking, resynchronization rules, JSON schemas and example
payloads for all 22 system event types, followed by the complete REST endpoint directory.

---

## 1. Event Envelope Specification

All events emitted via the WebSocket stream (`/ws/stream`) and recorded in the event
ledger adhere to the canonical envelope defined in `docs/INTERFACES.md §1`:

```json
{
  "seq": 142,
  "event_seq": 88,
  "project_id": "018f9c1b7d5e7145b4c9e830f5a6b7c8",
  "type": "run_state_changed",
  "timestamp": "2026-11-07T20:30:00.000000Z",
  "payload": {
    "from": "IDLE",
    "to": "PREPARING",
    "reason": "user start command",
    "version": 1
  }
}
```

### Envelope Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `seq` | `integer` | Monotonic global sequence number on the in-memory event bus. Increases across all projects. |
| `event_seq` | `integer` | Persistent per-project sequence number assigned by the database event ledger. 0 for global events. |
| `project_id` | `string \| null` | UUID hex of the project, or null for global events. |
| `type` | `string` | Discriminator matching one of the 22 registered event type identifiers. |
| `timestamp` | `string` | ISO-8601 UTC timestamp ending in `Z`. |
| `payload` | `object` | Typed event payload matching the specific event schema. |

---

## 2. Sequence Counters and Client Resynchronization Rules

### Dual Sequence Architecture
- **`seq` (Global Bus Sequence)**: Managed by `EventBus` ring buffer (capacity 1,000 items). Passed as query parameter `?last_seq=<n>` when connecting to stream real-time updates.
- **`event_seq` (Per-Project Ledger Sequence)**: Persisted in SQLite `events.seq` with a strict `UNIQUE(project_id, seq)` constraint. Guarantees gapless auditability of project state changes.

### Resynchronization Flow
1. **Reconnection with Backlog**: When connecting to `/ws/stream?ticket=<ticket>&last_seq=<n>`, the server replays all cached events where `item.seq > last_seq` before streaming new live events.
2. **Buffer Overrun / Gap Detection**: If a client receives an event where `seq > expected_seq + 1` or if the client was disconnected longer than the ring buffer window, the client enters resync mode:
   - Query `GET /api/projects/{pid}/state` to fetch authoritative `run_state`, `run_version`, and `last_event_seq`.
   - Query `GET /api/projects/{pid}/events?since_seq=<last>&limit=500` iteratively until caught up.
   - Re-establish WebSocket connection with the newest global `seq` received.

---

## 3. Registered Event Payloads (22 Types)

### `run_state_changed`

*Payload for run_state_changed event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `from` | `string` | Yes | - |
| `to` | `string` | Yes | - |
| `reason` | `string` | Yes | - |
| `version` | `integer` | Yes | - |

**Example Payload:**
```json
{
  "from": "IDLE",
  "reason": "user triggered start command",
  "to": "PREPARING",
  "version": 1
}
```

### `module_status_changed`

*Payload for module_status_changed event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `module_id` | `string` | Yes | - |
| `order_index` | `integer` | Yes | - |
| `status` | `string` | Yes | - |
| `code_attempts` | `integer` | Yes | - |

**Example Payload:**
```json
{
  "code_attempts": 1,
  "module_id": "mod-001",
  "order_index": 1,
  "status": "IN_PROGRESS"
}
```

### `attempt_started`

*Payload for attempt_started event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `module_id` | `string` | Yes | - |
| `attempt_number` | `integer` | Yes | - |
| `ladder_level` | `integer` | Yes | - |
| `adapter` | `any` | No | - |

**Example Payload:**
```json
{
  "adapter": "claude-code",
  "attempt_number": 1,
  "ladder_level": 1,
  "module_id": "mod-001"
}
```

### `preflight_result`

*Payload for preflight_result event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `module_id` | `string` | Yes | - |
| `passed` | `boolean` | Yes | - |
| `findings_count` | `integer` | Yes | - |
| `advisory_notes` | `array` | No | - |

**Example Payload:**
```json
{
  "advisory_notes": [
    "all required dependencies verified"
  ],
  "findings_count": 0,
  "module_id": "mod-001",
  "passed": true
}
```

### `map_status`

*Payload for map_status event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `provider` | `string` | Yes | - |
| `degraded` | `boolean` | Yes | - |
| `commit` | `string` | Yes | - |
| `message` | `string` | Yes | - |

**Example Payload:**
```json
{
  "commit": "7a8b9c0d",
  "degraded": false,
  "message": "code map index synchronized with HEAD",
  "provider": "graphify"
}
```

### `worker_output`

*Payload for worker_output event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `module_id` | `string` | Yes | - |
| `attempt_number` | `integer` | Yes | - |
| `text` | `string` | Yes | - |

**Example Payload:**
```json
{
  "attempt_number": 1,
  "module_id": "mod-001",
  "text": "Created service endpoint and verified authentication token checks."
}
```

### `gate_started`

*Payload for gate_started event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `gate` | `string` | Yes | - |

**Example Payload:**
```json
{
  "gate": "G0"
}
```

### `gate_finished`

*Payload for gate_finished event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `gate` | `string` | Yes | - |
| `status` | `string` | Yes | - |
| `findings_count` | `integer` | Yes | - |
| `duration_ms` | `integer` | Yes | - |

**Example Payload:**
```json
{
  "duration_ms": 145,
  "findings_count": 0,
  "gate": "G0",
  "status": "PASSED"
}
```

### `finding`

*Payload for finding event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `gate` | `string` | Yes | - |
| `severity` | `string` | Yes | - |
| `rule_id` | `string` | Yes | - |
| `file` | `any` | No | - |
| `line` | `any` | No | - |
| `message` | `string` | Yes | - |

**Example Payload:**
```json
{
  "file": "backend/app/auth.py",
  "gate": "G2",
  "line": 42,
  "message": "TODO comment detected in production code",
  "rule_id": "F2_NO_STUBS",
  "severity": "HIGH"
}
```

### `verification_finished`

*Payload for verification_finished event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `attempt_id` | `string` | Yes | - |
| `passed` | `boolean` | Yes | - |
| `fingerprint` | `string` | Yes | - |
| `degraded_gates` | `array` | No | - |

**Example Payload:**
```json
{
  "attempt_id": "att-001",
  "degraded_gates": [],
  "fingerprint": "9f8e7d6c",
  "passed": true
}
```

### `decision_required`

*Payload for decision_required event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `kind` | `string` | Yes | - |
| `ref_id` | `any` | No | - |
| `summary` | `string` | No | - |

**Example Payload:**
```json
{
  "kind": "arr",
  "ref_id": "arr-001",
  "summary": "Architecture review required before proceeding with schema changes"
}
```

### `proposal_created`

*Payload for proposal_created event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `proposal_id` | `string` | Yes | - |
| `kind` | `string` | Yes | - |
| `text` | `string` | Yes | - |

**Example Payload:**
```json
{
  "kind": "rule_update",
  "proposal_id": "prop-001",
  "text": "Enforce explicit encoding='utf-8' on all file I/O operations."
}
```

### `halt_report_ready`

*Payload for halt_report_ready event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `module_id` | `string` | Yes | - |
| `path` | `string` | Yes | - |

**Example Payload:**
```json
{
  "module_id": "mod-001",
  "path": ".gladron_brain/halt-reports/mod-001-halt.md"
}
```

### `cost_update`

*Payload for cost_update event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `provider` | `string` | Yes | - |
| `model` | `string` | Yes | - |
| `tokens_in` | `integer` | Yes | - |
| `tokens_out` | `integer` | Yes | - |
| `estimated_cost_usd` | `number` | Yes | - |
| `spent_today_usd` | `number` | Yes | - |
| `budget_usd` | `any` | No | - |

**Example Payload:**
```json
{
  "budget_usd": 10.0,
  "estimated_cost_usd": 0.015,
  "model": "claude-3-5-sonnet",
  "provider": "anthropic",
  "spent_today_usd": 1.25,
  "tokens_in": 1500,
  "tokens_out": 400
}
```

### `notification`

*Payload for notification event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `kind` | `string` | Yes | - |
| `title` | `string` | Yes | - |
| `body` | `string` | Yes | - |

**Example Payload:**
```json
{
  "body": "80% of daily budget consumed.",
  "kind": "warning",
  "title": "Quota Warning"
}
```

### `command`

*Payload for command event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `name` | `string` | Yes | - |
| `actor` | `string` | Yes | - |
| `args` | `object` | No | - |

**Example Payload:**
```json
{
  "actor": "local-user",
  "args": {},
  "name": "start"
}
```

### `runner_error`

*Payload for runner_error event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `detail` | `string` | Yes | - |

**Example Payload:**
```json
{
  "detail": "Worker execution timed out after 300 seconds."
}
```

### `project_created`

*Payload for project_created event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `project_id` | `string` | Yes | - |
| `name` | `string` | Yes | - |
| `repo_path` | `string` | Yes | - |
| `base_branch` | `string` | Yes | - |

**Example Payload:**
```json
{
  "base_branch": "main",
  "name": "Gladron Core",
  "project_id": "proj-001",
  "repo_path": "C:/gladron_core"
}
```

### `project_updated`

*Payload for project_updated event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `project_id` | `string` | Yes | - |
| `auto_pilot` | `boolean` | Yes | - |
| `current_module_id` | `any` | No | - |

**Example Payload:**
```json
{
  "auto_pilot": true,
  "current_module_id": "mod-001",
  "project_id": "proj-001"
}
```

### `slice_applied`

*Payload for slice_applied event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `module_id` | `string` | Yes | - |
| `child_module_ids` | `array` | No | - |
| `reason` | `string` | Yes | - |

**Example Payload:**
```json
{
  "child_module_ids": [
    "mod-001-a",
    "mod-001-b"
  ],
  "module_id": "mod-001",
  "reason": "Module diff exceeded 300 lines; sliced into 2 sub-modules."
}
```

### `telemetry_updated`

*Payload for telemetry_updated event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `module_id` | `string` | Yes | - |
| `attempt_number` | `integer` | Yes | - |
| `tokens_in` | `integer` | Yes | - |
| `tokens_out` | `integer` | Yes | - |

**Example Payload:**
```json
{
  "attempt_number": 1,
  "module_id": "mod-001",
  "tokens_in": 1200,
  "tokens_out": 350
}
```

### `chat_task_stage`

*Payload for chat_task_stage event.*

**Schema Fields:**

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `chat_id` | `string` | Yes | - |
| `stage` | `string` | Yes | - |
| `attempt` | `integer` | No | - |
| `max_attempts` | `integer` | No | - |
| `message` | `string` | Yes | - |
| `detail` | `object` | No | - |

**Example Payload:**
```json
{
  "attempt": 1,
  "chat_id": "chat-001",
  "detail": {},
  "max_attempts": 3,
  "message": "Planning task execution",
  "stage": "planning"
}
```

---

## 4. REST Endpoint Directory

All HTTP endpoints are prefixed with `/api/`. Authentication headers:
- Bearer Token: `Authorization: Bearer <token>`
- HMAC Header: `X-Gladron-Signature-256: <sha256-hex>`

### Area: Builder

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `POST` | `/api/builder/confirm-rules` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/builder/handoff` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/builder/init` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/builder/pacing` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/builder/queue/load-path` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/builder/queue/parse` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/builder/reset` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/builder/run` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/builder/state` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/builder/stop` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/rules/format-and-save` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/rules/overview` | Bearer Token (Authorization: Bearer <token>) |
### Area: Chats

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/projects/{pid}/chats` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/chats` | Bearer Token (Authorization: Bearer <token>) |
| `DELETE` | `/api/projects/{pid}/chats/{chat_id}` | Bearer Token (Authorization: Bearer <token>) |
| `PATCH` | `/api/projects/{pid}/chats/{chat_id}` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/chats/{chat_id}/cancel` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{pid}/chats/{chat_id}/messages` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/chats/{chat_id}/messages` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/chats/{chat_id}/retry-approval` | Bearer Token (Authorization: Bearer <token>) |
### Area: Codemap

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `POST` | `/api/projects/{project_id}/codemap/explain` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/codemap/path` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/codemap/query` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/codemap/refresh` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/codemap/report` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/codemap/status` | Bearer Token (Authorization: Bearer <token>) |
### Area: Control

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/projects` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects` | Bearer Token (Authorization: Bearer <token>) |
| `DELETE` | `/api/projects/{pid}` | Bearer Token (Authorization: Bearer <token>) |
| `PATCH` | `/api/projects/{pid}` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/edit_module_and_retry` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/force_pass` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/manual_fix_continue` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/retry_from_level` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/skip_module` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/time_machine` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/toggle_auto_pilot` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/whisper` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/control/{command}` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/emergency-stop` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{pid}/events` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{pid}/halt-report` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{pid}/modules/{mid}/diff` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/pause` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{pid}/state` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/safety` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/safety` | Bearer Token (Authorization: Bearer <token>) |
### Area: Doctor

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/doctor` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/doctor/` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/doctor/deep-scan/latest` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/doctor/deep-scan/start` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/doctor/deep-scan/{scan_id}` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/doctor/deep-scan/{scan_id}/cancel` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/doctor/deep-scan/{scan_id}/fix-safe` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/doctor/fix` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/doctor/table` | Bearer Token (Authorization: Bearer <token>) |
### Area: Flight-Log

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `POST` | `/api/logs/error-event` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/logs/error-events` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/logs/error-events/clear` | Bearer Token (Authorization: Bearer <token>) |
| `DELETE` | `/api/logs/flight` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/logs/flight` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/logs/flight/report` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/logs/ui` | Bearer Token (Authorization: Bearer <token>) |
### Area: Harness

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `POST` | `/api/projects/{project_id}/harness/apply` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/harness/rollback` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/harness/telemetry` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/harness/update` | Bearer Token (Authorization: Bearer <token>) |
### Area: Llm

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/llm/brands` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/llm/catalog` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/llm/endpoints` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/llm/execution-mode` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/llm/execution-mode` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/llm/models` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/llm/models/refresh` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/llm/test` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/llm/tiers/global` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/llm/tiers/global` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/economics/summary` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/execution-mode` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/execution-mode` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/execution-mode/preflight` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/llm/budget` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/llm/budget` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/llm/privacy` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/llm/privacy` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/llm/routes` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/llm/routes` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/llm/tiers` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/llm/tiers` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/llm/usage` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/profile` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/profile` | Bearer Token (Authorization: Bearer <token>) |
### Area: System

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/health` | None (Public) |
| `GET` | `/api/openapi.json` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/system/preferences` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/system/preferences` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/system/self-update` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/ws-ticket` | Bearer Token (Authorization: Bearer <token>) |
### Area: Techintel

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/techintel/components` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/techintel/lock` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/techintel/maint` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/techintel/profiles` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/techintel/proposals/apply-all` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/techintel/propose` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/techintel/refresh` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/techintel/updates` | Bearer Token (Authorization: Bearer <token>) |
### Area: Vault

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/vault` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/vault/` | Bearer Token (Authorization: Bearer <token>) |
| `DELETE` | `/api/vault/{name}` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/vault/{name}` | Bearer Token (Authorization: Bearer <token>) |
### Area: Verification

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/attempts/{attempt_id}/gates` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/attempts/{attempt_id}/report` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{pid}/modules/{mid}/attempts` | Bearer Token (Authorization: Bearer <token>) |
### Area: Workers

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `POST` | `/api/projects/{project_id}/hooks/install` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/hooks/status` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/hooks/uninstall` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/workers/config` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/workers/config` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/workers/catalog` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/workers/custom-clis` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/workers/custom-clis` | Bearer Token (Authorization: Bearer <token>) |
| `DELETE` | `/api/workers/custom-clis/{tool_id}` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/workers/custom-clis/{tool_id}/test` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/workers/priority` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/workers/priority` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/workers/probe` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/workers/{tool_id}/sync-models` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/workers/{tool_id}/verify` | Bearer Token (Authorization: Bearer <token>) |
### Area: Workspace

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/projects/{pid}/analysis` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/analysis/approve` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{pid}/analysis/report` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{pid}/prepare` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{pid}/prepare/status` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/workspace/inspect` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/workspace/pick-folder` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/workspace/roots` | Bearer Token (Authorization: Bearer <token>) |
### Area: General

| Method | Path | Authentication |
| :--- | :--- | :--- |
| `GET` | `/api/projects/{project_id}/adrs` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/adrs/{adr_key}` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/adrs/{adr_key}/accept` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/adrs/{adr_key}/reject` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/arrs` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/arrs` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/arrs/{arr_id}/approve` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/arrs/{arr_id}/reject` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/autobuild/abort` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/autobuild/pause` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/autobuild/resume` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/autobuild/start` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/autobuild/status` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/brain/audit` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/brain/file` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/brain/health` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/brain/lessons` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/brain/lessons/{lesson_id}/approve` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/brain/lessons/{lesson_id}/reject` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/brain/profile` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/brain/recap` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/brain/rules` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/brain/rules` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/brain/search` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/brain/selftest` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/brain/session-writes` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/brain/tree` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/context` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/corrections` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/decompose` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/inception/answer` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/inception/start` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/inception/status` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/modules/{module_id}/contract-tests` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/modules/{module_id}/contract-tests/generate` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/modules/{module_id}/preview-prompt` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/modules/{module_id}/slice/apply` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/modules/{module_id}/slice/propose` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/plan` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/plan/approve` | Bearer Token (Authorization: Bearer <token>) |
| `PUT` | `/api/projects/{project_id}/plan/modules/{module_id}` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/proposals` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/proposals/propose-archive` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/proposals/{proposal_id}/approve` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/proposals/{proposal_id}/reject` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/projects/{project_id}/slice/apply` | Bearer Token (Authorization: Bearer <token>) |
| `GET` | `/api/projects/{project_id}/telemetry/summary` | Bearer Token (Authorization: Bearer <token>) |
| `POST` | `/api/webhooks/git-event` | HMAC Header (X-Gladron-Signature-256) |
| `WEBSOCKET` | `/ws/stream` | Query Ticket (?ticket=<token>) |

