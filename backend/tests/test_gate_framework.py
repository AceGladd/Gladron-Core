"""Unit tests for verification pipeline gate framework, sandboxed runners, and env preparer."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.config import PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind, Severity
from app.core.errors import SecurityError, ValidationFailure
from app.core.safe_exec import ExecResult
from app.core.types import Finding
from app.git.repo import GitRepo
from app.llm.plan import ModuleView
from app.pipeline.gates.base import (
    GateContext,
    make_runner,
    run_coro_sync,
    timed,
)
from app.pipeline.stack import EnvPreparer, StackInfo, detect_stack


class FakeRunner:
    """Mock process runner recording invocations and yielding configured responses."""

    def __init__(
        self,
        returncode: int = 0,
        stderr: str = "",
        stdout: str = "",
        responses: list[int] | None = None,
    ) -> None:
        self.invocations: list[list[str]] = []
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout
        self.responses = list(responses) if responses is not None else None

    def __call__(self, args: list[str], **kwargs: Any) -> ExecResult:
        self.invocations.append(list(args))
        rc = self.responses.pop(0) if self.responses else self.returncode
        return ExecResult(
            args=tuple(args),
            returncode=rc,
            stdout=self.stdout,
            stderr=self.stderr,
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )


def test_runner_scrubs_secrets_and_passes_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sandboxed runner passes PATH but scrubs secrets like OPENAI_API_KEY and GLADRON_TOKEN."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-12345")
    monkeypatch.setenv("GLADRON_TOKEN", "gladron-token-abcde")

    runner = make_runner(cwd=tmp_path, timeout_s=10.0)
    script = (
        "import os\n"
        "print('KEY:', os.environ.get('OPENAI_API_KEY'))\n"
        "print('GLADRON:', os.environ.get('GLADRON_TOKEN'))\n"
        "print('PATH:', bool(os.environ.get('PATH')))\n"
    )
    res = runner([sys.executable, "-c", script])
    assert res.returncode == 0
    assert "KEY: None" in res.stdout
    assert "GLADRON: None" in res.stdout
    assert "PATH: True" in res.stdout


def test_runner_rejects_secret_like_extra_env(tmp_path: Path) -> None:
    """make_runner and invocation reject secret-like environment variable names."""
    # Disallowed in make_runner
    with pytest.raises(SecurityError, match="Disallowed secret-like"):
        make_runner(cwd=tmp_path, timeout_s=5.0, extra_env={"OPENAI_API_KEY": "val"})

    with pytest.raises(SecurityError, match="Disallowed secret-like"):
        make_runner(cwd=tmp_path, timeout_s=5.0, extra_env={"MY_SECRET": "val"})

    runner = make_runner(cwd=tmp_path, timeout_s=5.0)

    # Disallowed in invocation
    with pytest.raises(SecurityError, match="Disallowed secret-like"):
        runner([sys.executable, "-c", "pass"], extra_env={"GITHUB_TOKEN": "token"})

    with pytest.raises(SecurityError, match="Disallowed secret-like"):
        runner([sys.executable, "-c", "pass"], extra_env={"GLADRON_INTERNAL": "secret"})


def test_runner_timeout_enforced(tmp_path: Path) -> None:
    """Processes exceeding timeout_s are terminated with timed_out flag set."""
    runner = make_runner(cwd=tmp_path, timeout_s=0.5)
    script = "import time\ntime.sleep(10)\n"
    res = runner([sys.executable, "-c", script])
    assert res.timed_out is True
    assert res.returncode is None


def test_runner_output_cap(tmp_path: Path) -> None:
    """Runner caps output at 2 MB without deadlocking or memory exhaustion."""
    runner = make_runner(cwd=tmp_path, timeout_s=10.0)
    # Output 3 million bytes
    script = "import sys\nsys.stdout.write('X' * 3_000_000)\n"
    res = runner([sys.executable, "-c", script])
    assert res.returncode == 0
    assert res.truncated is True
    assert "[truncated" in res.stdout


def test_detect_stack_matrix(tmp_path: Path) -> None:
    """detect_stack recognizes Python-with-tools, Python-without-tools, Node-with-tsconfig, mixed, unknown."""
    py_bin = Path("/fake/python")

    # 1. Python with ruff and mypy
    p1 = tmp_path / "p1"
    p1.mkdir()
    pyproject_content = "[tool.ruff]\nline-length = 100\n[tool.mypy]\nstrict = true\n"
    (p1 / "pyproject.toml").write_text(pyproject_content, encoding="utf-8")
    s1 = detect_stack(p1, python=py_bin)
    assert s1.kind == "python"
    assert s1.python == py_bin
    assert s1.node is None
    assert len(s1.lint_cmds) == 1
    assert "ruff" in s1.lint_cmds[0]
    assert len(s1.type_cmds) == 1
    assert "mypy" in s1.type_cmds[0]
    assert len(s1.test_cmds) == 1
    assert "--junitxml={junit}" in s1.test_cmds[0]
    assert "tests/contract" in s1.contract_test_cmds[0]

    # 2. Python without ruff/mypy configs
    p2 = tmp_path / "p2"
    p2.mkdir()
    (p2 / "requirements.txt").write_text("fastapi==0.100.0\n", encoding="utf-8")
    s2 = detect_stack(p2, python=py_bin)
    assert s2.kind == "python"
    assert s2.lint_cmds == ()
    assert s2.type_cmds == ()
    assert len(s2.test_cmds) == 1

    # 3. Node with tsconfig
    p3 = tmp_path / "p3"
    p3.mkdir()
    (p3 / "package.json").write_text('{"name": "app"}', encoding="utf-8")
    (p3 / "tsconfig.json").write_text('{"compilerOptions": {}}', encoding="utf-8")
    s3 = detect_stack(p3, python=None)
    assert s3.kind == "node"
    assert s3.type_cmds == (("npx", "tsc", "--noEmit"),)
    assert s3.build_cmds == (("npm", "run", "build", "--if-present"),)
    assert any("vitest/jest" in n for n in s3.notes)

    # 4. Mixed stack
    p4 = tmp_path / "p4"
    p4.mkdir()
    (p4 / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (p4 / "package.json").write_text('{"name": "fullstack"}', encoding="utf-8")
    s4 = detect_stack(p4, python=py_bin)
    assert s4.kind == "mixed"
    assert len(s4.test_cmds) == 2  # Python pytest + Node test

    # 5. Unknown stack
    p5 = tmp_path / "p5"
    p5.mkdir()
    s5 = detect_stack(p5, python=py_bin)
    assert s5.kind == "unknown"
    assert any("No supported stack" in n for n in s5.notes)
    assert s5.test_cmds == ()


def test_custom_command_validation(tmp_path: Path) -> None:
    """detect_stack validates custom commands against shell executables and invalid placeholders."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='test'\n", encoding="utf-8")

    # Shell executable rejected (cmd.exe)
    with pytest.raises(ValidationFailure, match="shell executable"):
        detect_stack(tmp_path, python=None, custom={"lint_cmds": [["cmd.exe", "/c", "ruff check"]]})

    # Shell executable rejected (powershell)
    with pytest.raises(ValidationFailure, match="shell executable"):
        detect_stack(tmp_path, python=None, custom={"test_cmds": [["powershell", "-c", "pytest"]]})

    # Disallowed substitution token rejected
    with pytest.raises(ValidationFailure, match="invalid placeholder"):
        detect_stack(tmp_path, python=None, custom={"test_cmds": [["pytest", "--out={xml}"] ]})

    # Valid custom command override with {junit}
    valid = detect_stack(
        tmp_path,
        python=None,
        custom={"test_cmds": [["custom-test-runner", "--report={junit}"]]},
    )
    assert valid.test_cmds == (("custom-test-runner", "--report={junit}"),)


