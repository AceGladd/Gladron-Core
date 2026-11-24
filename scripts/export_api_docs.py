"""Export OpenAPI JSON schema and WebSocket event documentation.

This script constructs the complete Gladron Core FastAPI application with all
routers mounted using minimal service fakes, validates that all registered routes
conform to the mandatory '/api/' or '/ws/' URI prefix, exports 'docs/openapi.json'
with sorted keys and 2-space indentation, and generates 'docs/ws-events.md'
documenting the event envelope, sequence counters, resync rules, compacted JSON
schemas and sample payloads for all 21 event types, and the complete REST endpoint directory.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

# Ensure backend directory is in sys.path
_REPO_ROOT = Path(__file__).resolve().parent.parent
_BACKEND = _REPO_ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from fastapi import FastAPI  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.api.builder import build_builder_router
from app.api.chats import build_chats_router  # noqa: E402
from app.api.codemap import build_codemap_router  # noqa: E402
from app.api.control import build_control_router  # noqa: E402
from app.api.doctor import build_doctor_router  # noqa: E402
from app.api.flight_log import build_flight_log_router  # noqa: E402
from app.api.harness import build_harness_router  # noqa: E402
from app.api.llm import build_llm_router  # noqa: E402
from app.api.memory import build_memory_router  # noqa: E402
from app.api.planning import build_planning_router  # noqa: E402
from app.api.system import build_system_router  # noqa: E402
from app.api.techintel import build_techintel_router  # noqa: E402
from app.api.vault import build_vault_router  # noqa: E402
from app.api.verification import build_verification_router  # noqa: E402
from app.api.workers import build_workers_router  # noqa: E402
from app.api.workspace import build_workspace_router  # noqa: E402
from app.core.auth import TokenAuth  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.core.event_log import EventBus  # noqa: E402
from app.core.event_schema import (  # noqa: E402
    EVENT_MODELS,
    AttemptStarted,
    ChatTaskStage,
    CommandEvent,
    CostUpdate,
    DecisionRequired,
    FindingEvent,
    GateFinished,
    GateStarted,
    HaltReportReady,
    MapStatusEvent,
    ModuleStatusChanged,
    NotificationEvent,
    PreflightResultEvent,
    ProjectCreated,
    ProjectUpdated,
    ProposalCreated,
    RunnerError,
    RunStateChanged,
    SliceApplied,
    TelemetryUpdated,
    VerificationFinished,
    WorkerOutput,
)
from app.git.webhook import build_webhook_router  # noqa: E402
from app.main import create_app  # noqa: E402

SAMPLE_EVENT_PAYLOADS: dict[str, dict[str, Any]] = {
    "run_state_changed": RunStateChanged(
        from_state="IDLE",
        to_state="PREPARING",
        reason="user triggered start command",
        version=1,
    ).model_dump(by_alias=True),
    "module_status_changed": ModuleStatusChanged(
        module_id="mod-001",
        order_index=1,
        status="IN_PROGRESS",
        code_attempts=1,
    ).model_dump(by_alias=True),
    "attempt_started": AttemptStarted(
        module_id="mod-001",
        attempt_number=1,
        ladder_level=1,
        adapter="claude-code",
    ).model_dump(by_alias=True),
    "preflight_result": PreflightResultEvent(
        module_id="mod-001",
        passed=True,
        findings_count=0,
        advisory_notes=["all required dependencies verified"],
    ).model_dump(by_alias=True),
    "map_status": MapStatusEvent(
        provider="graphify",
        degraded=False,
        commit="7a8b9c0d",
        message="code map index synchronized with HEAD",
    ).model_dump(by_alias=True),
    "worker_output": WorkerOutput(
        module_id="mod-001",
        attempt_number=1,
        text="Created service endpoint and verified authentication token checks.",
    ).model_dump(by_alias=True),
    "gate_started": GateStarted(
        gate="G0",
    ).model_dump(by_alias=True),
    "gate_finished": GateFinished(
        gate="G0",
        status="PASSED",
        findings_count=0,
        duration_ms=145,
    ).model_dump(by_alias=True),
    "finding": FindingEvent(
        gate="G2",
        severity="HIGH",
        rule_id="F2_NO_STUBS",
        file="backend/app/auth.py",
        line=42,
        message="TODO comment detected in production code",
    ).model_dump(by_alias=True),
    "verification_finished": VerificationFinished(
        attempt_id="att-001",
        passed=True,
        fingerprint="9f8e7d6c",
        degraded_gates=[],
    ).model_dump(by_alias=True),
    "decision_required": DecisionRequired(
        kind="arr",
        ref_id="arr-001",
        summary="Architecture review required before proceeding with schema changes",
    ).model_dump(by_alias=True),
    "proposal_created": ProposalCreated(
        proposal_id="prop-001",
        kind="rule_update",
        text="Enforce explicit encoding='utf-8' on all file I/O operations.",
    ).model_dump(by_alias=True),
    "halt_report_ready": HaltReportReady(
        module_id="mod-001",
        path=".gladron_brain/halt-reports/mod-001-halt.md",
    ).model_dump(by_alias=True),
    "cost_update": CostUpdate(
        provider="anthropic",
        model="claude-3-5-sonnet",
        tokens_in=1500,
        tokens_out=400,
        estimated_cost_usd=0.015,
        spent_today_usd=1.25,
        budget_usd=10.0,
    ).model_dump(by_alias=True),
    "notification": NotificationEvent(
        kind="warning",
        title="Quota Warning",
        body="80% of daily budget consumed.",
    ).model_dump(by_alias=True),
    "command": CommandEvent(
        name="start",
        actor="local-user",
        args={},
    ).model_dump(by_alias=True),
    "runner_error": RunnerError(
        detail="Worker execution timed out after 300 seconds.",
    ).model_dump(by_alias=True),
    "project_created": ProjectCreated(
        project_id="proj-001",
        name="Gladron Core",
        repo_path="C:/gladron_core",
        base_branch="main",
    ).model_dump(by_alias=True),
    "project_updated": ProjectUpdated(
        project_id="proj-001",
        auto_pilot=True,
        current_module_id="mod-001",
    ).model_dump(by_alias=True),
    "slice_applied": SliceApplied(
        module_id="mod-001",
        child_module_ids=["mod-001-a", "mod-001-b"],
        reason="Module diff exceeded 300 lines; sliced into 2 sub-modules.",
    ).model_dump(by_alias=True),
    "telemetry_updated": TelemetryUpdated(
        module_id="mod-001",
        attempt_number=1,
        tokens_in=1200,
        tokens_out=350,
    ).model_dump(by_alias=True),
    "chat_task_stage": ChatTaskStage(
        chat_id="chat-001",
        stage="planning",
        attempt=1,
        max_attempts=3,
        message="Planning task execution",
        detail={},
    ).model_dump(by_alias=True),
}


def build_full_app() -> FastAPI:
    """Build the complete FastAPI app with all routers mounted using minimal fake services."""
    sf = sessionmaker()
    token = "0" * 32
    auth = TokenAuth(token)
    bus = EventBus()

    routers = [
        build_control_router(
            token_auth=auth,
            commander=MagicMock(),
            session_factory=sf,
            allowed_project_roots=[Path()],
        ),
        build_codemap_router(
            token_auth=auth,
            service=MagicMock(),
            map_manager=MagicMock(),
            session_factory=sf,
        ),
        build_workspace_router(
            token_auth=auth,
            roots=MagicMock(),
            session_factory=sf,
            map_manager=MagicMock(),
            brain_for=MagicMock(),
        ),
        build_chats_router(
            token_auth=auth,
            session_factory=sf,
            router=MagicMock(),
            brain_for=MagicMock(),
        ),
        build_builder_router(
            token_auth=auth,
            dirs=MagicMock(),
            session_factory=sf,
            brain_for=MagicMock(),
            builder_service=MagicMock(),
            llm_router=None,
        ),
        build_harness_router(
            token_auth=auth,
            session_factory=sf,
            router=MagicMock(),
        ),
        build_doctor_router(
            token_auth=auth,
            run_doctor=MagicMock(),
        ),
        build_llm_router(
            token_auth=auth,
            registry=MagicMock(),
            router=MagicMock(),
            providers={},
            session_factory=sf,
        ),
        build_memory_router(
            token_auth=auth,
            brain_for=MagicMock(),
            proposals=MagicMock(),
            adrs=MagicMock(),
            context_builder=MagicMock(),
            session_factory=sf,
            hooks=MagicMock(),
            telemetry=MagicMock(),
        ),
        build_planning_router(
            token_auth=auth,
            pipeline=MagicMock(),
            decomposer=MagicMock(),
            arr=MagicMock(),
            slicer=MagicMock(),
            compiler=MagicMock(),
            contract_tests=MagicMock(),
            session_factory=sf,
            known_dependencies_for=lambda _pid: (),
            autobuild=MagicMock(),
        ),
        build_techintel_router(
            token_auth=auth,
            radar=MagicMock(),
            flow=MagicMock(),
            lock_path_for=lambda _pid: Path("tech-lock.json"),
            session_factory=sf,
        ),
        build_vault_router(token_auth=auth, vault=MagicMock()),
        build_verification_router(token_auth=auth, session_factory=sf),
        build_workers_router(
            token_auth=auth,
            registry=MagicMock(),
            settings_store=lambda: Settings(),
            save_priority=lambda _p: None,
            vault=MagicMock(),
            session_factory=sf,
        ),
        build_webhook_router(
            secret_for=lambda _pid: "webhook-secret",
            on_event=lambda _ev: None,
        ),
        build_flight_log_router(token_auth=auth),
        build_system_router(token_auth=auth, repo_root=_REPO_ROOT),
    ]

    return create_app(
        settings=Settings(),
        token_auth=auth,
        event_bus=bus,
        routers=routers,
    )


def extract_all_routes(app: FastAPI) -> list[tuple[str, str, list[str], str]]:
    """Extract (path, method, tags, auth_type) for all registered endpoints."""
    routes: list[tuple[str, str, list[str], str]] = []

    for route in app.routes:
        sub_routes = getattr(getattr(route, "original_router", None), "routes", [route])
        for sr in sub_routes:
            path: str = getattr(sr, "path", "")
            if not path:
                continue

            if "websocket" in str(type(sr)).lower():
                methods = ["WEBSOCKET"]
            else:
                raw_methods = getattr(sr, "methods", ["GET"])
                methods = sorted(raw_methods)

            tags: list[str] = list(getattr(sr, "tags", []))

            if path == "/api/health":
                auth = "None (Public)"
            elif path.startswith("/ws/"):
                auth = "Query Ticket (?ticket=<token>)"
            elif path.startswith("/api/webhooks/"):
                auth = "HMAC Header (X-Gladron-Signature-256)"
            else:
                auth = "Bearer Token (Authorization: Bearer <token>)"

            routes.extend((path, method, tags, auth) for method in methods)

    routes.sort(key=lambda r: (r[2][0] if r[2] else "z_misc", r[0], r[1]))
    return routes


def verify_route_prefixes(app: FastAPI) -> list[str]:
    """Verify all routes start with '/api/' or '/ws/'. Returns violating paths."""
    all_routes = extract_all_routes(app)
    violations: list[str] = []
    for path, _method, _tags, _auth in all_routes:
        if not (path.startswith("/api/") or path.startswith("/ws/")):
            violations.append(path)
    return violations


def generate_openapi_json(app: FastAPI) -> str:
    """Generate OpenAPI specification JSON formatted with sorted keys and indent 2."""
    spec = app.openapi()
    return json.dumps(spec, indent=2, sort_keys=True) + "\n"


def generate_ws_events_markdown(app: FastAPI) -> str:
    """Generate comprehensive documentation for WebSocket events and REST endpoints."""
    lines: list[str] = []

    lines.append("# WebSocket Event Protocol and REST API Directory")
    lines.append("")
    lines.append("This document defines the Gladron Core event streaming envelope,")
    lines.append("event sequence tracking, resynchronization rules, JSON schemas and example")
    lines.append(
        f"payloads for all {len(EVENT_MODELS)} system event types, followed by the complete REST endpoint directory."
    )
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## 1. Event Envelope Specification")
    lines.append("")
    lines.append("All events emitted via the WebSocket stream (`/ws/stream`) and recorded in the event")
    lines.append("ledger adhere to the canonical envelope defined in `docs/INTERFACES.md §1`:")
    lines.append("")
    lines.append("```json")
    lines.append("{")
    lines.append('  "seq": 142,')
    lines.append('  "event_seq": 88,')
    lines.append('  "project_id": "018f9c1b7d5e7145b4c9e830f5a6b7c8",')
    lines.append('  "type": "run_state_changed",')
    lines.append('  "timestamp": "2026-11-07T20:30:00.000000Z",')
    lines.append('  "payload": {')
    lines.append('    "from": "IDLE",')
    lines.append('    "to": "PREPARING",')
    lines.append('    "reason": "user start command",')
    lines.append('    "version": 1')
    lines.append("  }")
    lines.append("}")
    lines.append("```")
    lines.append("")
    lines.append("### Envelope Fields")
    lines.append("")
    lines.append("| Field | Type | Description |")
    lines.append("| :--- | :--- | :--- |")
    lines.append(
        "| `seq` | `integer` | Monotonic global sequence number on the in-memory event bus. "
        "Increases across all projects. |"
    )
    lines.append(
        "| `event_seq` | `integer` | Persistent per-project sequence number assigned by the database "
        "event ledger. 0 for global events. |"
    )
    lines.append(
        "| `project_id` | `string \\| null` | UUID hex of the project, or null for global events. |"
    )
    lines.append(
        f"| `type` | `string` | Discriminator matching one of the {len(EVENT_MODELS)} registered event type identifiers. |"
    )
    lines.append("| `timestamp` | `string` | ISO-8601 UTC timestamp ending in `Z`. |")
    lines.append("| `payload` | `object` | Typed event payload matching the specific event schema. |")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## 2. Sequence Counters and Client Resynchronization Rules")
    lines.append("")
    lines.append("### Dual Sequence Architecture")
    lines.append(
        "- **`seq` (Global Bus Sequence)**: Managed by `EventBus` ring buffer (capacity 1,000 items). "
        "Passed as query parameter `?last_seq=<n>` when connecting to stream real-time updates."
    )
    lines.append(
        "- **`event_seq` (Per-Project Ledger Sequence)**: Persisted in SQLite `events.seq` with a strict "
        "`UNIQUE(project_id, seq)` constraint. Guarantees gapless auditability of project state changes."
    )
    lines.append("")
    lines.append("### Resynchronization Flow")
    lines.append(
        "1. **Reconnection with Backlog**: When connecting to `/ws/stream?ticket=<ticket>&last_seq=<n>`, "
        "the server replays all cached events where `item.seq > last_seq` before streaming new live events."
    )
    lines.append(
        "2. **Buffer Overrun / Gap Detection**: If a client receives an event where `seq > expected_seq + 1` "
        "or if the client was disconnected longer than the ring buffer window, the client enters resync mode:"
    )
    lines.append(
        "   - Query `GET /api/projects/{pid}/state` to fetch authoritative `run_state`, `run_version`, "
        "and `last_event_seq`."
    )
    lines.append(
        "   - Query `GET /api/projects/{pid}/events?since_seq=<last>&limit=500` iteratively until caught up."
    )
    lines.append("   - Re-establish WebSocket connection with the newest global `seq` received.")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(f"## 3. Registered Event Payloads ({len(EVENT_MODELS)} Types)")
    lines.append("")

    for event_type, model_cls in EVENT_MODELS.items():
        sample = SAMPLE_EVENT_PAYLOADS.get(event_type, {})
        schema = model_cls.model_json_schema()
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))

        lines.append(f"### `{event_type}`")
        lines.append("")
        doc = model_cls.__doc__ or f"Payload for {event_type} event."
        lines.append(f"*{doc.strip()}*")
        lines.append("")
        lines.append("**Schema Fields:**")
        lines.append("")
        lines.append("| Field | Type | Required | Description |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for prop_name, prop_meta in properties.items():
            p_type = prop_meta.get("type", prop_meta.get("$ref", "any"))
            p_req = "Yes" if prop_name in required else "No"
            p_desc = prop_meta.get("description", "-")
            lines.append(f"| `{prop_name}` | `{p_type}` | {p_req} | {p_desc} |")
        lines.append("")
        lines.append("**Example Payload:**")
        lines.append("```json")
        lines.append(json.dumps(sample, indent=2, sort_keys=True))
        lines.append("```")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("## 4. REST Endpoint Directory")
    lines.append("")
    lines.append("All HTTP endpoints are prefixed with `/api/`. Authentication headers:")
    lines.append("- Bearer Token: `Authorization: Bearer <token>`")
    lines.append("- HMAC Header: `X-Gladron-Signature-256: <sha256-hex>`")
    lines.append("")

    all_routes = extract_all_routes(app)
    current_tag = ""

    for path, method, tags, auth in all_routes:
        tag = tags[0] if tags else "General"
        if tag != current_tag:
            current_tag = tag
            lines.append(f"### Area: {current_tag.title()}")
            lines.append("")
            lines.append("| Method | Path | Authentication |")
            lines.append("| :--- | :--- | :--- |")
        lines.append(f"| `{method}` | `{path}` | {auth} |")

    lines.append("")
    return "\n".join(lines) + "\n"


def export_docs(docs_dir: Path | None = None) -> None:
    """Build the application, verify routes, and export openapi.json and ws-events.md."""
    target_dir = docs_dir if docs_dir is not None else (_REPO_ROOT / "docs")
    target_dir.mkdir(parents=True, exist_ok=True)

    app = build_full_app()

    # Route prefix validation
    violations = verify_route_prefixes(app)
    if violations:
        sys.stderr.write(
            f"ERROR: Found routes not starting with '/api/' or '/ws/': {violations}\n"
        )
        sys.exit(1)

    # Export openapi.json
    openapi_content = generate_openapi_json(app)
    openapi_path = target_dir / "openapi.json"
    openapi_path.write_text(openapi_content, encoding="utf-8", newline="\n")

    # Export ws-events.md
    ws_events_content = generate_ws_events_markdown(app)
    ws_events_path = target_dir / "ws-events.md"
    ws_events_path.write_text(ws_events_content, encoding="utf-8", newline="\n")


def main() -> int:
    """CLI entry point for docs export."""
    parser = argparse.ArgumentParser(
        description="Export OpenAPI schema and WebSocket events documentation"
    )
    parser.add_argument(
        "--docs-dir",
        type=Path,
        default=None,
        help="Directory to write openapi.json and ws-events.md (default: <repo_root>/docs)",
    )
    args = parser.parse_args()

    try:
        export_docs(args.docs_dir)
        sys.stdout.write("API documentation exported successfully.\n")
        return 0
    except Exception as exc:
        sys.stderr.write(f"Failed exporting API documentation: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
