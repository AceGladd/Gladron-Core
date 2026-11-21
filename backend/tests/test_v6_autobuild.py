"""Tests for V6 Prompt 04B: Zero-touch Autonomous Greenfield Build Service & API."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.api.planning import build_planning_router
from app.core.auth import TokenAuth
from app.core.autobuild import AutonomousBuildService
from app.core.enums import ModuleKind, ModuleStatus, RunState
from app.core.event_log import EventLog
from app.core.fsm_store import FsmStore
from app.core.redactor import Redactor
from app.core.triage import CommandResult
from app.db.base import Base
from app.db.models_core import Module, Project
from app.llm.decomposer import DecomposeResult
from app.llm.inception import InceptionResult
from app.llm.inception_interview import Fork, Option
from app.llm.plan import Plan, PlanModule
from app.memory.brain_store import BrainStore


class _FakeInception:
    def __init__(self) -> None:
        self.answers: list[tuple[str, str]] = []

    async def run(
        self,
        project_id: str,
        spec: str,
        *,
        mode: Any = None,
        deep: bool = False,
    ) -> InceptionResult:
        _ = (project_id, spec, mode, deep)
        if not self.answers:
            fork = Fork(
                id="f-db",
                question="Choose primary database engine",
                options=[
                    Option(id="sqlite", label="SQLite", tradeoffs="Zero-config local DB", recommended=True),
                    Option(id="pg", label="Postgres", tradeoffs="Requires server setup", recommended=False),
                ],
                blocking=True,
            )
            return InceptionResult(
                status="needs_decision",
                report=None,
                pending_forks=(fork,),
                footprint=None,
                adr_keys=(),
                lock_path=None,
                notes=("fork pending",),
            )
        return InceptionResult(
            status="awaiting_plan_approval",
            report=None,
            pending_forks=(),
            footprint=None,
            adr_keys=("ADR-001",),
            lock_path=Path("tech-lock.json"),
            notes=("inception complete",),
        )

    def answer(
        self,
        project_id: str,
        fork_id: str,
        option_id: str,
        *,
        actor: Any,
        note: str = "",
    ) -> None:
        _ = (project_id, actor, note)
        self.answers.append((fork_id, option_id))


class _FakeDecomposer:
    async def decompose(
        self,
        project_id: str,
        spec: str,
        *,
        known_dependencies: Any = (),
    ) -> DecomposeResult:
        _ = (project_id, spec, known_dependencies)
        plan = Plan(
            modules=[
                PlanModule(
                    title="Frozen Types Contract",
                    kind=ModuleKind.CONTRACT,
                    description="Core data types and interfaces for the application.",
                    acceptance_criteria=["Defines all shared frozen dataclasses and validates inputs."],
                    allowed_paths=["app/types.py"],
                    depends_on=[],
                ),
                PlanModule(
                    title="Core Engine",
                    kind=ModuleKind.FEATURE,
                    description="Implements core invoice calculation engine and unit tests.",
                    acceptance_criteria=["Returns deterministic totals and raises on negative inputs."],
                    allowed_paths=["app/engine.py", "tests/test_engine.py"],
                    depends_on=[0],
                ),
            ]
        )
        return DecomposeResult(plan=plan, problems=(), rounds=1, used_llm=False, notes=())


def _make_mock_orchestrator() -> tuple[Any, Any]:
    runner: Any = MagicMock()
    runner.start_loop = MagicMock(return_value=None)
    runner.wake = MagicMock(return_value=None)
    orch: Any = MagicMock()
    orch.runner = MagicMock(return_value=runner)
    return orch, runner


@pytest.mark.asyncio
async def test_autonomous_build_bootstraps_empty_dir_auto_selects_forks_and_starts_orchestrator(
    tmp_path: Path,
) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    pid = "d" * 32
    repo = tmp_path / "brand_new_app"
    with sf() as s:
        s.add(
            Project(
                id=pid,
                name="brand-new",
                target_repo_path=str(repo),
                base_branch="main",
                run_state=RunState.IDLE,
                run_version=0,
            )
        )
        s.commit()

    brain = BrainStore(tmp_path / "brain")
    fsm = FsmStore(sf, EventLog(tmp_path / "events", Redactor()))
    inception: Any = _FakeInception()
    decomposer: Any = _FakeDecomposer()
    contract_gen: Any = MagicMock()
    contract_gen.generate = AsyncMock(return_value=MagicMock(files=(), module_order=1))
    orchestrator, runner = _make_mock_orchestrator()
    commander: Any = MagicMock()
    commander.pause = MagicMock(return_value=CommandResult(ok=True, state=RunState.PAUSED, message="paused"))
    commander.resume = MagicMock(
        return_value=CommandResult(ok=True, state=RunState.PREPARING, message="resumed")
    )
    commander.abort = MagicMock(
        return_value=CommandResult(ok=True, state=RunState.ABORTED, message="aborted")
    )

    svc = AutonomousBuildService(
        session_factory=sf,
        brain_for=lambda _p: brain,
        inception=inception,
        decomposer=decomposer,
        contract_tests=contract_gen,
        orchestrator=orchestrator,
        commander=commander,
        fsm=fsm,
    )

    status = await svc.start_autonomous_build(
        pid,
        "Build a deterministic CLI invoice calculator with strict typing and full tests.",
        autonomy_mode="silent_autopilot",
        unlimited_modules=True,
    )

    assert (repo / ".git").exists()
    assert (repo / ".graphifyignore").is_file()
    assert inception.answers == [("f-db", "sqlite")]
    assert status.run_state == RunState.PREPARING.value
    assert status.phase == "building"
    assert status.total_modules == 2
    assert status.unlimited_modules is True
    orchestrator.runner.assert_called_with(pid)
    runner.start_loop.assert_called_once()
    runner.wake.assert_called_once()
    contract_gen.generate.assert_awaited_once()

    with sf() as s:
        mods = s.query(Module).filter(Module.project_id == pid).order_by(Module.order_index.asc()).all()
        assert len(mods) == 2
        assert mods[0].kind == ModuleKind.CONTRACT
        assert mods[0].status == ModuleStatus.READY


def test_autobuild_rest_endpoints_mount_and_respond(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'autobuild_api.db'}")
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    pid = "e" * 32
    repo = tmp_path / "api_repo"
    with sf() as s:
        s.add(
            Project(
                id=pid,
                name="api-demo",
                target_repo_path=str(repo),
                base_branch="main",
                run_state=RunState.IDLE,
                run_version=0,
            )
        )
        s.commit()

    brain = BrainStore(tmp_path / "brain")
    fsm = FsmStore(sf, EventLog(tmp_path / "events", Redactor()))
    inception: Any = _FakeInception()
    decomposer: Any = _FakeDecomposer()
    contract_gen: Any = MagicMock()
    contract_gen.generate = AsyncMock(return_value=MagicMock(files=(), module_order=1))
    orchestrator, _runner = _make_mock_orchestrator()
    commander: Any = MagicMock()
    commander.pause = MagicMock(return_value=CommandResult(ok=True, state=RunState.PAUSED, message="paused"))
    commander.resume = MagicMock(
        return_value=CommandResult(ok=True, state=RunState.PREPARING, message="resumed")
    )
    commander.abort = MagicMock(
        return_value=CommandResult(ok=True, state=RunState.ABORTED, message="aborted")
    )

    svc = AutonomousBuildService(
        session_factory=sf,
        brain_for=lambda _p: brain,
        inception=inception,
        decomposer=decomposer,
        contract_tests=contract_gen,
        orchestrator=orchestrator,
        commander=commander,
        fsm=fsm,
    )

    token = "test-token-for-autobuild-1234567890abcdef"
    auth = TokenAuth(token)
    app = FastAPI()
    app.include_router(
        build_planning_router(
            token_auth=auth,
            pipeline=inception,
            decomposer=decomposer,
            arr=MagicMock(),
            slicer=MagicMock(),
            compiler=MagicMock(),
            contract_tests=contract_gen,
            session_factory=sf,
            known_dependencies_for=lambda _p: (),
            autobuild=svc,
        )
    )

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    r_start = client.post(
        f"/api/projects/{pid}/autobuild/start",
        headers=headers,
        json={"spec": "Build a small deterministic markdown lint tool with unit tests."},
    )
    assert r_start.status_code == 200
    assert r_start.json()["phase"] == "building"
    assert r_start.json()["total_modules"] == 2

    r_status = client.get(f"/api/projects/{pid}/autobuild/status", headers=headers)
    assert r_status.status_code == 200
    assert r_status.json()["run_state"] == "PREPARING"

    r_pause = client.post(f"/api/projects/{pid}/autobuild/pause", headers=headers)
    assert r_pause.status_code == 200
    assert r_pause.json()["ok"] is True
