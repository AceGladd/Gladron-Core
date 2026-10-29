"""Finite state machine persistence and atomic state transitions (master spec section 6.3)."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import CursorResult, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import RunState
from app.core.errors import NotFoundError, StaleStateError
from app.core.event_log import EventLog, EventRecord
from app.core.state_machine import validate_transition
from app.db import models_core
from app.db.session import session_scope


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """Result of an atomically executed and logged state machine transition."""

    project_id: str
    previous_state: RunState
    new_state: RunState
    version: int
    event: EventRecord


class FsmStore:
    """Manages transactional state transitions for Projects with event logging."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        event_log: EventLog,
    ) -> None:
        self._session_factory = session_factory
        self._event_log = event_log
        self._lock = threading.Lock()

    @property
    def session_factory(self) -> sessionmaker[Session]:
        return self._session_factory

    @property
    def event_log(self) -> EventLog:
        return self._event_log

    def get_state(self, project_id: str) -> tuple[RunState, int]:
        """Return the current (run_state, run_version) for project_id; raises NotFoundError if missing."""
        with session_scope(self._session_factory) as session:
            project = (
                session.query(models_core.Project)
                .filter(models_core.Project.id == project_id)
                .first()
            )
            if project is None:
                raise NotFoundError(
                    f"project {project_id} not found",
                    details={"project_id": project_id},
                )
            return project.run_state, project.run_version

    def transition(
        self,
        project_id: str,
        dst: RunState,
        *,
        expected_version: int,
        reason: str,
        payload: Mapping[str, object] | None = None,
    ) -> TransitionResult:
        """Atomically transition project run_state, bump run_version, and log an event."""
        record: EventRecord | None = None
        previous_state: RunState | None = None

        with self._lock:
            try:
                with session_scope(self._session_factory) as session:
                    bind = session.get_bind()
                    if bind.dialect.name == "sqlite":
                        session.execute(text("BEGIN IMMEDIATE"))

                    project = (
                        session.query(models_core.Project)
                        .filter(models_core.Project.id == project_id)
                        .first()
                    )
                    if project is None:
                        raise NotFoundError(
                            f"project {project_id} not found",
                            details={"project_id": project_id},
                        )

                    if project.run_version != expected_version:
                        msg = (
                            f"version conflict for project {project_id}: "
                            f"expected {expected_version}, found {project.run_version}"
                        )
                        raise StaleStateError(
                            msg,
                            details={"expected": expected_version, "actual": project.run_version},
                        )

                    previous_state = project.run_state
                    validate_transition(previous_state, dst, previous=project.resume_state)

                    if dst in (RunState.PAUSED, RunState.AWAITING_DECISION):
                        new_resume_state: RunState | None = previous_state
                    else:
                        new_resume_state = None

                    res = session.execute(
                        text(
                            "UPDATE projects "
                            "SET run_state = :dst, run_version = run_version + 1, resume_state = :resume "
                            "WHERE id = :id AND run_version = :expected"
                        ),
                        {
                            "dst": dst.value,
                            "resume": new_resume_state.value if new_resume_state is not None else None,
                            "id": project_id,
                            "expected": expected_version,
                        },
                    )
                    rowcount = (
                        res.rowcount if isinstance(res, CursorResult) else getattr(res, "rowcount", None)
                    )
                    if rowcount != 1:
                        raise StaleStateError(
                            f"compare-and-set failed for project {project_id}",
                            details={"expected": expected_version, "project_id": project_id},
                        )

                    event_payload: dict[str, object] = {
                        "from": previous_state.value,
                        "to": dst.value,
                        "reason": reason,
                        "version": expected_version + 1,
                        "extra": dict(payload or {}),
                    }
                    record = self._event_log.append(
                        session,
                        project_id=project_id,
                        type="run_state_changed",
                        payload=event_payload,
                    )
            except OperationalError as exc:
                if "database is locked" in str(exc).lower():
                    raise StaleStateError(f"database is locked: {exc}") from exc
                raise

        if record is None or previous_state is None:
            raise StaleStateError("transition state record was not created")

        # Publish outside the database transaction and outside the lock
        self._event_log.publish(record)

        return TransitionResult(
            project_id=project_id,
            previous_state=previous_state,
            new_state=dst,
            version=expected_version + 1,
            event=record,
        )