def test_env_preparer_lifecycle(tmp_path: Path) -> None:
    """EnvPreparer handles caching, key change, --only-binary pip flags, and failure propagation."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    req_file = worktree / "requirements.txt"
    req_file.write_text("pydantic==2.0\n", encoding="utf-8")

    fake_runner = FakeRunner()
    preparer = EnvPreparer(
        cache_dir=cache_dir,
        base_python=Path("/base/python"),
        runner=fake_runner,
    )

    # 1. First preparation: creates venv and runs pip
    py1, notes1 = preparer.prepare(worktree)
    assert py1 is not None
    assert any("Creating virtualenv" in n for n in notes1)

    # Inspect pip invocation
    pip_invocations = [inv for inv in fake_runner.invocations if "pip" in inv]
    assert len(pip_invocations) == 1
    pip_cmd = pip_invocations[0]
    assert "--only-binary=:all:" in pip_cmd
    assert "--no-binary" not in pip_cmd
    assert "-r" in pip_cmd

    # 2. Cache hit reuses
    py2, notes2 = preparer.prepare(worktree)
    assert py2 == py1
    assert any("Reused cached virtualenv" in n for n in notes2)

    # 3. Key changes when requirements change
    req_file.write_text("pydantic==2.1\nsqlalchemy==2.0\n", encoding="utf-8")
    py3, notes3 = preparer.prepare(worktree)
    assert py3 is not None
    assert py3 != py1
    assert any("Creating virtualenv" in n for n in notes3)

    # 4. Failing pip install returns (None, notes)
    failing_runner = FakeRunner(responses=[0, 1], stderr="No matching distribution found for mypkg")
    failing_preparer = EnvPreparer(
        cache_dir=cache_dir,
        base_python=Path("/base/python"),
        runner=failing_runner,
    )
    worktree_fail = tmp_path / "fail_worktree"
    worktree_fail.mkdir()
    (worktree_fail / "requirements.txt").write_text("mypkg==99.99\n", encoding="utf-8")
    py_fail, notes_fail = failing_preparer.prepare(worktree_fail)
    assert py_fail is None
    assert any("pip install failed" in n for n in notes_fail)

    # 5. Node installation with package-lock uses --ignore-scripts
    node_worktree = tmp_path / "node_worktree"
    node_worktree.mkdir()
    (node_worktree / "package.json").write_text('{"name": "fe"}', encoding="utf-8")
    (node_worktree / "package-lock.json").write_text('{"name": "fe", "lockfileVersion": 3}', encoding="utf-8")
    node_runner = FakeRunner()
    node_preparer = EnvPreparer(
        cache_dir=cache_dir,
        base_python=Path("/base/python"),
        runner=node_runner,
    )
    _, node_notes = node_preparer.prepare(node_worktree)
    node_invocations = [inv for inv in node_runner.invocations if "ci" in inv]
    assert len(node_invocations) == 1
    assert "--ignore-scripts" in node_invocations[0]
    assert any("npm ci --ignore-scripts" in n for n in node_notes)


def test_gate_context_and_module_view_immutability(tmp_path: Path) -> None:
    """GateContext and ModuleView are frozen and reject in-place attribute mutations."""
    mod = ModuleView(
        id="mod-01",
        order_index=1,
        title="Auth Core",
        kind=ModuleKind.FEATURE,
        description="Core auth module",
        acceptance_criteria=("login works",),
    )
    attr_name = "title"
    with pytest.raises(FrozenInstanceError):
        setattr(mod, attr_name, "Changed Title")

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".git").mkdir()
    repo = GitRepo(repo_dir)
    stack_info = StackInfo(
        kind="python",
        python=Path("/py"),
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(),
        contract_test_cmds=(),
        notes=(),
    )

    ctx = GateContext(
        project_id="proj-123",
        module=mod,
        attempt=1,
        worktree=tmp_path,
        base_ref="master",
        head_sha="head123456",
        settings=Settings(allowed_project_roots=[str(tmp_path)]),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=None,
        stack=stack_info,
        run=FakeRunner(),
        progress=lambda msg: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )

    field_name = "attempt"
    with pytest.raises(FrozenInstanceError):
        setattr(ctx, field_name, 2)


def test_timed_and_run_coro_sync() -> None:
    """timed helper records gate duration and run_coro_sync executes coroutines in/out of loop."""
    # 1. timed helper
    def producer() -> list[Finding]:
        return [
            Finding(
                gate=GateId.G1,
                severity=Severity.HIGH,
                rule_id="r1",
                message="Error",
                fingerprint="fp12345678",
            )
        ]

    outcome = timed(GateId.G1, producer, output="gate output excerpt")
    assert outcome.gate == GateId.G1
    assert outcome.status == GateStatus.FAILED
    assert outcome.output_excerpt == "gate output excerpt"
    assert outcome.duration_ms >= 0

    # 2. run_coro_sync outside active event loop
    async def sample_coro(value: int) -> int:
        await asyncio.sleep(0.01)
        return value * 2

    assert run_coro_sync(sample_coro(21)) == 42

    # 3. run_coro_sync inside active event loop
    async def runner_in_loop() -> int:
        return run_coro_sync(sample_coro(50))

    val = asyncio.run(runner_in_loop())
    assert val == 100
