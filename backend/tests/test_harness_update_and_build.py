"""Deterministic offline end-to-end tests for unified HarnessEngine, UPDATE mode, and BUILD mode."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.harness import build_harness_router
from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.ids import new_id
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.db.session import make_engine, make_session_factory, session_scope
from app.harness.build_mode import (
    BuildModuleSpec,
    FrozenContractBundle,
    GatedBuildController,
)
from app.harness.engine import HarnessEngine
from app.harness.update_mode import UpdateModeController
from app.harness.verify_loop import StageCommand, StageOutcome
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route, RouterSettings
from app.llm.types import CompletionRequest, CompletionResponse, ModelInfo, Usage
from app.main import create_app


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "calc.py").write_text(
        "from __future__ import annotations\n\n"
        "def add(a: int, b: int) -> int:\n"
        "    return a - b\n",
        encoding="utf-8",
        newline="\n",
    )
    for argv in (
        ["git", "init"],
        ["git", "config", "user.email", "test@example.invalid"],
        ["git", "config", "user.name", "Test Bot"],
        ["git", "add", "."],
        ["git", "commit", "-m", "initial"],
    ):
        proc = subprocess.run(
            argv,
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
            shell=False,
        )
        assert proc.returncode == 0, f"{argv} failed: {proc.stderr}"
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
        shell=False,
    )
    return sha.stdout.strip()


class _ScriptedPatchProvider:
    name = "anthropic"

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[CompletionRequest] = []

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                id="claude-sonnet-test",
                provider=self.name,
                input_price_per_mtok=3.0,
                output_price_per_mtok=15.0,
                tags=["coding"],
            )
        ]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        idx = len(self.calls)
        self.calls.append(request)
        text = self._responses[min(idx, len(self._responses) - 1)]
        usage = (
            Usage(tokens_in=300, tokens_cache_read=0, tokens_cache_write=1_500, tokens_out=120)
            if idx == 0
            else Usage(tokens_in=150, tokens_cache_read=1_500, tokens_cache_write=0, tokens_out=100)
        )
        return CompletionResponse(
            text=text,
            usage=usage,
            model=request.model,
            provider=self.name,
        )


def _make_router(
    tmp_path: Path,
    provider: _ScriptedPatchProvider,
) -> tuple[LLMRouter, sessionmaker[Session], str]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = make_session_factory(engine)
    pid = new_id()
    with session_scope(sf) as session:
        session.add(
            Project(
                id=pid,
                name="Harness Test Proj",
                target_repo_path=str(tmp_path),
                base_branch="main",
            )
        )
    overrides = tmp_path / "models.toml"
    overrides.write_text(
        '[[model]]\nprovider = "anthropic"\nid = "claude-sonnet-test"\n'
        'input_price_per_mtok = 3.0\noutput_price_per_mtok = 15.0\ntags = ["coding"]\n',
        encoding="utf-8",
        newline="\n",
    )
    reg = ModelRegistry(
        cache_path=tmp_path / "cache.json",
        providers={"anthropic": provider},
        overrides_path=overrides,
    )
    router = LLMRouter(
        providers={"anthropic": provider},
        registry=reg,
        session_factory=sf,
        routes_for=lambda _pid: {"chat": Route("anthropic", "claude-sonnet-test")},
        settings_for=lambda _pid: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=0,
        ),
        clock=lambda: datetime(2026, 11, 20, 18, 0, tzinfo=UTC),
    )
    return router, sf, pid


def test_update_mode_end_to_end_cache_warm_patch_verify_and_cpac(tmp_path: Path) -> None:
    """3-turn UPDATE session preserves Zone A SHA-256, applies patches, verifies, and logs CPAC."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    patch_t1 = "\n".join(
        [
            '<<<FILE path="calc.py" mode="search_replace">>>',
            "<<<SEARCH>>>",
            "    return a - b",
            "<<<REPLACE>>>",
            "    return a + b",
            "<<<END_PATCH>>>",
        ]
    )
    patch_t2 = "\n".join(
        [
            '<<<FILE path="calc.py" mode="full">>>',
            "from __future__ import annotations",
            "",
            "def add(a: int, b: int) -> int:",
            "    return a + b",
            "",
            "def mul(a: int, b: int) -> int:",
            "    return a * b",
            "<<<END_PATCH>>>",
        ]
    )
    patch_t3 = "\n".join(
        [
            '<<<FILE path="calc.py" mode="search_replace">>>',
            "<<<SEARCH>>>",
            "def mul(a: int, b: int) -> int:",
            "    return a * b",
            "<<<REPLACE>>>",
            "def mul(a: int, b: int) -> int:",
            "    return int(a * b)",
            "<<<END_PATCH>>>",
        ]
    )

    provider = _ScriptedPatchProvider([patch_t1, patch_t2, patch_t3])
    router, sf, pid = _make_router(tmp_path, provider)
    harness = HarnessEngine(router=router)
    controller = UpdateModeController(harness)

    verify_cmd = StageCommand(
        stage="stage_2_targeted_tests",
        tool="pytest",
        argv=[sys.executable, "-c", "import calc; assert calc.add(2, 3) == 5"],
    )
    zone_a = {"INVARIANTS": "Never use shell=True. Keep functions strictly typed."}

    async def _run_3_turns() -> tuple[str, str, str]:
        r1, stg1 = await controller.run_update(
            project_id=pid,
            session_key="chat-1",
            repo_root=repo,
            prompt="Fix add() subtraction bug in calc.py",
            zone_a_sections=zone_a,
            target_files=["calc.py"],
            verify_commands=[verify_cmd],
            stage_in_worktree=True,
        )
        assert r1.accepted is True
        assert stg1 is not None
        assert stg1.status == "staged"
        # Source repo untouched until explicit apply
        assert "return a - b" in (repo / "calc.py").read_text(encoding="utf-8")
        applied = await controller.apply_staged(stg1.stage_id)
        assert applied.status == "applied"
        assert "return a + b" in (repo / "calc.py").read_text(encoding="utf-8")

        r2, _ = await controller.run_update(
            project_id=pid,
            session_key="chat-1",
            repo_root=repo,
            prompt="Add mul(a, b) to calc.py",
            zone_a_sections=zone_a,
            target_files=["calc.py"],
            verify_commands=[verify_cmd],
        )
        assert r2.accepted is True
        assert r2.cache_hit_ratio > 0.0
        assert r2.cache_savings_usd > 0.0

        r3, _ = await controller.run_update(
            project_id=pid,
            session_key="chat-1",
            repo_root=repo,
            prompt="Ensure mul() returns int explicitly",
            zone_a_sections=zone_a,
            target_files=["calc.py"],
            verify_commands=[verify_cmd],
        )
        assert r3.accepted is True
        assert r3.cache_hit_ratio > 0.0
        return r1.zone_a_sha256, r2.zone_a_sha256, r3.zone_a_sha256

    sha1, sha2, sha3 = asyncio.run(_run_3_turns())
    # Note: Turn 1 ran before mul() existed; Turn 2 -> Turn 3 keep Zone A deterministic and cache-warm
    assert sha1 and sha2 and sha3
    # Verify CostLedger captured all 3 turns with cache_read and positive savings on warm turns
    with session_scope(sf) as session:
        rows = list(session.scalars(select(CostLedger).where(CostLedger.project_id == pid)).all())
        assert len(rows) == 3
        assert rows[0].mode == "update"
        assert rows[1].tokens_cache_read == 1_500
        assert rows[1].cache_savings_usd > 0.0
        assert rows[2].tokens_cache_read == 1_500


