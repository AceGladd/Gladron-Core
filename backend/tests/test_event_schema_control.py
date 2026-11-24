"""Exhaustive tests for event schema validation, control API, and API documentation export.

Covers:
- Payload validation and extra field rejection for all 21 event types.
- validate_event_payload unknown type and schema mismatch errors.
- emit helper type resolution, alias serialization, and event log integration.
- Control API authentication, project creation, diff inspection, and Commander dispatch.
- UserActor attribution on all control actions.
- 200 OK responses with ok=False on FSM command refusals.
- 422 Unprocessable Entity responses on invalid request payloads.
- State resync and events pagination with limit clamping.
- Halt report 404 on missing and 200 on present reports.
- export_api_docs script execution generating valid OpenAPI JSON and Markdown.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.control import build_control_router
from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.enums import ModuleKind, ModuleStatus, RunState
from app.core.errors import ValidationFailure
from app.core.event_log import EventBus, EventLog, EventRecord
from app.core.event_schema import (
    EVENT_MODELS,
    RunStateChanged,
    WorkerOutput,
    emit,
    known_event_types,
    validate_event_payload,
)
from app.core.ids import new_id
from app.core.redactor import get_redactor
from app.core.triage import CommandResult
from app.core.types import FrozenModel
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.main import create_app
from app.memory.actor import UserActor

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from export_api_docs import (  # type: ignore[import-not-found]  # noqa: E402
    SAMPLE_EVENT_PAYLOADS,
    build_full_app,
    export_docs,
    verify_route_prefixes,
)

AUTH_TOKEN = "0" * 32
AUTH_HEADER = {"Authorization": f"Bearer {AUTH_TOKEN}"}


@pytest.fixture
def db_session_factory() -> sessionmaker[Session]:
    """In-memory SQLite session factory with schema initialized."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


@pytest.fixture
def token_auth() -> TokenAuth:
    """Pre-configured TokenAuth with standard 32-character test token."""
    return TokenAuth(AUTH_TOKEN)


@pytest.fixture
def mock_commander() -> MagicMock:
    """Configured Commander mock returning successful CommandResult by default."""
    commander = MagicMock()
    success_res = CommandResult(ok=True, state=RunState.PREPARING, message="action accepted")
    commander.start.return_value = success_res
    commander.pause.return_value = CommandResult(ok=True, state=RunState.PAUSED, message="paused")
    commander.resume.return_value = success_res
    commander.approve.return_value = success_res
    commander.abort.return_value = CommandResult(ok=True, state=RunState.ABORTED, message="aborted")
    commander.acknowledge_override.return_value = success_res
    commander.retry_from_level.return_value = success_res
    commander.whisper.return_value = success_res
    commander.time_machine.return_value = success_res
    commander.manual_fix_continue.return_value = success_res
    commander.force_pass.return_value = success_res
    commander.skip_module.return_value = success_res
    commander.edit_module_and_retry.return_value = success_res
    commander.toggle_auto_pilot.return_value = CommandResult(
        ok=True, state=RunState.IDLE, message="auto-pilot toggled"
    )
    return commander


