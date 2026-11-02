"""Unit and integration tests for Gate G2R (Regression shield)."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy.orm import Session, sessionmaker

from app.codemap.provider import (
    CodeGraph,
    Confidence,
    Edge,
    EdgeKind,
    Symbol,
    SymbolKind,
)
from app.core.config import PolicyConfig, Settings
from app.core.enums import GateStatus, ModuleKind, ModuleStatus, Severity
from app.core.ids import new_id
from app.core.safe_exec import ExecResult
from app.db import models_core
from app.db.base import Base
from app.db.session import make_engine, make_session_factory
from app.git.repo import GitRepo
from app.llm.contract_tests import ContractTestFile, ContractTestSet
from app.llm.plan import ModuleView
from app.pipeline.gates.base import GateContext, make_runner
from app.pipeline.gates.g2r_regression import (
    RegressionCache,
    RegressionGate,
    cache_key,
    collect_module_tests,
)
from app.pipeline.stack import StackInfo


def _init_git_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron Tester")
    repo.run("config", "user.email", "test@gladron.local")
    return repo


def _setup_project_repo(repo_dir: Path) -> GitRepo:
    repo = _init_git_repo(repo_dir)

    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)

    # Module 1: auth
    (repo_dir / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    return token == 'valid'\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_auth.py").write_text(
        "from src.auth import authenticate\n\n"
        "def test_authenticate_success() -> None:\n    assert authenticate('valid') is True\n\n"
        "def test_authenticate_failure() -> None:\n    assert authenticate('bad') is False\n",
        encoding="utf-8",
    )

    # Module 2: users (uses auth)
    (repo_dir / "src" / "users.py").write_text(
        "from src.auth import authenticate\n\n"
        "def get_user(token: str) -> str | None:\n"
        "    if authenticate(token):\n"
        "        return 'alice'\n"
        "    return None\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_users.py").write_text(
        "from src.users import get_user\n\n"
        "def test_get_user() -> None:\n    assert get_user('valid') == 'alice'\n\n"
        "def test_get_user_none() -> None:\n    assert get_user('bad') is None\n",
        encoding="utf-8",
    )

    # Module 3: reports
    (repo_dir / "src" / "reports.py").write_text(
        "def generate_report() -> str:\n    return 'summary'\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_reports.py").write_text(
        "from src.reports import generate_report\n\n"
        "def test_generate_report() -> None:\n    assert generate_report() == 'summary'\n\n"
        "def test_report_length() -> None:\n    assert len(generate_report()) > 0\n",
        encoding="utf-8",
    )

    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "test-project"\nversion = "0.1.0"\n\n'
        '[tool.pytest.ini_options]\npythonpath = ["."]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )

    repo.run("add", ".")
    repo.run("commit", "-m", "initial baseline")
    return repo


def _build_test_graph() -> CodeGraph:
    sym_auth = Symbol(
        id="sym_auth",
        name="authenticate",
        kind=SymbolKind.FUNCTION,
        file="src/auth.py",
        line_start=1,
        line_end=2,
    )
    sym_users = Symbol(
        id="sym_users",
        name="get_user",
        kind=SymbolKind.FUNCTION,
        file="src/users.py",
        line_start=3,
        line_end=7,
    )
    sym_reports = Symbol(
        id="sym_reports",
        name="generate_report",
        kind=SymbolKind.FUNCTION,
        file="src/reports.py",
        line_start=1,
        line_end=2,
    )

    edge_users_auth = Edge(
        source="sym_users",
        target="sym_auth",
        kind=EdgeKind.CALLS,
        confidence=Confidence.EXTRACTED,
        provenance="test",
    )

    return CodeGraph(
        symbols=[sym_auth, sym_users, sym_reports],
        edges=[edge_users_auth],
    )


def _setup_db(
    project_id: str,
) -> tuple[sessionmaker[Session], dict[str, models_core.Module]]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    with session_factory() as session:
        proj = models_core.Project(
            id=project_id,
            name="Test Proj",
            target_repo_path="/repo",
            base_branch="main",
        )
        session.add(proj)

        m1 = models_core.Module(
            id=new_id(),
            project_id=project_id,
            order_index=1,
            title="auth",
            kind=ModuleKind.FEATURE,
            description="auth module",
            status=ModuleStatus.PASSED,
        )
        m2 = models_core.Module(
            id=new_id(),
            project_id=project_id,
            order_index=2,
            title="users",
            kind=ModuleKind.FEATURE,
            description="users module",
            status=ModuleStatus.PASSED,
        )
        m3 = models_core.Module(
            id=new_id(),
            project_id=project_id,
            order_index=3,
            title="reports",
            kind=ModuleKind.FEATURE,
            description="reports module",
            status=ModuleStatus.PASSED,
        )
        session.add_all([m1, m2, m3])
        session.flush()

        files = [
            models_core.ModuleFile(module_id=m1.id, path="src/auth.py"),
            models_core.ModuleFile(module_id=m1.id, path="tests/test_auth.py"),
            models_core.ModuleFile(module_id=m2.id, path="src/users.py"),
            models_core.ModuleFile(module_id=m2.id, path="tests/test_users.py"),
            models_core.ModuleFile(module_id=m3.id, path="src/reports.py"),
            models_core.ModuleFile(module_id=m3.id, path="tests/test_reports.py"),
        ]
        session.add_all(files)
        session.commit()

        modules = {"mod1": m1, "mod2": m2, "mod3": m3}
        return session_factory, modules


def _make_context(
    *,
    project_id: str,
    module_id: str,
    order_index: int,
    repo_dir: Path,
    base_ref: str,
    head_sha: str,
    graph: CodeGraph | None,
    file_to_module: dict[str, str],
    contract_tests: ContractTestSet | None = None,
    runner: Any | None = None,
) -> GateContext:
    if runner is None:
        runner = make_runner(cwd=repo_dir, timeout_s=30.0)

    py_bin = sys.executable
    test_cmd = (py_bin, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml={junit}")

    stack = StackInfo(
        kind="python",
        python=Path(py_bin),
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(test_cmd,),
        contract_test_cmds=(),
        notes=(),
    )

    return GateContext(
        project_id=project_id,
        module=ModuleView(
            id=module_id,
            order_index=order_index,
            title=f"Module {order_index}",
            kind=ModuleKind.FEATURE,
            description="Current test module",
            acceptance_criteria=("AC1",),
            allowed_paths=("src/**", "tests/**"),
            allowed_dependencies=(),
        ),
        attempt=1,
        worktree=repo_dir,
        base_ref=base_ref,
        head_sha=head_sha,
        settings=Settings(allowed_project_roots=[str(repo_dir)], verify_timeout_seconds=30),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=contract_tests,
        graph=graph,
        file_to_module=file_to_module,
        allowed_dependencies=frozenset(),
        tech_lock=None,
        stack=stack,
        run=runner,
        progress=lambda msg: None,
        git=GitRepo(repo_dir),
        now=lambda: datetime.now(UTC),
    )


def test_collect_module_tests_and_cache_key() -> None:
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)

    def contract_loader(ord_idx: int) -> ContractTestSet | None:
        return None

    results = collect_module_tests(
        session_factory,
        project_id,
        exclude_module_id=modules["mod2"].id,
        contract_loader=contract_loader,
    )

    assert len(results) == 2
    assert results[0].module_id == modules["mod1"].id
    assert results[0].test_files == ("tests/test_auth.py",)
    assert results[1].module_id == modules["mod3"].id
    assert results[1].test_files == ("tests/test_reports.py",)

    key1 = cache_key(results[0], {"tests/test_auth.py": "sha1"}, {"src/auth.py": "sha2"})
    key2 = cache_key(results[0], {"tests/test_auth.py": "sha1"}, {"src/auth.py": "sha2"})
    key3 = cache_key(results[0], {"tests/test_auth.py": "sha1"}, {"src/auth.py": "sha3"})

    assert key1 == key2
    assert key1 != key3


def test_regression_cache_crud_and_bounding(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache.json"
    cache = RegressionCache(cache_file)

    assert cache.get("k1") is None
    cache.put("k1", True)
    assert cache.get("k1") is True

    cache.put("k2", False)
    assert cache.get("k2") is False

    # Corrupt file test
    cache_file.write_text("invalid json content", encoding="utf-8")
    fresh_cache = RegressionCache(cache_file)
    assert fresh_cache.get("k1") is None

    # Bounded entries test: pre-populate 5000 entries then put 1 more
    entries_cache = RegressionCache(tmp_path / "bounded.json")
    for i in range(5000):
        entries_cache._entries[f"key_{i}"] = True
    entries_cache.put("key_5000", True)
    assert entries_cache.get("key_0") is None
    assert entries_cache.get("key_5000") is True


def test_selective_blast_radius_runs_modules_1_and_2_not_3(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)
    graph = _build_test_graph()

    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    # Module 4 changes src/auth.py without breaking behavior
    (tmp_path / "repo" / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    # updated comment\n    return token == 'valid'\n",
        encoding="utf-8",
    )
    repo.run("add", "src/auth.py")
    repo.run("commit", "-m", "update auth with comment")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=graph,
        file_to_module=file_to_module,
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
        cache=RegressionCache(tmp_path / "cache.json"),
        milestone_every=5,
    )

    outcome = gate.run(ctx)
    dirty = cast(list[str], outcome.data["dirty_modules"])
    restored = cast(list[str], outcome.data["restored_modules"])
    failed = cast(list[str], outcome.data["failed_modules"])
    assert outcome.status == GateStatus.PASSED
    assert outcome.data["run_all_prior"] is False
    assert set(dirty) == {modules["mod1"].id, modules["mod2"].id}
    assert set(restored) == {modules["mod1"].id, modules["mod2"].id}
    assert failed == []
    assert modules["mod3"].id not in dirty
    assert modules["mod3"].id not in restored


def test_broken_behavior_in_module_1_produces_g2r_regression_finding(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)
    graph = _build_test_graph()

    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    # Module 4 breaks authenticate function in src/auth.py
    (tmp_path / "repo" / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    return token == 'wrong'\n",
        encoding="utf-8",
    )
    repo.run("add", "src/auth.py")
    repo.run("commit", "-m", "break auth logic")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=graph,
        file_to_module=file_to_module,
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
        cache=RegressionCache(tmp_path / "cache.json"),
        milestone_every=5,
    )

    outcome = gate.run(ctx)
    failed = cast(list[str], outcome.data["failed_modules"])
    assert outcome.status == GateStatus.FAILED
    assert modules["mod1"].id in failed

    reg_findings = [f for f in outcome.findings if f.rule_id == "G2R_REGRESSION"]
    assert len(reg_findings) > 0
    f = reg_findings[0]
    assert "You broke module 1" in f.message
    assert "test_authenticate_success" in f.message
    assert f.severity == Severity.HIGH


def test_milestone_forces_all_modules(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)
    graph = _build_test_graph()

    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    # Touch only src/reports.py
    (tmp_path / "repo" / "src" / "reports.py").write_text(
        "def generate_report() -> str:\n    # updated comment\n    return 'summary'\n",
        encoding="utf-8",
    )
    repo.run("add", "src/reports.py")
    repo.run("commit", "-m", "update reports")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    # milestone_every = 4, and order_index = 4 -> milestone triggers
    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=graph,
        file_to_module=file_to_module,
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
        cache=RegressionCache(tmp_path / "cache.json"),
        milestone_every=4,
    )

    outcome = gate.run(ctx)
    reasons = cast(list[str], outcome.data["reasons"])
    restored = cast(list[str], outcome.data["restored_modules"])
    assert outcome.status == GateStatus.PASSED
    assert outcome.data["run_all_prior"] is True
    assert "milestone: run all prior" in reasons
    # All 3 modules ran and passed
    assert set(restored) == {
        modules["mod1"].id,
        modules["mod2"].id,
        modules["mod3"].id,
    }


def test_graph_none_forces_all_modules_with_g2r_wide_radius(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)

    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    (tmp_path / "repo" / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    # comment for graph none\n    return token == 'valid'\n",
        encoding="utf-8",
    )
    repo.run("add", "src/auth.py")
    repo.run("commit", "-m", "re-commit auth")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=None,  # Stale / missing graph
        file_to_module=file_to_module,
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
        cache=RegressionCache(tmp_path / "cache.json"),
        milestone_every=10,
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert outcome.data["run_all_prior"] is True

    wide_findings = [f for f in outcome.findings if f.rule_id == "G2R_WIDE_RADIUS"]
    assert len(wide_findings) == 1
    assert wide_findings[0].severity == Severity.MEDIUM


def test_cache_hits_and_failure_not_cached(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)
    graph = _build_test_graph()

    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    (tmp_path / "repo" / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    # comment for graph none\n    return token == 'valid'\n",
        encoding="utf-8",
    )
    repo.run("add", "src/auth.py")
    repo.run("commit", "-m", "clean auth")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=graph,
        file_to_module=file_to_module,
    )

    cache = RegressionCache(tmp_path / "cache.json")
    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
        cache=cache,
        milestone_every=10,
    )

    # Run 1: cold cache
    out1 = gate.run(ctx)
    assert out1.status == GateStatus.PASSED
    assert out1.data["cache_hits"] == 0

    # Run 2: identical commit -> cache hits for modules 1 and 2
    out2 = gate.run(ctx)
    assert out2.status == GateStatus.PASSED
    assert out2.data["cache_hits"] == 2

    # Now test failing result:
    (tmp_path / "repo" / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    return False\n",
        encoding="utf-8",
    )
    repo.run("add", "src/auth.py")
    repo.run("commit", "-m", "failing auth")
    head_sha_fail = repo.run("rev-parse", "HEAD").stdout.strip()

    ctx_fail = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha_fail,
        graph=graph,
        file_to_module=file_to_module,
    )

    out_fail1 = gate.run(ctx_fail)
    assert out_fail1.status == GateStatus.FAILED
    assert out_fail1.data["cache_hits"] == 0

    # Run again on failing commit: cached failure must NOT be reused as pass
    out_fail2 = gate.run(ctx_fail)
    assert out_fail2.status == GateStatus.FAILED
    assert out_fail2.data["cache_hits"] == 0


def test_contract_tests_rematerialized_catches_regression(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)
    graph = _build_test_graph()

    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    # Contract test for Module 1 requiring that token 'admin' is rejected
    m1_contract = ContractTestSet(
        files=(
            ContractTestFile(
                path="tests/contract/test_mod_1_contract.py",
                content=(
                    "from src.auth import authenticate\n\n"
                    "def test_admin_forbidden() -> None:\n"
                    "    assert authenticate('admin') is False\n"
                ),
            ),
        ),
        module_order=1,
    )

    # Current module's contract tests (Module 4)
    m4_contract = ContractTestSet(
        files=(
            ContractTestFile(
                path="tests/contract/test_mod_4_contract.py",
                content="def test_m4_contract() -> None:\n    assert True\n",
            ),
        ),
        module_order=4,
    )

    # Module 4 changes src/auth.py to accept 'admin' (project tests pass, contract test fails!)
    (tmp_path / "repo" / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    return token in ('valid', 'admin')\n",
        encoding="utf-8",
    )
    repo.run("add", "src/auth.py")
    repo.run("commit", "-m", "allow admin in auth")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=graph,
        file_to_module=file_to_module,
        contract_tests=m4_contract,
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: m1_contract if ord_idx == 1 else None,
        cache=RegressionCache(tmp_path / "cache.json"),
        milestone_every=10,
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    reg_findings = [f for f in outcome.findings if f.rule_id == "G2R_REGRESSION"]
    assert any("test_admin_forbidden" in f.message for f in reg_findings)

    # Verify that in finally, current module's contract tests were restored
    restored_m4 = tmp_path / "repo" / "tests" / "contract" / "test_mod_4_contract.py"
    assert restored_m4.is_file()
    assert "test_m4_contract" in restored_m4.read_text(encoding="utf-8")


def test_no_prior_modules(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()

    # Empty DB with no modules
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=1,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=base_ref,
        graph=None,
        file_to_module={},
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert outcome.data.get("skipped") == "no prior modules"


def test_runner_error_handling(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)
    graph = _build_test_graph()

    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    (tmp_path / "repo" / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    # comment for graph none\n    return token == 'valid'\n",
        encoding="utf-8",
    )
    repo.run("add", "src/auth.py")
    repo.run("commit", "-m", "touch auth")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    def failing_runner(args: list[str], **kw: Any) -> ExecResult:
        return ExecResult(
            tuple(args), 2, "", "Syntax error in runner", False, False, 0.01
        )

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=graph,
        file_to_module=file_to_module,
        runner=failing_runner,
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
        cache=RegressionCache(tmp_path / "cache.json"),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    runner_errs = [f for f in outcome.findings if f.rule_id == "G2R_RUNNER_ERROR"]
    assert len(runner_errs) > 0


def test_restored_and_dirty_lists_and_db_unchanged(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)

    # Set module 2 to DIRTY in DB beforehand
    with session_factory() as session:
        m2_db = session.get(models_core.Module, modules["mod2"].id)
        assert m2_db is not None
        m2_db.status = ModuleStatus.DIRTY
        session.commit()

    graph = _build_test_graph()
    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    # Module 4 touches src/auth.py
    (tmp_path / "repo" / "src" / "auth.py").write_text(
        "def authenticate(token: str) -> bool:\n    # comment for graph none\n    return token == 'valid'\n",
        encoding="utf-8",
    )
    repo.run("add", "src/auth.py")
    repo.run("commit", "-m", "update auth cleanly")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=graph,
        file_to_module=file_to_module,
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
        cache=RegressionCache(tmp_path / "cache.json"),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED

    dirty = cast(list[str], outcome.data["dirty_modules"])
    restored = cast(list[str], outcome.data["restored_modules"])

    # dirty_modules from plan
    assert modules["mod1"].id in dirty
    assert modules["mod2"].id in dirty

    # restored_modules contains tested modules whose tests passed
    assert modules["mod1"].id in restored
    assert modules["mod2"].id in restored

    # Database is strictly read-only for gate: m2 remains DIRTY in DB
    with session_factory() as session:
        m2_after = session.get(models_core.Module, modules["mod2"].id)
        assert m2_after is not None
        assert m2_after.status == ModuleStatus.DIRTY


def test_changed_file_with_unknown_ownership_triggers_wide_radius(tmp_path: Path) -> None:
    repo = _setup_project_repo(tmp_path / "repo")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()
    project_id = new_id()
    session_factory, modules = _setup_db(project_id)
    graph = _build_test_graph()

    file_to_module = {
        "src/auth.py": modules["mod1"].id,
        "tests/test_auth.py": modules["mod1"].id,
        "src/users.py": modules["mod2"].id,
        "tests/test_users.py": modules["mod2"].id,
        "src/reports.py": modules["mod3"].id,
        "tests/test_reports.py": modules["mod3"].id,
    }

    # Add an unowned file src/unowned.py
    (tmp_path / "repo" / "src" / "unowned.py").write_text(
        "X = 42\n",
        encoding="utf-8",
    )
    repo.run("add", "src/unowned.py")
    repo.run("commit", "-m", "add unowned file")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    ctx = _make_context(
        project_id=project_id,
        module_id=new_id(),
        order_index=4,
        repo_dir=tmp_path / "repo",
        base_ref=base_ref,
        head_sha=head_sha,
        graph=graph,
        file_to_module=file_to_module,
    )

    gate = RegressionGate(
        session_factory=session_factory,
        contract_loader=lambda ord_idx: None,
        cache=RegressionCache(tmp_path / "cache.json"),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert outcome.data["run_all_prior"] is True
    reasons = cast(list[str], outcome.data["reasons"])
    assert any("unowned file touched: src/unowned.py" in r for r in reasons)
    wide_findings = [f for f in outcome.findings if f.rule_id == "G2R_WIDE_RADIUS"]
    assert len(wide_findings) == 1