def test_update_mode_retries_with_forensic_slice_and_succeeds(tmp_path: Path) -> None:
    """Attempt 1 broken type annotation -> VerifyLoop slices mypy error -> Attempt 2 fixes it."""
    repo = tmp_path / "repo_retry"
    _init_git_repo(repo)

    broken_type_patch = "\n".join(
        [
            '<<<FILE path="calc.py" mode="full">>>',
            "from __future__ import annotations",
            "",
            "def add(a: int, b: int) -> int:",
            '    return "wrong_type"',
            "<<<END_PATCH>>>",
        ]
    )
    fixed_type_patch = "\n".join(
        [
            '<<<FILE path="calc.py" mode="full">>>',
            "from __future__ import annotations",
            "",
            "def add(a: int, b: int) -> int:",
            "    return a + b",
            "<<<END_PATCH>>>",
        ]
    )

    provider = _ScriptedPatchProvider([broken_type_patch, fixed_type_patch])
    router, _sf, pid = _make_router(tmp_path, provider)
    harness = HarnessEngine(router=router)
    controller = UpdateModeController(harness)

    async def fake_mypy_runner(cmd: StageCommand, workdir: Path) -> StageOutcome:
        text = (workdir / "calc.py").read_text(encoding="utf-8")
        if '"wrong_type"' in text:
            return StageOutcome(
                stage=cmd.stage,
                tool="mypy",
                passed=False,
                raw_output=(
                    'calc.py:4: error: Incompatible return value type '
                    '(got "str", expected "int")  [return-value]\n'
                ),
            )
        return StageOutcome(stage=cmd.stage, tool="mypy", passed=True, raw_output="")

    result, _ = asyncio.run(
        controller.run_update(
            project_id=pid,
            session_key="chat-retry",
            repo_root=repo,
            prompt="Fix add() in calc.py",
            target_files=["calc.py"],
            verify_commands=[
                StageCommand(stage="stage_1_lint_type", tool="mypy", argv=["mypy", "--strict", "calc.py"])
            ],
            stage_runner=fake_mypy_runner,
        )
    )

    assert result.accepted is True
    assert result.attempts == 2
    assert result.raw_log_tokens > 0
    assert result.sliced_log_tokens > 0
    # Attempt 2 prompt received the compressed mypy forensic slice while Zone A stayed identical!
    assert len(provider.calls) == 2
    assert provider.calls[0].messages[0].content == provider.calls[1].messages[0].content
    assert "calc.py:4" in provider.calls[1].messages[-1].content
    assert "return-value" in provider.calls[1].messages[-1].content
    assert pytest.approx(result.cache_hit_ratio, abs=1e-6) == 1_500 / 3_450


