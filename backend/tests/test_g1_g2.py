"""Unit and integration tests for G1 (build/lint/type) and G2 (tests/contract/flaky) gates."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.config import PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind, Severity
from app.core.errors import ValidationFailure
from app.core.safe_exec import ExecResult
from app.git.repo import GitRepo
from app.llm.contract_tests import ContractTestSet
from app.llm.plan import ModuleView
from app.pipeline.gates.base import GateContext, make_runner
from app.pipeline.gates.g1_build import (
    BuildGate,
    parse_generic_failure,
    parse_mypy_text,
    parse_ruff_json,
    parse_tsc_text,
)
from app.pipeline.gates.g2_tests import (
    TestsGate,
    parse_junit,
    parse_vitest_json,
)
from app.pipeline.stack import StackInfo, detect_stack


class FakeRunner:
    """Mock process runner recording invocations and yielding configured responses."""

    def __init__(
        self,
        returncode: int = 0,
        stderr: str = "",
        stdout: str = "",
        responses: list[ExecResult] | None = None,
    ) -> None:
        self.invocations: list[list[str]] = []
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout
        self.responses = list(responses) if responses is not None else None

    def __call__(self, args: list[str], **kwargs: Any) -> ExecResult:
        self.invocations.append(list(args))
        if self.responses:
            return self.responses.pop(0)
        return ExecResult(
            args=tuple(args),
            returncode=self.returncode,
            stdout=self.stdout,
            stderr=self.stderr,
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )


def _make_context(
    worktree: Path,
    stack: StackInfo,
    *,
    contract_tests: ContractTestSet | None = None,
    acceptance_criteria: tuple[str, ...] = ("Test AC",),
    runner: Any | None = None,
) -> GateContext:
    repo_dir = worktree / ".git"
    if not repo_dir.exists():
        repo_dir.mkdir(parents=True, exist_ok=True)
    repo = GitRepo(worktree)

    mod = ModuleView(
        id="mod-01",
        order_index=1,
        title="Sample Module",
        kind=ModuleKind.FEATURE,
        description="Module description",
        acceptance_criteria=acceptance_criteria,
    )

    actual_runner = runner if runner is not None else make_runner(cwd=worktree, timeout_s=30.0)

    return GateContext(
        project_id="proj-123",
        module=mod,
        attempt=1,
        worktree=worktree,
        base_ref="master",
        head_sha="head123456",
        settings=Settings(allowed_project_roots=[str(worktree)]),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=contract_tests,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=None,
        stack=stack,
        run=actual_runner,
        progress=lambda msg: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )


# ---------------------------------------------------------------------------
# Parser Fixture Tests
# ---------------------------------------------------------------------------


def test_parse_ruff_json_fixtures() -> None:
    """parse_ruff_json maps severity codes and normalizes file paths."""
    sample = """[
        {
            "code": "F401",
            "message": "'sys' imported but unused",
            "filename": "backend/app/main.py",
            "location": {"row": 4, "column": 1}
        },
        {
            "code": "E501",
            "message": "Line too long (120 > 100)",
            "filename": "backend/app/main.py",
            "location": {"row": 12, "column": 105}
        },
        {
            "code": "S101",
            "message": "Use of assert detected",
            "filename": "backend/app/main.py",
            "location": {"row": 20, "column": 5}
        }
    ]"""
    findings = parse_ruff_json(sample)
    assert len(findings) == 3

    # F401 -> HIGH (pyflakes)
    f401 = next(f for f in findings if f.rule_id == "RUFF_F401")
    assert f401.severity == Severity.HIGH
    assert f401.line == 4
    assert f401.file == "backend/app/main.py"

    # E501 -> MEDIUM (style)
    e501 = next(f for f in findings if f.rule_id == "RUFF_E501")
    assert e501.severity == Severity.MEDIUM
    assert e501.line == 12

    # S101 -> HIGH (bandit)
    s101 = next(f for f in findings if f.rule_id == "RUFF_S101")
    assert s101.severity == Severity.HIGH


def test_parse_mypy_text_fixtures() -> None:
    """parse_mypy_text extracts errors and codes while ignoring notes."""
    sample = (
        "backend/app/core.py:15: error: Incompatible types in assignment  [assignment]\n"
        "backend/app/core.py:16: note: See https://mypy.rtfd.io/ for details\n"
        "backend/app/api.py:30:10: error: Function is missing a return type annotation\n"
    )
    findings = parse_mypy_text(sample)
    assert len(findings) == 2

    assert findings[0].rule_id == "MYPY_assignment"
    assert findings[0].file == "backend/app/core.py"
    assert findings[0].line == 15
    assert findings[0].severity == Severity.HIGH

    assert findings[1].rule_id == "MYPY_error"
    assert findings[1].file == "backend/app/api.py"
    assert findings[1].line == 30
    assert findings[1].severity == Severity.HIGH


def test_parse_tsc_text_fixtures() -> None:
    """parse_tsc_text extracts TypeScript error codes and line numbers."""
    sample = (
        "src/components/App.tsx(18,5): error TS2322: Type 'number' is not assignable to type 'string'.\n"
        "src/types.ts(4,1): error TS1005: ';' expected.\n"
    )
    findings = parse_tsc_text(sample)
    assert len(findings) == 2

    assert findings[0].rule_id == "TSC_TS2322"
    assert findings[0].file == "src/components/App.tsx"
    assert findings[0].line == 18
    assert findings[0].severity == Severity.HIGH

    assert findings[1].rule_id == "TSC_TS1005"
    assert findings[1].file == "src/types.ts"
    assert findings[1].line == 4


def test_parse_generic_failure() -> None:
    """parse_generic_failure formats command exit code and redacts evidence tail."""
    f = parse_generic_failure("make build", 2, "Error: secret_key_123456789 in log")
    assert f.rule_id == "BUILD_FAILED"
    assert f.severity == Severity.HIGH
    assert "make" in f.message
    assert "2" in f.message


# ---------------------------------------------------------------------------
# G1 Integration & Degraded Tests
# ---------------------------------------------------------------------------


def test_g1_clean_repo_passes(tmp_path: Path) -> None:
    """G1 on a clean Python repository with ruff and mypy installed passes with zero findings."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[tool.ruff]\nline-length = 100\n[tool.mypy]\npython_version = '3.11'\nfiles = ['.']\n",
        encoding="utf-8",
    )
    (tmp_path / "main.py").write_text(
        "def compute_sum(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path, python=Path(sys.executable))
    ctx = _make_context(tmp_path, stack)
    outcome = BuildGate().run(ctx)

    assert outcome.gate == GateId.G1
    assert outcome.status == GateStatus.PASSED
    assert len(outcome.findings) == 0


def test_g1_with_lint_and_type_errors(tmp_path: Path) -> None:
    """G1 flags both ruff lint errors and mypy type errors with precise file/line."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[tool.ruff]\nline-length = 100\n[tool.mypy]\npython_version = '3.11'\nfiles = ['.']\n",
        encoding="utf-8",
    )
    # File has unused import (F401) and type mismatch assignment
    (tmp_path / "bad.py").write_text(
        "import os\nx: int = 'string_value'\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path, python=Path(sys.executable))
    ctx = _make_context(tmp_path, stack)
    outcome = BuildGate().run(ctx)

    assert outcome.gate == GateId.G1
    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "RUFF_F401" for f in outcome.findings)
    assert any(f.rule_id.startswith("MYPY_") for f in outcome.findings)


def test_g1_missing_tool_skipped_degraded(tmp_path: Path) -> None:
    """G1 returns SKIPPED_DEGRADED when configured tools are missing or not installed."""
    fake_runner = FakeRunner(returncode=127, stderr="No module named ruff")
    stack = StackInfo(
        kind="python",
        python=Path(sys.executable),
        node=None,
        npm=None,
        lint_cmds=((sys.executable, "-m", "ruff", "check", "."),),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(),
        contract_test_cmds=(),
        notes=(),
    )
    ctx = _make_context(tmp_path, stack, runner=fake_runner)
    outcome = BuildGate().run(ctx)

    assert outcome.status == GateStatus.SKIPPED_DEGRADED
    assert "Tool not installed" in str(outcome.degraded_reason)


# ---------------------------------------------------------------------------
# G2 JUnit & Vitest Parser Tests
# ---------------------------------------------------------------------------


def test_parse_junit_counts_and_doctype_rejection() -> None:
    """parse_junit extracts test counts and rejects unsafe DOCTYPE / ENTITY XML declarations."""
    valid_xml = """<?xml version="1.0" encoding="utf-8"?>
    <testsuites>
        <testsuite name="pytest" tests="3" errors="0" failures="1" skipped="1">
            <testcase classname="tests.test_math" name="test_add" file="tests/test_math.py" line="10"/>
            <testcase classname="tests.test_math" name="test_div" file="tests/test_math.py" line="25">
                <failure message="ZeroDivisionError: division by zero">Traceback...</failure>
            </testcase>
            <testcase classname="tests.test_math" name="test_skip" file="tests/test_math.py" line="40">
                <skipped message="reason"/>
            </testcase>
        </testsuite>
    </testsuites>"""

    failures, total, skipped = parse_junit(valid_xml)
    assert total == 3
    assert skipped == 1
    assert len(failures) == 1
    assert failures[0].nodeid == "tests/test_math.py::test_div"
    assert failures[0].line == 25
    assert "division by zero" in failures[0].message

    # Rejection of DOCTYPE
    with pytest.raises(ValidationFailure, match="disallowed DOCTYPE"):
        parse_junit("<!DOCTYPE foo [<!ELEMENT foo ANY >]><testsuites/>")

    # Rejection of ENTITY
    with pytest.raises(ValidationFailure, match="disallowed DOCTYPE"):
        parse_junit("<!entity bar 'baz'><testsuites/>")


def test_parse_vitest_json() -> None:
    """parse_vitest_json parses mock vitest report into failures, total, and skipped counts."""
    sample = """{
        "testResults": [
            {
                "name": "src/App.test.ts",
                "assertionResults": [
                    {"title": "renders header", "status": "passed"},
                    {
                        "title": "clicks button",
                        "status": "failed",
                        "failureMessages": ["AssertionError: expected false to be true"],
                        "location": {"line": 15, "column": 3}
                    },
                    {"title": "skips animation", "status": "pending"}
                ]
            }
        ]
    }"""
    failures, total, skipped = parse_vitest_json(sample)
    assert total == 3
    assert skipped == 1
    assert len(failures) == 1
    assert failures[0].nodeid == "src/App.test.ts::clicks button"
    assert failures[0].line == 15
    assert "expected false to be true" in failures[0].message


# ---------------------------------------------------------------------------
# G2 Integration & Flaky Tests
# ---------------------------------------------------------------------------


def test_g2_passing_and_failing_tests(tmp_path: Path) -> None:
    """G2 correctly flags failing tests with exact file/line and ignores passing tests."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_sample.py").write_text(
        "def test_ok():\n    assert 1 == 1\n\n"
        "def test_fail():\n    assert 1 == 2\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path, python=Path(sys.executable))
    ctx = _make_context(tmp_path, stack)
    outcome = TestsGate().run(ctx)

    assert outcome.gate == GateId.G2
    assert outcome.status == GateStatus.FAILED
    failures = [f for f in outcome.findings if f.rule_id == "G2_TEST_FAILED"]
    assert len(failures) == 1
    assert "test_fail" in str(failures[0].evidence)
    assert failures[0].file is not None
    assert "test_sample.py" in failures[0].file


def test_g2_flaky_test_mitigation(tmp_path: Path) -> None:
    """G2 re-runs failed tests once; flaky tests passing on retry are ADVISORY and gate passes."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    counter_file = tmp_path / "counter.txt"
    counter_file.write_text("0", encoding="utf-8")

    # Test fails on first run (counter == 0), then passes on second run (counter == 1)
    script = (
        f"from pathlib import Path\n"
        f"counter_path = Path(r'{counter_file}')\n"
        f"def test_flaky_service():\n"
        f"    val = int(counter_path.read_text(encoding='utf-8').strip())\n"
        f"    counter_path.write_text(str(val + 1), encoding='utf-8')\n"
        f"    if val == 0:\n"
        f"        assert False, 'Temporary network glitch'\n"
    )
    (tests_dir / "test_flaky.py").write_text(script, encoding="utf-8")

    stack = detect_stack(tmp_path, python=Path(sys.executable))
    ctx = _make_context(tmp_path, stack)
    outcome = TestsGate().run(ctx)

    # Flaky test passed on second run -> gate status PASSED!
    assert outcome.gate == GateId.G2
    assert outcome.status == GateStatus.PASSED

    # Flaky test recorded as ADVISORY finding (MEDIUM)
    flaky_findings = [f for f in outcome.findings if f.rule_id == "G2_FLAKY_TEST"]
    assert len(flaky_findings) == 1
    assert outcome.data.get("flaky") == [flaky_findings[0].evidence]


def test_g2_contract_test_failure(tmp_path: Path) -> None:
    """G2 executes contract tests separately and raises G2_CONTRACT_FAILED on violation."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    contract_dir = tmp_path / "tests" / "contract"
    contract_dir.mkdir(parents=True)
    (contract_dir / "test_api_contract.py").write_text(
        "def test_contract_spec():\n    assert False, 'Contract breached'\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path, python=Path(sys.executable))
    contract_set = ContractTestSet(files=(), module_order=1)
    ctx = _make_context(tmp_path, stack, contract_tests=contract_set)
    outcome = TestsGate().run(ctx)

    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G2_CONTRACT_FAILED" for f in outcome.findings)


def test_g2_no_tests_collected(tmp_path: Path) -> None:
    """G2 raises G2_NO_TESTS when zero tests are collected but acceptance criteria exist."""
    stack = detect_stack(tmp_path, python=Path(sys.executable))
    ctx = _make_context(tmp_path, stack, acceptance_criteria=("Must implement billing",))
    outcome = TestsGate().run(ctx)

    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G2_NO_TESTS" for f in outcome.findings)


def test_g2_runner_error(tmp_path: Path) -> None:
    """G2 flags G2_RUNNER_ERROR when test runner crashes or exits non-zero without writing JUnit XML."""
    fake_runner = FakeRunner(returncode=1, stderr="Fatal pytest crash: internal error")
    stack = StackInfo(
        kind="python",
        python=Path(sys.executable),
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=((sys.executable, "-m", "pytest", "--junitxml={junit}"),),
        contract_test_cmds=(),
        notes=(),
    )
    ctx = _make_context(tmp_path, stack, runner=fake_runner)
    outcome = TestsGate().run(ctx)

    assert outcome.status == GateStatus.FAILED
    assert any(f.rule_id == "G2_RUNNER_ERROR" for f in outcome.findings)


def test_g2_skipped_tests_finding(tmp_path: Path) -> None:
    """G2 adds G2_TESTS_SKIPPED finding when tests are marked skipped in the suite."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_skipped.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='temporarily skipped')\n"
        "def test_later():\n"
        "    pass\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path, python=Path(sys.executable))
    ctx = _make_context(tmp_path, stack)
    outcome = TestsGate().run(ctx)

    # Skipped finding is MEDIUM (non-blocking)
    assert any(f.rule_id == "G2_TESTS_SKIPPED" for f in outcome.findings)
    assert outcome.data.get("skipped") == 1
