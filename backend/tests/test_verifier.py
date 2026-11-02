"""Unit and integration tests for Verifier, gate orchestration, and verification API."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.api.verification import build_verification_router
from app.codemap.freshness import MapManager, MapResult
from app.core.auth import TokenAuth
from app.core.config import GatesPolicy, PolicyConfig, Settings
from app.core.enums import FailureClass, GateId, GateStatus, ModuleKind, Severity
from app.core.event_log import EventLog, EventRecord
from app.core.redactor import Redactor
from app.core.safe_exec import ExecResult
from app.core.types import Finding
from app.db import models_core
from app.db.base import Base
from app.db.session import make_engine, make_session_factory
from app.git.repo import GitRepo
from app.git.worktree import RepoOps
from app.llm.contract_tests import ContractTestFile, ContractTestSet
from app.main import create_app
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import Gate, GateContext, Runner
from app.pipeline.report import GateOutcome
from app.pipeline.stack import EnvPreparer
from app.pipeline.verifier import Verifier, VerifyRequest

# ---------------------------------------------------------------------------
# Test Helpers
# ---------------------------------------------------------------------------


def _init_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron")
    repo.run("config", "user.email", "gladron@example.com")
    (path / "README.md").write_text("# Repo\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")
    return repo


def _make_runner() -> Runner:
    def runner(args: Sequence[str], **kw: object) -> ExecResult:
        return ExecResult(tuple(args), 0, "", "", False, False, 0.01)

    return runner


def _make_env_preparer(tmp_path: Path) -> EnvPreparer:
    return EnvPreparer(
        cache_dir=tmp_path / "cache",
        base_python=Path(sys.executable),
        runner=_make_runner(),
        use_host_python=True,
    )


def _make_outcome(
    gid: GateId,
    status: GateStatus = GateStatus.PASSED,
    findings: Sequence[Finding] = (),
    degraded_reason: str | None = None,
) -> GateOutcome:
    return GateOutcome(
        gate=gid,
        status=status,
        findings=tuple(findings),
        duration_ms=1,
        output_excerpt="",
        degraded_reason=degraded_reason,
        data={},
    )


class SimpleGate(Gate):
    """Configurable test gate recording invocations and returning scripted outcomes."""

    def __init__(
        self,
        gate_id: GateId,
        *,
        required: bool = True,
        status: GateStatus = GateStatus.PASSED,
        findings: Sequence[Finding] = (),
        degraded_reason: str | None = None,
        crash: Exception | None = None,
        fn: Callable[[GateContext], GateOutcome] | None = None,
    ) -> None:
        self.id = gate_id
        self.required = required
        self.status = status
        self.findings = tuple(findings)
        self.degraded_reason = degraded_reason
        self.crash = crash
        self.fn = fn
        self.calls: list[GateContext] = []

    def run(self, ctx: GateContext) -> GateOutcome:
        self.calls.append(ctx)
        if self.crash is not None:
            raise self.crash
        if self.fn is not None:
            return self.fn(ctx)
        return _make_outcome(
            self.id,
            status=self.status,
            findings=self.findings,
            degraded_reason=self.degraded_reason,
        )


def _setup_db() -> tuple[sessionmaker[Session], str, str]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    pid = "proj_test"
    mid = "mod_test"
    with factory() as session:
        p = models_core.Project(id=pid, name="Test", target_repo_path="/tmp", base_branch="main")
        m = models_core.Module(
            id=mid,
            project_id=pid,
            order_index=1,
            title="Module Test",
            kind=ModuleKind.FEATURE,
            allowed_paths=["**/*"],
        )
        session.add_all([p, m])
        session.commit()
    return factory, pid, mid


# ---------------------------------------------------------------------------
# 1. Order of Gates Follows GATE_ORDER Regardless of List Order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gates_executed_in_gate_order(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()

    with factory() as session:
        att = models_core.Attempt(id="att_1", module_id=mid, number=1)
        session.add(att)
        session.commit()

    call_order: list[GateId] = []

    def make_order_gate(gid: GateId) -> SimpleGate:
        def _record_and_pass(ctx: GateContext) -> GateOutcome:
            call_order.append(gid)
            return _make_outcome(gid)

        return SimpleGate(gid, fn=_record_and_pass)

    g0 = make_order_gate(GateId.G0)
    g1 = make_order_gate(GateId.G1)
    g2 = make_order_gate(GateId.G2)
    g3 = make_order_gate(GateId.G3)

    verifier = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[g3, g0, g2, g1],  # scrambled input order
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    req = VerifyRequest(
        project_id=pid,
        module_id=mid,
        attempt_id="att_1",
        attempt=1,
        commit_sha=base_ref,
        base_ref=base_ref,
        repo_path=tmp_path / "repo",
    )
    outcome = await verifier.verify(req)
    assert outcome.passed is True
    assert call_order == [GateId.G0, GateId.G1, GateId.G2, GateId.G3]


# ---------------------------------------------------------------------------
# 2. Worktree Removed After Success, Failure, and Gate Crash
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worktree_cleanup_on_success_failure_and_crash(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()
    wt_root = tmp_path / "worktrees"

    async def run_scenario(gate: SimpleGate, att_id: str, num: int) -> None:
        with factory() as session:
            session.add(models_core.Attempt(id=att_id, module_id=mid, number=num))
            session.commit()

        v = Verifier(
            repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
            gates=[gate],
            session_factory=factory,
            brain_for=lambda p: BrainStore(tmp_path / "brain"),
            contract_tests=lambda b, o: None,
            map_manager=None,
            env_preparer=_make_env_preparer(tmp_path),
            settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
            policy_for=lambda p: PolicyConfig(),
            tech_lock_for=lambda p: None,
            worktrees_root=wt_root,
            event_log=None,
            publish=None,
        )
        req = VerifyRequest(pid, mid, att_id, num, base_ref, base_ref, tmp_path / "repo")
        await v.verify(req)
        active_subdirs = [p for p in wt_root.iterdir() if p.is_dir()]
        assert active_subdirs == []

    # Case A: Success
    await run_scenario(SimpleGate(GateId.G0, status=GateStatus.PASSED), "att_success", 1)

    # Case B: Failure
    fail_f = Finding(
        gate=GateId.G0,
        severity=Severity.HIGH,
        rule_id="FAIL",
        file=None,
        line=None,
        message="fail",
        evidence="",
        fingerprint="0" * 16,
    )
    await run_scenario(SimpleGate(GateId.G0, status=GateStatus.FAILED, findings=[fail_f]), "att_fail", 2)

    # Case C: Gate Crash
    await run_scenario(SimpleGate(GateId.G0, crash=RuntimeError("Gate crashed")), "att_crash", 3)


# ---------------------------------------------------------------------------
# 3. Crashing Gate -> VERIFIER_GATE_CRASHED and Other Gates Still Ran
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crashing_gate_yields_verifier_gate_crashed_and_others_run(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()

    with factory() as session:
        session.add(models_core.Attempt(id="att_crashing", module_id=mid, number=1))
        session.commit()

    crashing_gate = SimpleGate(GateId.G0, crash=ValueError("Simulated gate crash"))
    next_gate = SimpleGate(GateId.G3, status=GateStatus.PASSED)

    v = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[crashing_gate, next_gate],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    req = VerifyRequest(pid, mid, "att_crashing", 1, base_ref, base_ref, tmp_path / "repo")
    outcome = await v.verify(req)

    assert outcome.passed is False
    assert len(next_gate.calls) == 1
    crash_finding = next((f for f in outcome.findings if f.rule_id == "VERIFIER_GATE_CRASHED"), None)
    assert crash_finding is not None
    assert crash_finding.severity == Severity.HIGH
    assert "ValueError" in crash_finding.message


# ---------------------------------------------------------------------------
# 4. Contract Tests Re-Materialized Over Worker-Edited Copy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_contract_tests_rematerialized_over_worker_edit(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    ct_file = tmp_path / "repo" / "tests" / "contract" / "test_mod_1_core.py"
    ct_file.parent.mkdir(parents=True, exist_ok=True)
    ct_file.write_text("# WORKER TAMPERED CONTRACT TEST\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "worker tampered test")
    commit_sha = repo.rev_parse("HEAD")

    factory, pid, mid = _setup_db()
    with factory() as session:
        session.add(models_core.Attempt(id="att_ct", module_id=mid, number=1))
        session.commit()

    brain_contract_tests = ContractTestSet(
        files=(
            ContractTestFile(
                path="tests/contract/test_mod_1_core.py",
                content="# BRAIN TRUSTED CONTRACT TEST\n",
            ),
        ),
        module_order=1,
    )

    seen_content: list[str] = []

    def check_ct_gate(ctx: GateContext) -> GateOutcome:
        fpath = ctx.worktree / "tests" / "contract" / "test_mod_1_core.py"
        seen_content.append(fpath.read_text(encoding="utf-8"))
        return _make_outcome(GateId.G2)

    test_gate = SimpleGate(GateId.G2, fn=check_ct_gate)

    v = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[test_gate],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: brain_contract_tests,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    req = VerifyRequest(pid, mid, "att_ct", 1, commit_sha, commit_sha, tmp_path / "repo")
    outcome = await v.verify(req)
    assert outcome.passed is True
    assert len(seen_content) == 1
    assert seen_content[0] == "# BRAIN TRUSTED CONTRACT TEST\n"


# ---------------------------------------------------------------------------
# 5. G0 Protected-Path Violation Skips Code Executing Gates as FAILED-Unsafe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_g0_protected_path_skips_code_executing_gates_as_failed_unsafe(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()
    with factory() as session:
        session.add(models_core.Attempt(id="att_tamper", module_id=mid, number=1))
        session.commit()

    tamper_finding = Finding(
        gate=GateId.G0,
        severity=Severity.CRITICAL,
        rule_id="G0_PROTECTED_PATH",
        file="alembic.ini",
        line=1,
        message="Protected path modified",
        evidence="",
        fingerprint="0" * 16,
    )
    g0 = SimpleGate(GateId.G0, status=GateStatus.FAILED, findings=[tamper_finding])
    g1 = SimpleGate(GateId.G1, status=GateStatus.PASSED)
    g2 = SimpleGate(GateId.G2, status=GateStatus.PASSED)
    g3 = SimpleGate(GateId.G3, status=GateStatus.PASSED)

    v = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[g0, g1, g2, g3],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    req = VerifyRequest(pid, mid, "att_tamper", 1, base_ref, base_ref, tmp_path / "repo")
    outcome = await v.verify(req)

    assert outcome.passed is False
    assert len(g1.calls) == 0
    assert len(g2.calls) == 0
    assert len(g3.calls) == 1

    g1_out = next(o for o in outcome.gate_results if o.gate == GateId.G1)
    assert g1_out.status == GateStatus.FAILED
    assert g1_out.degraded_reason == "skipped: policy violation makes execution unsafe"


# ---------------------------------------------------------------------------
# 6. Strict Mode Converts Degraded -> FAILED
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_strict_mode_converts_degraded_to_failed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()

    degraded_gate = SimpleGate(
        GateId.G1,
        required=True,
        status=GateStatus.SKIPPED_DEGRADED,
        degraded_reason="compiler not installed",
    )

    # 1. Non-strict mode -> outcome remains SKIPPED_DEGRADED
    with factory() as session:
        session.add(models_core.Attempt(id="att_non_strict", module_id=mid, number=1))
        session.commit()

    v_non_strict = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[degraded_gate],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(gates=GatesPolicy(strict_mode=False)),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )
    req1 = VerifyRequest(pid, mid, "att_non_strict", 1, base_ref, base_ref, tmp_path / "repo")
    out1 = await v_non_strict.verify(req1)
    assert out1.passed is True
    assert out1.gate_results[0].status == GateStatus.SKIPPED_DEGRADED

    # 2. Strict mode -> outcome becomes FAILED with STRICT_MODE_DEGRADED_GATE
    with factory() as session:
        session.add(models_core.Attempt(id="att_strict", module_id=mid, number=2))
        session.commit()

    v_strict = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[degraded_gate],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(gates=GatesPolicy(strict_mode=True)),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )
    req2 = VerifyRequest(pid, mid, "att_strict", 2, base_ref, base_ref, tmp_path / "repo")
    out2 = await v_strict.verify(req2)
    assert out2.passed is False
    assert out2.gate_results[0].status == GateStatus.FAILED
    strict_f = next((f for f in out2.findings if f.rule_id == "STRICT_MODE_DEGRADED_GATE"), None)
    assert strict_f is not None


# ---------------------------------------------------------------------------
# 7. Time Budget Skips Only Non-Required Gates and Reports It
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_time_budget_skips_only_advisory_gates(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()
    with factory() as session:
        session.add(models_core.Attempt(id="att_budget", module_id=mid, number=1))
        session.commit()

    req_gate = SimpleGate(GateId.G0, required=True, status=GateStatus.PASSED)
    advisory_gate = SimpleGate(GateId.G6, required=False, status=GateStatus.PASSED)

    v = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[req_gate, advisory_gate],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
        total_budget_s=0.0,
        clock=lambda: 100.0,
    )

    req = VerifyRequest(pid, mid, "att_budget", 1, base_ref, base_ref, tmp_path / "repo")
    outcome = await v.verify(req)

    assert len(req_gate.calls) == 1
    assert len(advisory_gate.calls) == 0

    g6_out = next(o for o in outcome.gate_results if o.gate == GateId.G6)
    assert g6_out.status == GateStatus.SKIPPED_DEGRADED
    assert g6_out.degraded_reason == "time budget exceeded"


# ---------------------------------------------------------------------------
# 8. Persisted GateResult Rows and Attempt Fields
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persisted_gate_results_and_attempt_fields(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()
    with factory() as session:
        session.add(models_core.Attempt(id="att_persist", module_id=mid, number=1))
        session.commit()

    f = Finding(
        gate=GateId.G0,
        severity=Severity.HIGH,
        rule_id="G0_STUB_BODY",
        file="src/a.py",
        line=1,
        message="stub detected",
        evidence="pass",
        fingerprint="abcd" * 4,
    )
    g0 = SimpleGate(GateId.G0, status=GateStatus.FAILED, findings=[f])

    v = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[g0],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    await v.verify(VerifyRequest(pid, mid, "att_persist", 1, base_ref, base_ref, tmp_path / "repo"))

    with factory() as session:
        attempt = session.get(models_core.Attempt, "att_persist")
        assert attempt is not None
        assert attempt.passed is False
        assert attempt.failure_fingerprint is not None
        assert attempt.failure_class == FailureClass.POLICY
        assert attempt.finished_at is not None

        results = session.scalars(
            select(models_core.GateResult).where(models_core.GateResult.attempt_id == "att_persist")
        ).all()
        assert len(results) == 1
        assert results[0].gate == GateId.G0
        assert results[0].status == GateStatus.FAILED
        assert len(results[0].findings_json) == 1

    # Also verify G1 build failure maps to FailureClass.CODE
    with factory() as session:
        session.add(models_core.Attempt(id="att_persist_code", module_id=mid, number=2))
        session.commit()

    f_build = Finding(
        gate=GateId.G1,
        severity=Severity.HIGH,
        rule_id="BUILD_FAILED",
        file=None,
        line=None,
        message="build failure",
        evidence="",
        fingerprint="1111" * 4,
    )
    g1 = SimpleGate(GateId.G1, status=GateStatus.FAILED, findings=[f_build])
    v_code = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[g1],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )
    await v_code.verify(VerifyRequest(pid, mid, "att_persist_code", 2, base_ref, base_ref, tmp_path / "repo"))
    with factory() as session:
        attempt_code = session.get(models_core.Attempt, "att_persist_code")
        assert attempt_code is not None
        assert attempt_code.failure_class == FailureClass.CODE


# ---------------------------------------------------------------------------
# 9. Events Emitted in Order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_events_emitted_in_order(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()
    with factory() as session:
        session.add(models_core.Attempt(id="att_events", module_id=mid, number=1))
        session.commit()

    recorded_events: list[EventRecord] = []
    event_log = EventLog(tmp_path / "event_log", Redactor())

    g0 = SimpleGate(GateId.G0, status=GateStatus.PASSED)

    v = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[g0],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=event_log,
        publish=lambda r: recorded_events.append(r),
    )

    await v.verify(VerifyRequest(pid, mid, "att_events", 1, base_ref, base_ref, tmp_path / "repo"))

    event_types = [r.type for r in recorded_events]
    assert event_types == ["gate_started", "gate_finished", "verification_finished"]


# ---------------------------------------------------------------------------
# 10. Env Scrubbing Runner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_env_scrubbing_runner(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()
    with factory() as session:
        session.add(models_core.Attempt(id="att_env", module_id=mid, number=1))
        session.commit()

    os.environ["SECRET_API_KEY"] = "super_secret_val"
    recorded_env_text: list[str] = []

    def inspect_env_gate(ctx: GateContext) -> GateOutcome:
        res = ctx.run([sys.executable, "-c", "import os; print(sorted(os.environ.keys()))"])
        recorded_env_text.append(res.stdout)
        return _make_outcome(GateId.G1)

    g1 = SimpleGate(GateId.G1, fn=inspect_env_gate)

    v = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[g1],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    await v.verify(VerifyRequest(pid, mid, "att_env", 1, base_ref, base_ref, tmp_path / "repo"))

    assert len(recorded_env_text) == 1
    assert "SECRET_API_KEY" not in recorded_env_text[0]


# ---------------------------------------------------------------------------
# 11. Map Failure Degrades Without Raising
# ---------------------------------------------------------------------------


class CrashingMapManager:
    async def build_trusted(self, project_id: str, checkout: Path, commit: str) -> MapResult:
        raise TimeoutError("Code graph calculation timed out")

    def load_graph(self, project_id: str, commit: str) -> None:
        return None


@pytest.mark.asyncio
async def test_map_failure_degrades_without_raising(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ref = repo.rev_parse("HEAD")
    factory, pid, mid = _setup_db()
    with factory() as session:
        session.add(models_core.Attempt(id="att_map", module_id=mid, number=1))
        session.commit()

    seen_graph: list[object] = []

    def check_graph_gate(ctx: GateContext) -> GateOutcome:
        seen_graph.append(ctx.graph)
        return _make_outcome(GateId.G0)

    g0 = SimpleGate(GateId.G0, fn=check_graph_gate)

    v = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=[g0],
        session_factory=factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain"),
        contract_tests=lambda b, o: None,
        map_manager=cast(MapManager, CrashingMapManager()),
        env_preparer=_make_env_preparer(tmp_path),
        settings_for=lambda p: Settings(allowed_project_roots=[str(tmp_path)]),
        policy_for=lambda p: PolicyConfig(),
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    outcome = await v.verify(VerifyRequest(pid, mid, "att_map", 1, base_ref, base_ref, tmp_path / "repo"))
    assert outcome.passed is True
    assert len(seen_graph) == 1
    assert seen_graph[0] is None


# ---------------------------------------------------------------------------
# 12. API / Verification Endpoints with Auth
# ---------------------------------------------------------------------------


def test_api_verification_endpoints_with_auth(tmp_path: Path) -> None:
    factory, pid, mid = _setup_db()
    auth = TokenAuth("valid_admin_token_value_of_32___")

    att_id = "att_api_test"
    with factory() as session:
        att = models_core.Attempt(
            id=att_id,
            module_id=mid,
            number=1,
            passed=False,
            failure_fingerprint="12345678",
            failure_class=FailureClass.CODE,
        )
        gate_res = models_core.GateResult(
            id="gr_1",
            attempt_id=att_id,
            gate=GateId.G0,
            status=GateStatus.FAILED,
            findings_json=[{
                "gate": "G0",
                "severity": "HIGH",
                "rule_id": "G0_STUB_BODY",
                "file": "src/app.py",
                "line": 10,
                "message": "Stub function found",
                "evidence": "pass",
                "fingerprint": "12345678",
            }],
            output_excerpt="Failed gate G0",
            duration_ms=45,
        )
        session.add_all([att, gate_res])
        session.commit()

    router = build_verification_router(token_auth=auth, session_factory=factory)
    settings = Settings(allowed_project_roots=[str(tmp_path)])
    app = create_app(settings=settings, token_auth=auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    headers = {"Authorization": f"Bearer {auth.token}"}

    # 1. Unauthenticated requests -> 401
    assert client.get(f"/api/projects/{pid}/modules/{mid}/attempts").status_code == 401
    assert client.get(f"/api/attempts/{att_id}/gates").status_code == 401
    assert client.get(f"/api/attempts/{att_id}/report").status_code == 401

    # 2. Authenticated list attempts -> 200
    r_att = client.get(f"/api/projects/{pid}/modules/{mid}/attempts", headers=headers)
    assert r_att.status_code == 200
    data_att = r_att.json()
    assert len(data_att) == 1
    assert data_att[0]["id"] == att_id
    assert data_att[0]["failure_class"] == "CODE"

    # 3. Authenticated list gate results -> 200
    r_gates = client.get(f"/api/attempts/{att_id}/gates", headers=headers)
    assert r_gates.status_code == 200
    data_gates = r_gates.json()
    assert len(data_gates) == 1
    assert data_gates[0]["gate"] == "G0"
    assert data_gates[0]["status"] == "FAILED"

    # 4. Authenticated get report -> 200 markdown
    r_rep = client.get(f"/api/attempts/{att_id}/report", headers=headers)
    assert r_rep.status_code == 200
    assert "text/markdown" in r_rep.headers["content-type"]
    assert "G0_STUB_BODY" in r_rep.text
    assert "Stub function found" in r_rep.text