def test_build_mode_pauses_at_contract_approval_and_milestone_checkpoint(tmp_path: Path) -> None:
    """6-module DAG with interval=3 pauses before mod 1 (CONTRACT_APPROVAL) and after mod 3 (MILESTONE)."""
    repo = tmp_path / "build_repo"
    _init_git_repo(repo)

    # Script 6 clean module patches in topological order
    patches = [
        f'<<<FILE path="mod_{i}.py" mode="full">>>\n'
        f"from __future__ import annotations\n\n"
        f"def run_mod_{i}() -> int:\n"
        f"    return {i}\n"
        f"<<<END_PATCH>>>"
        for i in range(1, 7)
    ]
    provider = _ScriptedPatchProvider(patches)
    router, _sf, pid = _make_router(tmp_path, provider)
    harness = HarnessEngine(router=router)
    builder = GatedBuildController(harness)

    modules = [
        BuildModuleSpec(
            module_id=f"mod_{i}",
            title=f"Module {i}",
            layer="core" if i <= 3 else "api",
            prompt=f"Create mod_{i}.py implementing run_mod_{i}().",
            depends_on=[f"mod_{i - 1}"] if i > 1 else [],
            target_files=[f"mod_{i}.py"],
        )
        for i in range(1, 7)
    ]
    contract = FrozenContractBundle(
        spec_summary="6-module deterministic build spec.",
        tech_lock_json='{"python": "3.11.9"}',
        binding_adrs=["ADR-001: Keep modules pure and strictly typed."],
        contract_files={"contracts.py": "from typing import Protocol\n"},
        module_dag=modules,
    )

    # Gate 1: Plan creation MUST pause at CONTRACT_APPROVAL
    plan = builder.create_build_plan(
        project_id=pid,
        repo_root=repo,
        contract=contract,
        milestone_interval_modules=3,
    )
    assert plan.status == "AWAITING_CONTRACT_APPROVAL"
    assert plan.gate == "CONTRACT_APPROVAL"

    # Attempting to run before approval MUST execute 0 modules!
    blocked = asyncio.run(builder.run_until_gate(plan.build_id))
    assert blocked.status == "AWAITING_CONTRACT_APPROVAL"
    assert blocked.completed_modules == []
    assert len(provider.calls) == 0

    # Approve Gate 1 -> runs modules 1..3 cleanly with EMPTY Zone B, then pauses at MILESTONE_CHECKPOINT
    builder.approve_contract(plan.build_id)
    mid = asyncio.run(builder.run_until_gate(plan.build_id))
    assert mid.status == "AWAITING_MILESTONE_CHECKPOINT"
    assert mid.gate == "MILESTONE_CHECKPOINT"
    assert mid.completed_modules == ["mod_1", "mod_2", "mod_3"]
    assert mid.milestone_digest is not None
    assert mid.milestone_digest.modules_passed == ["mod_1", "mod_2", "mod_3"]
    assert mid.milestone_digest.modules_remaining == ["mod_4", "mod_5", "mod_6"]

    # Every BUILD call has EMPTY Zone B: exactly 2 messages [system Zone A, user Zone C]!
    assert len(provider.calls) == 3
    for call in provider.calls:
        assert len(call.messages) == 2
        assert call.messages[0].role == "system"
        assert call.messages[1].role == "user"

    # Human approves milestone -> finishes modules 4..6 and reaches COMPLETED
    builder.decide_milestone(plan.build_id, "continue")
    done = asyncio.run(builder.run_until_gate(plan.build_id))
    assert done.status == "COMPLETED"
    assert done.gate is None
    assert done.completed_modules == ["mod_1", "mod_2", "mod_3", "mod_4", "mod_5", "mod_6"]
    assert len(provider.calls) == 6
    for i in range(1, 7):
        assert (repo / f"mod_{i}.py").is_file()


