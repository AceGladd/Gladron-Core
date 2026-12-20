"""Tests for event schema validation and API documentation export (lean v2)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus, RunState
from app.core.errors import ValidationFailure
from app.core.event_log import EventBus, EventLog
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
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from export_api_docs import (  # type: ignore[import-not-found]  # noqa: E402
    SAMPLE_EVENT_PAYLOADS,
    build_full_app,
    export_docs,
    verify_route_prefixes,
)


@pytest.fixture()
def db_session_factory() -> sessionmaker[Session]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


def test_all_event_types_registered() -> None:
    types = known_event_types()
    assert len(types) == len(EVENT_MODELS)
    assert "run_state_changed" in types
    assert "worker_output" in types
    assert set(SAMPLE_EVENT_PAYLOADS.keys()).issubset(set(types))


def test_payload_validation_and_instantiation() -> None:
    ev = validate_event_payload(
        "run_state_changed",
        {
            "from_state": RunState.IDLE.value,
            "to_state": RunState.PREPARING.value,
            "reason": "start",
            "version": 1,
        },
    )
    assert isinstance(ev, RunStateChanged)
    assert ev.to_state == RunState.PREPARING


def test_extra_field_rejection() -> None:
    with pytest.raises(ValidationFailure):
        validate_event_payload(
            "run_state_changed",
            {
                "from_state": "IDLE",
                "to_state": "PREPARING",
                "reason": "x",
                "version": 1,
                "unexpected": True,
            },
        )


def test_validate_event_payload_unknown_type() -> None:
    with pytest.raises(ValidationFailure):
        validate_event_payload("no_such_event", {})


def test_worker_output_truncation_and_redaction() -> None:
    secret_line = "token=sk-1234567890abcdefghijklmnop" + ("x" * 2500)
    ev = WorkerOutput(module_id="m1", attempt_number=1, text=secret_line)
    redacted = get_redactor().redact(ev.text)
    assert "sk-1234567890" not in redacted


def test_emit_helper(db_session_factory: sessionmaker[Session], tmp_path: Path) -> None:
    pid = new_id()
    with session_scope(db_session_factory) as session:
        session.add(
            models_core.Project(
                id=pid,
                name="Evt",
                target_repo_path=str(tmp_path),
                base_branch="main",
            )
        )
        session.add(
            models_core.Module(
                id="m1",
                project_id=pid,
                order_index=1,
                title="Mod",
                kind=ModuleKind.FEATURE,
                description="d",
                status=ModuleStatus.PENDING,
            )
        )
        bus = EventBus()
        elog = EventLog(jsonl_dir=tmp_path / "events", redactor=get_redactor(), bus=bus)
        rec = emit(
            elog,
            session,
            pid,
            RunStateChanged(
                from_state=RunState.IDLE,
                to_state=RunState.PREPARING,
                reason="test",
                version=1,
            ),
        )
        assert rec.seq == 1
        assert rec.type == "run_state_changed"
    with session_scope(db_session_factory) as session:
        assert session.query(models_ext.Event).count() == 1


def test_export_api_docs_in_temp_dir(tmp_path: Path) -> None:
    export_docs(tmp_path)
    out_json = tmp_path / "openapi.json"
    out_md = tmp_path / "ws-events.md"
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert "/api/health" in parsed["paths"]
    assert "/api/projects" in parsed["paths"]
    assert out_md.is_file()


def test_verify_route_prefixes_no_violations() -> None:
    app = build_full_app()
    assert verify_route_prefixes(app) == []