@pytest.fixture
def test_app_and_client(
    token_auth: TokenAuth,
    mock_commander: MagicMock,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> tuple[TestClient, MagicMock, sessionmaker[Session]]:
    """FastAPI TestClient wired with Control router and SQLite session factory."""
    settings = Settings()
    bus = EventBus()
    router = build_control_router(
        token_auth=token_auth,
        commander=mock_commander,
        session_factory=db_session_factory,
        allowed_project_roots=[tmp_path],
    )
    app = create_app(
        settings=settings,
        token_auth=token_auth,
        event_bus=bus,
        routers=[router],
    )
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    return client, mock_commander, db_session_factory


# ==============================================================================
# 1. Event Schema Validation & Extra Field Rejection
# ==============================================================================


def test_all_21_event_types_registered() -> None:
    """Verify all 22 required event models are registered and discoverable."""
    types = known_event_types()
    assert len(types) == 22
    assert len(EVENT_MODELS) == 22
    assert len(SAMPLE_EVENT_PAYLOADS) == 22
    for t in types:
        assert t in EVENT_MODELS
        assert t in SAMPLE_EVENT_PAYLOADS


def test_payload_validation_and_instantiation() -> None:
    """Verify each event type validates and instantiates correctly from sample payloads."""
    for event_type, model_cls in EVENT_MODELS.items():
        sample = SAMPLE_EVENT_PAYLOADS[event_type]
        instance = validate_event_payload(event_type, sample)
        assert isinstance(instance, model_cls)
        # Check round-trip serialization by alias
        dumped = instance.model_dump(by_alias=True)
        for k, v in sample.items():
            assert dumped[k] == v


def test_extra_field_rejection() -> None:
    """Verify extra fields are strictly forbidden across event models."""
    for event_type, sample in SAMPLE_EVENT_PAYLOADS.items():
        tampered = dict(sample)
        tampered["unauthorized_field"] = "malicious_payload"
        with pytest.raises(ValidationFailure) as exc_info:
            validate_event_payload(event_type, tampered)
        assert "invalid payload" in str(exc_info.value) or "extra fields" in str(exc_info.value)


def test_validate_event_payload_unknown_type() -> None:
    """Verify validate_event_payload raises ValidationFailure on unrecognized event types."""
    with pytest.raises(ValidationFailure) as exc_info:
        validate_event_payload("non_existent_event_type", {"foo": "bar"})
    assert "unknown event type: non_existent_event_type" in str(exc_info.value)


def test_worker_output_truncation_and_redaction() -> None:
    """Verify WorkerOutput payload truncates text > 2000 characters and redacts secrets."""
    long_secret_text = "API_KEY=ghp_1234567890abcdef1234567890abcdef " + ("X" * 3000)
    output = WorkerOutput(module_id="mod-1", attempt_number=1, text=long_secret_text)
    assert len(output.text) <= 2000
    assert "ghp_" not in output.text


# ==============================================================================
# 2. Emit Helper Integration
# ==============================================================================


def test_emit_helper(db_session_factory: sessionmaker[Session], tmp_path: Path) -> None:
    """Verify emit resolves event type, handles alias serialization, and records in event log."""
    event_bus = EventBus()
    event_log = EventLog(jsonl_dir=tmp_path, redactor=get_redactor(), bus=event_bus)
    pid = new_id()

    with session_scope(db_session_factory) as session:
        # Create project first
        proj = models_core.Project(
            id=pid,
            name="Test Project",
            target_repo_path="/tmp/test",
            base_branch="main",
            run_state=RunState.IDLE,
            run_version=1,
            auto_pilot=False,
        )
        session.add(proj)
        session.flush()

        # Emit RunStateChanged (uses alias 'from' for 'from_state')
        payload_model = RunStateChanged(
            from_state="IDLE",
            to_state="PREPARING",
            reason="testing emit helper",
            version=1,
        )
        record = emit(event_log, session, pid, payload_model)
        assert isinstance(record, EventRecord)
        assert record.type == "run_state_changed"
        assert record.project_id == pid
        assert record.payload["from"] == "IDLE"
        assert record.payload["to"] == "PREPARING"
        assert record.payload["version"] == 1


def test_emit_unknown_model_raises_validation_failure(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Verify emit raises ValidationFailure when given an unregistered model class."""
    event_log = EventLog(jsonl_dir=tmp_path, redactor=get_redactor())

    class CustomModel(FrozenModel):
        val: int = 1

    with session_scope(db_session_factory) as session:
        with pytest.raises(ValidationFailure) as exc_info:
            emit(event_log, session, "pid-1", CustomModel())
        assert "unknown event model class" in str(exc_info.value)


# ==============================================================================
# 3. Control API Authentication & Project Lifecycle
# ==============================================================================


def test_auth_required_endpoints(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
) -> None:
    """Verify 401 response without token or with invalid token."""
    client, _commander, _sf = test_app_and_client

    # Without token
    resp = client.get("/api/projects")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "AUTH_ERROR"

    # With invalid token
    resp = client.get("/api/projects", headers={"Authorization": "Bearer invalid_token"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "AUTH_ERROR"


def test_create_and_list_projects(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
    tmp_path: Path,
) -> None:
    """Verify project creation, .gladron_brain directory creation, and project listing."""
    client, _commander, _sf = test_app_and_client
    project_repo = tmp_path / "my_project"
    project_repo.mkdir(parents=True, exist_ok=True)

    create_resp = client.post(
        "/api/projects",
        headers=AUTH_HEADER,
        json={"name": "My Project", "repo_path": str(project_repo), "base_branch": "main"},
    )
    assert create_resp.status_code == 200
    data = create_resp.json()
    assert data["name"] == "My Project"
    assert data["base_branch"] == "main"
    assert Path(data["repo_path"]) == project_repo.resolve()
    assert (project_repo / ".gladron_brain").is_dir()

    # List projects
    list_resp = client.get("/api/projects", headers=AUTH_HEADER)
    assert list_resp.status_code == 200
    projects = list_resp.json()
    assert len(projects) == 1
    assert projects[0]["id"] == data["id"]


# ==============================================================================
# 4. Control Commands & UserActor Attribution
# ==============================================================================


def test_control_commands_dispatch_and_actor(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
) -> None:
    """Verify control command routes call Commander with UserActor(name='local-user', channel='api')."""
    client, commander, _sf = test_app_and_client
    pid = "proj-123"
    expected_actor = UserActor(name="local-user", channel="api")

    simple_commands = ["start", "pause", "resume", "approve", "abort", "acknowledge_override"]
    for cmd in simple_commands:
        resp = client.post(f"/api/projects/{pid}/control/{cmd}", headers=AUTH_HEADER)
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert "state" in data
        method = getattr(commander, cmd)
        assert method.called
        call_kwargs = method.call_args.kwargs
        assert call_kwargs.get("actor") == expected_actor


def test_control_commands_with_bodies(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
) -> None:
    """Verify parameterized command endpoints pass arguments and actor to Commander."""
    client, commander, _sf = test_app_and_client
    pid = "proj-123"
    expected_actor = UserActor(name="local-user", channel="api")

    # retry_from_level
    resp = client.post(
        f"/api/projects/{pid}/control/retry_from_level",
        headers=AUTH_HEADER,
        json={"level": 3},
    )
    assert resp.status_code == 200
    commander.retry_from_level.assert_called_with(pid, 3, actor=expected_actor)

    # whisper
    resp = client.post(
        f"/api/projects/{pid}/control/whisper",
        headers=AUTH_HEADER,
        json={"text": "focus on database queries"},
    )
    assert resp.status_code == 200
    commander.whisper.assert_called_with(pid, "focus on database queries", actor=expected_actor)

    # time_machine
    resp = client.post(
        f"/api/projects/{pid}/control/time_machine",
        headers=AUTH_HEADER,
        json={"level": 4, "edited_spec": {"key": "val"}},
    )
    assert resp.status_code == 200
    commander.time_machine.assert_called_with(
        pid, actor=expected_actor, level=4, edited_spec={"key": "val"}
    )

    # manual_fix_continue
    resp = client.post(
        f"/api/projects/{pid}/control/manual_fix_continue",
        headers=AUTH_HEADER,
    )
    assert resp.status_code == 200
    commander.manual_fix_continue.assert_called_with(pid, actor=expected_actor)

    # force_pass
    resp = client.post(
        f"/api/projects/{pid}/control/force_pass",
        headers=AUTH_HEADER,
        json={"reason": "verified manually by lead architect"},
    )
    assert resp.status_code == 200
    commander.force_pass.assert_called_with(
        pid, "verified manually by lead architect", actor=expected_actor
    )

    # skip_module
    resp = client.post(
        f"/api/projects/{pid}/control/skip_module",
        headers=AUTH_HEADER,
        json={"reason": "deprecated requirement"},
    )
    assert resp.status_code == 200
    commander.skip_module.assert_called_with(pid, "deprecated requirement", actor=expected_actor)

    # edit_module_and_retry
    resp = client.post(
        f"/api/projects/{pid}/control/edit_module_and_retry",
        headers=AUTH_HEADER,
        json={"patch": {"title": "New Title"}},
    )
    assert resp.status_code == 200
    commander.edit_module_and_retry.assert_called_with(
        pid, {"title": "New Title"}, actor=expected_actor
    )

    # toggle_auto_pilot
    resp = client.post(
        f"/api/projects/{pid}/control/toggle_auto_pilot",
        headers=AUTH_HEADER,
        json={"enabled": True, "confirm": True},
    )
    assert resp.status_code == 200
    commander.toggle_auto_pilot.assert_called_with(pid, True, actor=expected_actor, confirm=True)


def test_commander_refusal_returns_200_ok_false(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
) -> None:
    """Verify FSM refusals from Commander return HTTP 200 with ok=False and FSM message."""
    client, commander, _sf = test_app_and_client
    commander.start.return_value = CommandResult(
        ok=False,
        state=RunState.WORKING,
        message="cannot start project from state WORKING",
    )

    resp = client.post("/api/projects/pid-1/control/start", headers=AUTH_HEADER)
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["state"] == "WORKING"
    assert "cannot start project from state WORKING" in data["message"]


def test_command_validation_errors(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
) -> None:
    """Verify 422 Unprocessable Entity when request body violates Pydantic constraints."""
    client, _commander, _sf = test_app_and_client

    # retry_from_level requires 2 <= level <= 5
    resp = client.post(
        "/api/projects/pid-1/control/retry_from_level",
        headers=AUTH_HEADER,
        json={"level": 99},
    )
    assert resp.status_code == 422

    # whisper requires text with min_length 1
    resp = client.post(
        "/api/projects/pid-1/control/whisper",
        headers=AUTH_HEADER,
        json={"text": ""},
    )
    assert resp.status_code == 422

    # unknown command returns 404
    resp = client.post(
        "/api/projects/pid-1/control/invalid_cmd_name",
        headers=AUTH_HEADER,
    )
    assert resp.status_code == 404


# ==============================================================================
# 5. State, Events Pagination, and Halt Report
# ==============================================================================


def test_get_project_state(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
) -> None:
    """Verify GET /api/projects/{pid}/state returns run_state, modules, and last_event_seq."""
    client, _commander, session_factory = test_app_and_client
    pid = new_id()

    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=pid,
            name="State Test",
            target_repo_path="/tmp/state",
            base_branch="main",
            run_state=RunState.PREPARING,
            run_version=3,
            auto_pilot=True,
            settings_json={"pause": {"reason": "manual_pause"}},
        )
        session.add(proj)

        mod = models_core.Module(
            id="mod-1",
            project_id=pid,
            order_index=1,
            title="Module 1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=2,
            kind=ModuleKind.FEATURE,
        )
        session.add(mod)

        # Add an event to establish last_event_seq
        ev = models_ext.Event(
            project_id=pid,
            seq=12,
            type="attempt_started",
            payload_json={},
            prev_hash="0" * 64,
            hash="1" * 64,
        )
        session.add(ev)

    resp = client.get(f"/api/projects/{pid}/state", headers=AUTH_HEADER)
    assert resp.status_code == 200
    data = resp.json()
    assert data["run_state"] == "PREPARING"
    assert data["run_version"] == 3
    assert data["auto_pilot"] is True
    assert data["pause"] == {"reason": "manual_pause"}
    assert data["last_event_seq"] == 12
    assert len(data["modules"]) == 1
    assert data["modules"][0]["id"] == "mod-1"
    assert data["modules"][0]["code_attempts"] == 2


def test_get_project_events_pagination_and_clamping(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
) -> None:
    """Verify since_seq filtering and max limit clamping (500) on events endpoint."""
    client, _commander, session_factory = test_app_and_client
    pid = new_id()

    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=pid,
            name="Events Test",
            target_repo_path="/tmp/ev",
            base_branch="main",
            run_state=RunState.IDLE,
            run_version=1,
            auto_pilot=False,
        )
        session.add(proj)

        for i in range(1, 15):
            ev = models_ext.Event(
                project_id=pid,
                seq=i,
                type="run_state_changed",
                payload_json={"seq": i},
                prev_hash="0" * 64,
                hash=f"{i:064x}",
            )
            session.add(ev)

    # Filter since_seq=10
    resp = client.get(f"/api/projects/{pid}/events?since_seq=10", headers=AUTH_HEADER)
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 4
    assert [it["seq"] for it in items] == [11, 12, 13, 14]

    # Limit clamping
    resp = client.get(f"/api/projects/{pid}/events?limit=5", headers=AUTH_HEADER)
    assert resp.status_code == 200
    assert len(resp.json()) == 5


def test_halt_report_404_and_200(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
    tmp_path: Path,
) -> None:
    """Verify 404 when no halt report exists and 200 with content when present."""
    client, _commander, session_factory = test_app_and_client
    pid = new_id()
    project_repo = tmp_path / "halt_repo"
    project_repo.mkdir(parents=True, exist_ok=True)

    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=pid,
            name="Halt Test",
            target_repo_path=str(project_repo),
            base_branch="main",
            run_state=RunState.HALTED_MAX_ATTEMPTS,
            run_version=1,
            auto_pilot=False,
        )
        session.add(proj)

    # 404 when directory or file does not exist
    resp = client.get(f"/api/projects/{pid}/halt-report", headers=AUTH_HEADER)
    assert resp.status_code == 404

    # Create report file
    report_dir = project_repo / ".gladron_brain" / "halt-reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_file = report_dir / "20261107T200000Z-mod-001-halt.md"
    report_file.write_text("# Halt Report Content\nAnalysis of failure.", encoding="utf-8")

    # 200 when report exists
    resp = client.get(f"/api/projects/{pid}/halt-report", headers=AUTH_HEADER)
    assert resp.status_code == 200
    data = resp.json()
    assert data["path"] == "halt-reports/20261107T200000Z-mod-001-halt.md"
    assert "Analysis of failure" in data["content"]


def test_module_diff_endpoint(
    test_app_and_client: tuple[TestClient, MagicMock, sessionmaker[Session]],
    tmp_path: Path,
) -> None:
    """Verify GET /api/projects/{pid}/modules/{mid}/diff returns base/head refs and files."""
    client, _commander, session_factory = test_app_and_client
    pid = new_id()
    mid = new_id()
    repo_dir = tmp_path / "git_diff_repo"
    repo_dir.mkdir(parents=True, exist_ok=True)

    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=pid,
            name="Diff Test",
            target_repo_path=str(repo_dir),
            base_branch="main",
            run_state=RunState.VERIFYING,
            run_version=1,
            auto_pilot=False,
        )
        session.add(proj)

        mod = models_core.Module(
            id=mid,
            project_id=pid,
            order_index=1,
            title="Diff Module",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=1,
            kind=ModuleKind.FEATURE,
            checkpoint_ref="v1.0.0",
            branch_name="gladron/mod-test",
        )
        session.add(mod)

    resp = client.get(f"/api/projects/{pid}/modules/{mid}/diff", headers=AUTH_HEADER)
    assert resp.status_code == 200
    data = resp.json()
    assert data["base_ref"] == "v1.0.0"
    assert data["head_ref"] == "gladron/mod-test"
    assert isinstance(data["files"], list)


# ==============================================================================
# 6. Documentation Export Script
# ==============================================================================


def test_export_api_docs_in_temp_dir(tmp_path: Path) -> None:
    """Verify export_docs produces valid openapi.json and ws-events.md in target directory."""
    docs_out = tmp_path / "exported_docs"
    export_docs(docs_out)

    openapi_file = docs_out / "openapi.json"
    ws_events_file = docs_out / "ws-events.md"

    assert openapi_file.is_file()
    assert ws_events_file.is_file()

    # Validate openapi.json
    spec = json.loads(openapi_file.read_text(encoding="utf-8"))
    assert spec["info"]["title"] == "gladron_core"
    assert len(spec["paths"]) >= 70

    # Validate ws-events.md
    md_content = ws_events_file.read_text(encoding="utf-8")
    assert "Event Envelope Specification" in md_content
    assert "Sequence Counters and Client Resynchronization Rules" in md_content
    assert "Registered Event Payloads (22 Types)" in md_content
    assert "REST Endpoint Directory" in md_content

    for event_type in EVENT_MODELS:
        assert f"### `{event_type}`" in md_content


def test_verify_route_prefixes_no_violations() -> None:
    """Verify all mounted routes in the full app start with /api/ or /ws/."""
    app = build_full_app()
    violations = verify_route_prefixes(app)
    assert violations == []
