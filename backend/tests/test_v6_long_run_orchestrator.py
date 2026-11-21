"""Tests for V6 Prompt 04A: RepoMapSectionProvider & unlimited hours-long Orchestrator."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.pointer import ANTI_EXPLORATION_DIRECTIVE, RepoMapSectionProvider
from app.core.config import Settings
from app.core.enums import ModuleKind, ModuleStatus, RunState
from app.core.event_log import EventLog
from app.core.fsm_store import FsmStore
from app.core.orchestrator import Orchestrator
from app.core.ports import BranchInfo
from app.core.redactor import Redactor
from app.core.steps_verify import handle_pass
from app.db.base import Base
from app.db.models_core import Attempt, Module, Project
from app.memory.brain_store import BrainStore
from app.memory.context_builder import ContextRequest
from app.pipeline.report import VerificationOutcome


def test_repomap_section_provider_builds_and_caches_repo_map(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "service.py").write_text(
        "class PaymentService:\n    def charge(self, cents: int) -> bool:\n        return cents > 0\n",
        encoding="utf-8",
    )
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    provider = RepoMapSectionProvider(
        brain_for=lambda _pid: brain,
        repo_root_for=lambda _pid: repo,
        token_budget=1_200,
    )
    req = ContextRequest(
        project_id="a" * 32,
        module_id="m1",
        attempt=1,
        purpose="task",
        budget_tokens=4_000,
    )
    sec = provider.render(req)
    assert sec is not None
    assert sec.name == "REPO_MAP"
    assert sec.priority == 55
    assert ANTI_EXPLORATION_DIRECTIVE in sec.text
    assert "service.py" in sec.text
    assert brain.exists("REPO_MAP.md")


@pytest.mark.asyncio
async def test_handle_pass_honors_unlimited_auto_pilot_beyond_default_cap(tmp_path: Path) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    pid = "b" * 32
    with sf() as s:
        s.add(
            Project(
                id=pid,
                name="long-run",
                target_repo_path=str(tmp_path),
                auto_pilot=True,
                settings_json={"auto_pilot_unlimited": True},
            )
        )
        m1 = Module(
            id="m1",
            project_id=pid,
            order_index=1,
            title="Core",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.IN_PROGRESS,
        )
        m2 = Module(
            id="m2",
            project_id=pid,
            order_index=2,
            title="API",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.PENDING,
        )
        s.add_all([m1, m2])
        s.add(Attempt(id="a1", module_id="m1", number=1, ladder_level=1))
        s.commit()

    services: Any = MagicMock()
    services.session_factory = sf
    services.settings_for.return_value = Settings(auto_pilot_max_modules=3)
    services.clock = lambda: datetime.now(UTC)
    services.git.merge.return_value = "a" * 40
    services.git.changed_files.return_value = ["core.py"]
    services.git.remove_worktree.return_value = None
    services.maps.refresh_after_merge = AsyncMock(return_value=None)
    services.memory.create_adr_draft.return_value = None
    services.memory.on_module_end.return_value = None
    services.memory.finalize_telemetry.return_value = None
    services.notify.notify.return_value = None
    services.event_log.append.return_value = MagicMock()

    outcome = VerificationOutcome(
        passed=True,
        gate_results=(),
        findings=(),
        fingerprint="",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )
    branch = BranchInfo(
        branch="gladron/m1",
        worktree=tmp_path,
        base_sha="0" * 40,
        checkpoint_tag="cp-m1",
    )

    # Even after 50 consecutive modules, unlimited auto-pilot continues to next_module
    res = await handle_pass(
        services,
        pid,
        "m1",
        "a1",
        outcome=outcome,
        branch=branch,
        session_auto_pilot_runs=50,
        override_unacknowledged=False,
    )
    assert res.next_step == "next_module"


@pytest.mark.asyncio
async def test_quota_pause_auto_resumes_and_clears_pause_metadata(tmp_path: Path) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    pid = "c" * 32
    now = datetime(2026, 11, 21, 12, 0, 0, tzinfo=UTC)
    resume_at = (now + timedelta(seconds=1)).isoformat()

    with sf() as s:
        s.add(
            Project(
                id=pid,
                name="quota-proj",
                target_repo_path=str(tmp_path),
                run_state=RunState.PAUSED,
                resume_state=RunState.PREPARING,
                run_version=1,
                settings_json={
                    "pause": {
                        "resume_at": resume_at,
                        "previous_state": RunState.PREPARING.value,
                    }
                },
            )
        )
        s.commit()

    ev_log = EventLog(tmp_path / "events", Redactor())
    fsm = FsmStore(sf, ev_log)
    services: Any = MagicMock()
    services.session_factory = sf
    services.fsm = fsm
    services.clock = lambda: now
    services.sleep = AsyncMock(return_value=None)
    services.event_log = ev_log

    halt_reporter: Any = MagicMock()
    halt_reporter.write = AsyncMock(return_value="halt.md")
    orch = Orchestrator(services=services, halt_reporter=halt_reporter)
    runner = orch.runner(pid)

    await runner._handle_paused()

    st, _ver = fsm.get_state(pid)
    assert st == RunState.PREPARING
    with sf() as s:
        proj = s.get(Project, pid)
        assert proj is not None
        assert "pause" not in (proj.settings_json or {})