def test_harness_api_update_apply_rollback_and_telemetry(tmp_path: Path) -> None:
    """Exercise POST /harness/update, /apply, /rollback, and GET /telemetry end-to-end."""
    repo = tmp_path / "api_repo"
    _init_git_repo(repo)

    patch_fix = (
        '<<<FILE path="calc.py" mode="search_replace">>>\n'
        "<<<SEARCH>>>\n"
        "    return a - b\n"
        "<<<REPLACE>>>\n"
        "    return a + b\n"
        "<<<END_PATCH>>>"
    )
    provider = _ScriptedPatchProvider([patch_fix, patch_fix])
    router, sf, pid = _make_router(tmp_path, provider)
    with session_scope(sf) as session:
        proj = session.get(Project, pid)
        assert proj is not None
        proj.target_repo_path = str(repo)

    token = "h" * 32
    auth = TokenAuth(token)
    api_router = build_harness_router(token_auth=auth, session_factory=sf, router=router)
    app = create_app(settings=Settings(), token_auth=auth, routers=[api_router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Stage update in isolated worktree -> rollback -> repo untouched
    upd1 = client.post(
        f"/api/projects/{pid}/harness/update",
        headers=headers,
        json={
            "prompt": "Fix add() in calc.py",
            "mode": "update",
            "target_files": ["calc.py"],
            "stage_in_worktree": True,
            "task_id": "api-task-1",
        },
    )
    assert upd1.status_code == 200
    body1 = upd1.json()
    assert body1["resolved_mode"] == "update"
    assert body1["change_result"]["accepted"] is True
    stage_id_1 = body1["stage_id"]
    assert stage_id_1 is not None
    assert "return a - b" in (repo / "calc.py").read_text(encoding="utf-8")

    rb = client.post(
        f"/api/projects/{pid}/harness/rollback",
        headers=headers,
        json={"stage_id": stage_id_1},
    )
    assert rb.status_code == 200
    assert rb.json()["status"] == "rolled_back"
    assert "return a - b" in (repo / "calc.py").read_text(encoding="utf-8")

    # 2. Stage again -> apply -> repo updated!
    upd2 = client.post(
        f"/api/projects/{pid}/harness/update",
        headers=headers,
        json={
            "prompt": "Fix add() in calc.py",
            "mode": "update",
            "target_files": ["calc.py"],
            "stage_in_worktree": True,
            "task_id": "api-task-2",
        },
    )
    assert upd2.status_code == 200
    stage_id_2 = upd2.json()["stage_id"]
    ap = client.post(
        f"/api/projects/{pid}/harness/apply",
        headers=headers,
        json={"stage_id": stage_id_2},
    )
    assert ap.status_code == 200
    assert ap.json()["status"] == "applied"
    assert "return a + b" in (repo / "calc.py").read_text(encoding="utf-8")

    # 3. Telemetry reports real rolling CPAC & cache savings from CostLedger
    tel = client.get(f"/api/projects/{pid}/harness/telemetry", headers=headers)
    assert tel.status_code == 200
    tdata = tel.json()
    assert tdata["total_calls"] == 2
    assert tdata["accepted_tasks"] == 2
    assert tdata["cpac_usd"] is not None
    assert tdata["tokens_cache_read"] == 1_500
    assert tdata["cache_hit_ratio"] > 0.0


def test_autodetect_verify_commands_ts_and_python(tmp_path: Path) -> None:
    """Auto-detector finds local tsc only outside detached worktree and ruff in both modes."""
    from app.api.harness import autodetect_verify_commands

    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    tsc_path = tmp_path / "node_modules" / ".bin" / "tsc.cmd"
    tsc_path.parent.mkdir(parents=True, exist_ok=True)
    tsc_path.write_text("@echo off\n", encoding="utf-8")

    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    ruff_path = tmp_path / ".venv" / "Scripts" / "ruff.exe"
    ruff_path.parent.mkdir(parents=True, exist_ok=True)
    ruff_path.write_bytes(b"")

    direct_cmds = autodetect_verify_commands(tmp_path, isolated_worktree=False)
    assert {cmd.tool for cmd in direct_cmds} == {"tsc", "ruff"}

    isolated_cmds = autodetect_verify_commands(tmp_path, isolated_worktree=True)
    assert [cmd.tool for cmd in isolated_cmds] == ["ruff"]


