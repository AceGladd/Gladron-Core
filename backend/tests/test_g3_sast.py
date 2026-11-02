"""Tests for verification pipeline gate G3: SAST, semgrep integration, and heuristics."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, cast

import pytest

from app.core.config import PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind, Severity
from app.core.safe_exec import ExecResult
from app.git.repo import GitRepo
from app.pipeline.devsecops import ToolStatus, degraded_message, detect_all, detect_tool
from app.pipeline.gates.base import GateContext, ModuleView, Runner
from app.pipeline.gates.g3_sast import SastGate, heuristic_scan, parse_semgrep_json
from app.pipeline.stack import StackInfo
from app.techintel.tech_lock import Component, TechLock, WindowsInfo

_RULES_YAML_PATH: Final[Path] = (
    Path(__file__).resolve().parent.parent / "app" / "pipeline" / "semgrep_rules" / "basic.yml"
)


class _FakeGit:
    """Lightweight git adapter returning explicit changed files for pipeline gate tests."""

    def __init__(self, changed: Sequence[str] = ()) -> None:
        self._changed = set(changed)

    def changed_files(self, base_ref: str, head_sha: str) -> set[str]:
        return set(self._changed)


def _make_component(name: str, pin: str) -> Component:
    return Component(
        id=name,
        kind="pypi",
        pinned=pin,
        pinned_released_at="2026-01-01T00:00:00Z",
        latest_stable=pin,
        latest_released_at="2026-01-01T00:00:00Z",
        status="stable",
        eol_date=None,
        vulns=[],
        license="MIT",
        windows=WindowsInfo(binary_artifact=False, native_build_required=False),
        rejected_newer=[],
        sources=[],
        decision="approved",
        adr=None,
    )


def _make_tech_lock(components: Sequence[Component] = ()) -> TechLock:
    return TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=list(components),
    )


def _make_context(
    worktree: Path,
    *,
    runner: Runner,
    changed: Sequence[str] = (),
    allowed_paths: Sequence[str] = ("**/*",),
    tech_lock: TechLock | None = None,
) -> GateContext:
    mod = ModuleView(
        id="mod-1",
        order_index=1,
        kind=ModuleKind.FEATURE,
        title="Sample Module",
        description="Testing G3 SAST gate",
        allowed_paths=tuple(allowed_paths),
        acceptance_criteria=("Code must be secure",),
    )
    repo = cast(GitRepo, _FakeGit(changed))
    stack = StackInfo(
        kind="python",
        python=None,
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(),
        contract_test_cmds=(),
        notes=(),
    )
    return GateContext(
        project_id="proj-g3-test",
        module=mod,
        attempt=1,
        worktree=worktree,
        base_ref="master",
        head_sha="sha123456",
        settings=Settings(allowed_project_roots=[str(worktree)]),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=tech_lock,
        stack=stack,
        run=runner,
        progress=lambda msg: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )


# ---------------------------------------------------------------------------
# Tool Detection & DevSecOps Health Tests
# ---------------------------------------------------------------------------


def test_detect_tool_version_parsing_and_success() -> None:
    """detect_tool correctly parses version numbers from the first line of output."""

    def fake_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="semgrep 1.180.0 (commit 30bb93c)\nExtra details",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        )

    status = detect_tool(
        "semgrep",
        runner=fake_runner,
        which=lambda name: "/opt/tools/semgrep",
    )
    assert status.name == "semgrep"
    assert status.available is True
    assert status.path == "/opt/tools/semgrep"
    assert status.version == "1.180.0"
    assert status.expected_version is None
    assert status.version_matches_lock is None


def test_detect_tool_lock_comparison() -> None:
    """detect_tool verifies installed versions against TechLock pinned values."""
    lock = _make_tech_lock([_make_component("semgrep", "1.180.0")])

    def runner_matching(args: Sequence[str], **kwargs: object) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="1.180.0\n",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    def runner_mismatched(args: Sequence[str], **kwargs: object) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="semgrep 1.170.0\n",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    matched = detect_tool(
        "semgrep",
        runner=runner_matching,
        lock=lock,
        which=lambda _: "/bin/semgrep",
    )
    assert matched.available is True
    assert matched.version == "1.180.0"
    assert matched.expected_version == "1.180.0"
    assert matched.version_matches_lock is True

    mismatched = detect_tool(
        "semgrep",
        runner=runner_mismatched,
        lock=lock,
        which=lambda _: "/bin/semgrep",
    )
    assert mismatched.available is True
    assert mismatched.version == "1.170.0"
    assert mismatched.expected_version == "1.180.0"
    assert mismatched.version_matches_lock is False


def test_detect_tool_missing_tool() -> None:
    """detect_tool handles missing tools cleanly without running process runner."""
    lock = _make_tech_lock([_make_component("missing_scanner", "2.0.0")])

    def failing_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        pytest.fail("Runner should not be called for missing tools")

    status = detect_tool(
        "missing_scanner",
        runner=failing_runner,
        lock=lock,
        which=lambda _: None,
    )
    assert status.name == "missing_scanner"
    assert status.available is False
    assert status.path is None
    assert status.version is None
    assert status.expected_version == "2.0.0"
    assert status.version_matches_lock is None


def test_detect_all_standard_devsecops_tools() -> None:
    """detect_all queries semgrep, gitleaks, osv-scanner, pip-audit, and npm."""

    def multi_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        cmd_str = " ".join(args)
        if "semgrep" in cmd_str:
            out = "1.180.0"
        elif "gitleaks" in cmd_str:
            out = "v8.18.2"
        elif "osv-scanner" in cmd_str:
            out = "osv-scanner version: 1.7.0"
        elif "pip_audit" in cmd_str:
            out = "pip-audit 2.7.3"
        elif "npm" in cmd_str:
            out = "10.5.0"
        else:
            out = "1.0.0"

        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout=out,
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.02,
        )

    results = detect_all(multi_runner, lock=None, which=lambda name: f"/usr/bin/{name}")
    assert set(results.keys()) == {"semgrep", "gitleaks", "osv-scanner", "pip-audit", "npm"}
    assert results["semgrep"].version == "1.180.0"
    assert results["gitleaks"].version == "8.18.2"
    assert results["osv-scanner"].version == "1.7.0"
    assert results["npm"].version == "10.5.0"


def test_degraded_message_formatting() -> None:
    """degraded_message formats the canonical guidance message."""
    msg = degraded_message("semgrep", "binary not found on system PATH")
    expected = (
        "semgrep not available: binary not found on system PATH. "
        "Install it from the tech lock version (see docs/RUNBOOK.md)."
    )
    assert msg == expected


# ---------------------------------------------------------------------------
# Semgrep JSON Parser Tests
# ---------------------------------------------------------------------------


def test_parse_semgrep_json_mapping_and_rules() -> None:
    """parse_semgrep_json extracts findings, maps severities, and derives rule ids."""
    canned_json = json.dumps(
        {
            "results": [
                {
                    "check_id": "rules.security.python-eval-exec",
                    "path": "backend\\app\\calc.py",
                    "start": {"line": 15, "col": 5},
                    "extra": {
                        "message": "Use of eval detected",
                        "severity": "ERROR",
                        "metadata": {"cwe": "CWE-95: Eval Injection"},
                        "lines": "eval(user_input)",
                    },
                },
                {
                    "check_id": "js-innerhtml-assignment",
                    "path": "frontend/src/dom.ts",
                    "start": {"line": 28, "col": 3},
                    "extra": {
                        "message": "Unsafe innerHTML assignment",
                        "severity": "WARNING",
                        "metadata": {"cwe": "CWE-79: Cross-site Scripting"},
                        "lines": "element.innerHTML = text;",
                    },
                },
                {
                    "check_id": "org.standards.style-note",
                    "path": "backend/app/style.py",
                    "start": {"line": 42, "col": 1},
                    "extra": {
                        "message": "Minor style guideline notice",
                        "severity": "INFO",
                        "metadata": {},
                        "lines": "x = 1",
                    },
                },
            ]
        }
    )

    findings = parse_semgrep_json(canned_json)
    assert len(findings) == 3

    # Check 1: ERROR -> HIGH, last segment check id, cwe appended, normalized path
    f1 = findings[0]
    assert f1.gate == GateId.G3
    assert f1.severity == Severity.HIGH
    assert f1.rule_id == "SEMGREP_python-eval-exec"
    assert f1.file == "backend/app/calc.py"
    assert f1.line == 15
    assert "CWE-95: Eval Injection" in f1.message
    assert f1.evidence == "eval(user_input)"

    # Check 2: WARNING -> MEDIUM
    f2 = findings[1]
    assert f2.severity == Severity.MEDIUM
    assert f2.rule_id == "SEMGREP_js-innerhtml-assignment"
    assert f2.file == "frontend/src/dom.ts"
    assert f2.line == 28
    assert "CWE-79: Cross-site Scripting" in f2.message

    # Check 3: INFO -> LOW
    f3 = findings[2]
    assert f3.severity == Severity.LOW
    assert f3.rule_id == "SEMGREP_style-note"
    assert f3.file == "backend/app/style.py"
    assert f3.line == 42


# ---------------------------------------------------------------------------
# Offline Semgrep Ruleset YAML Structural Validity Tests
# ---------------------------------------------------------------------------


def test_semgrep_rules_yaml_validity() -> None:
    """Verify offline basic.yml structurally contains all 9 required rules without yaml parser."""
    assert _RULES_YAML_PATH.is_file(), f"Rules file not found at {_RULES_YAML_PATH}"
    content = _RULES_YAML_PATH.read_text(encoding="utf-8")

    expected_rules = [
        "python-subprocess-shell-true",
        "python-eval-exec",
        "python-sql-string-format",
        "python-hardcoded-secret-assign",
        "python-yaml-load-unsafe",
        "python-pickle-loads",
        "js-eval",
        "js-innerhtml-assignment",
        "js-child-process-exec-concat",
    ]

    # Split into rule chunks using regex looking for '- id:'
    chunks = re.split(r"\n\s*-\s*id:\s*", content)
    # First chunk is the header ("rules:")
    rule_blocks = chunks[1:]
    assert len(rule_blocks) >= len(expected_rules)

    found_ids: set[str] = set()
    for block in rule_blocks:
        first_line = block.splitlines()[0].strip()
        rule_id = first_line.strip("\"'")
        found_ids.add(rule_id)

        # Structural check: must have message, severity, languages, metadata with cwe
        assert re.search(r"\bmessage:\s*", block) is not None, f"Rule {rule_id} missing message"
        assert re.search(r"\bseverity:\s*(ERROR|WARNING|INFO)\b", block) is not None, (
            f"Rule {rule_id} missing or invalid severity"
        )
        assert re.search(r"\blanguages:\s*", block) is not None, (
            f"Rule {rule_id} missing languages"
        )
        assert re.search(r"\bcwe:\s*[\"']?CWE-\d+", block) is not None, (
            f"Rule {rule_id} missing CWE metadata"
        )

    for exp_id in expected_rules:
        assert exp_id in found_ids, f"Required rule {exp_id} not found in basic.yml"


@pytest.mark.external
def test_semgrep_validate_external() -> None:
    """Validate basic.yml via semgrep CLI if installed on the host machine."""
    semgrep_bin = shutil.which("semgrep")
    if semgrep_bin is None:
        pytest.skip("semgrep CLI not installed on host machine")

    import subprocess  # Allowed in test when testing external integration

    proc = subprocess.run(
        [semgrep_bin, "--validate", "--config", str(_RULES_YAML_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"semgrep validation failed: {proc.stderr}\n{proc.stdout}"


# ---------------------------------------------------------------------------
# Heuristic Scanner Tests (9 Vulnerable + 5 Clean Snippets)
# ---------------------------------------------------------------------------


def test_heuristic_scan_vulnerable_snippets() -> None:
    """Verify that heuristic_scan catches all 9 distinct vulnerable snippets."""
    vuln_files: Mapping[str, str] = {
        # 1. subprocess shell=True
        "app/proc.py": "subprocess.run('echo hi', shell=True)\n",
        # 2. eval / exec
        "app/dyn.py": "result = eval('2 + 2')\n",
        # 3. SQL string formatting
        "app/db.py": "cursor.execute(f'SELECT * FROM users WHERE id = {uid}')\n",
        # 4. Hardcoded secret assignment
        "app/auth.py": "api_key = 'abcdef1234567890abcdef'\n",
        # 5. yaml.load without safe Loader
        "app/cfg.py": "data = yaml.load(payload)\n",
        # 6. pickle loads
        "app/ser.py": "obj = pickle.loads(raw_bytes)\n",
        # 7. JS eval
        "web/app.js": "const res = eval(userInput);\n",
        # 8. JS innerHTML
        "web/dom.ts": "container.innerHTML = payload;\n",
        # 9. JS child_process exec concatenation
        "web/shell.js": "child_process.exec('cat ' + fileName);\n",
    }

    findings = heuristic_scan(vuln_files)
    assert len(findings) == 9

    rule_ids = {f.rule_id for f in findings}
    expected_rule_ids = {
        "HEUR_SUBPROCESS_SHELL_TRUE",
        "HEUR_EVAL_EXEC",
        "HEUR_SQL_STRING_FORMAT",
        "HEUR_HARDCODED_SECRET",
        "HEUR_YAML_UNSAFE_LOAD",
        "HEUR_PICKLE_LOADS",
        "HEUR_JS_EVAL",
        "HEUR_JS_INNERHTML",
        "HEUR_JS_CHILD_PROCESS",
    }
    assert rule_ids == expected_rule_ids

    for f in findings:
        assert f.gate == GateId.G3
        assert f.severity == Severity.HIGH
        assert len(f.evidence) > 0
        assert len(f.evidence) <= 160


def test_heuristic_scan_clean_snippets() -> None:
    """Verify that heuristic_scan does not produce findings on clean snippets."""
    clean_files: Mapping[str, str] = {
        # 1. Safe subprocess (no shell=True)
        "app/safe_proc.py": "subprocess.run(['ls', '-la'], check=True)\n",
        # 2. Safe parameterized SQL
        "app/safe_db.py": "cursor.execute('SELECT * FROM users WHERE id = %s', (uid,))\n",
        # 3. Safe credential retrieval via environment
        "app/safe_auth.py": "api_key = os.environ.get('API_KEY', '')\n",
        # 4. Safe yaml loading
        "app/safe_cfg.py": "data = yaml.safe_load(payload)\n",
        # 5. Safe DOM textContent assignment
        "web/safe_dom.ts": "container.textContent = payload;\n",
    }

    findings = heuristic_scan(clean_files)
    assert findings == []


# ---------------------------------------------------------------------------
# SastGate Execution and Decision Tests
# ---------------------------------------------------------------------------


def test_gate_semgrep_available_with_high_finding_fails(tmp_path: Path) -> None:
    """When semgrep is available and reports HIGH findings, the gate status is FAILED."""
    py_file = tmp_path / "app.py"
    py_file.write_text("x = 1\n", encoding="utf-8")

    canned_json = json.dumps(
        {
            "results": [
                {
                    "check_id": "rules.python-eval-exec",
                    "path": "app.py",
                    "start": {"line": 1},
                    "extra": {
                        "message": "Eval call detected",
                        "severity": "ERROR",
                        "metadata": {"cwe": "CWE-95"},
                        "lines": "eval(code)",
                    },
                }
            ]
        }
    )

    def fake_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=1,
            stdout=canned_json,
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        )

    gate = SastGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="semgrep",
            path="/bin/semgrep",
            version="1.180.0",
            available=True,
            expected_version="1.180.0",
            version_matches_lock=True,
        )
    )

    ctx = _make_context(tmp_path, runner=fake_runner, changed=["app.py"])
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert len(outcome.findings) == 1
    assert outcome.findings[0].severity == Severity.HIGH
    assert outcome.findings[0].rule_id == "SEMGREP_python-eval-exec"


def test_gate_semgrep_available_with_medium_finding_passes(tmp_path: Path) -> None:
    """When semgrep is available and reports only MEDIUM findings, the gate status is PASSED."""
    ts_file = tmp_path / "view.ts"
    ts_file.write_text("elem.innerHTML = '';\n", encoding="utf-8")

    canned_json = json.dumps(
        {
            "results": [
                {
                    "check_id": "rules.js-innerhtml-assignment",
                    "path": "view.ts",
                    "start": {"line": 1},
                    "extra": {
                        "message": "Direct innerHTML assignment",
                        "severity": "WARNING",
                        "metadata": {"cwe": "CWE-79"},
                        "lines": "elem.innerHTML = ''",
                    },
                }
            ]
        }
    )

    def fake_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout=canned_json,
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        )

    gate = SastGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="semgrep",
            path="/bin/semgrep",
            version="1.180.0",
            available=True,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, runner=fake_runner, changed=["view.ts"])
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert len(outcome.findings) == 1
    assert outcome.findings[0].severity == Severity.MEDIUM


def test_gate_runner_error_yields_g3_runner_error(tmp_path: Path) -> None:
    """Unexpected exit codes or execution crashes create G3_RUNNER_ERROR findings and fail."""
    py_file = tmp_path / "app.py"
    py_file.write_text("x = 1\n", encoding="utf-8")

    def error_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=2,
            stdout="",
            stderr="Semgrep internal engine core dump error",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        )

    gate = SastGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="semgrep",
            path="/bin/semgrep",
            version="1.180.0",
            available=True,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, runner=error_runner, changed=["app.py"])
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert len(outcome.findings) == 1
    assert outcome.findings[0].rule_id == "G3_RUNNER_ERROR"
    assert outcome.findings[0].severity == Severity.HIGH


def test_gate_semgrep_missing_vulnerable_code_fails_heuristics(tmp_path: Path) -> None:
    """When semgrep is missing and vulnerable code exists, heuristic findings fail the gate."""
    vuln_file = tmp_path / "proc.py"
    vuln_file.write_text("subprocess.run('ls', shell=True)\n", encoding="utf-8")

    def runner_not_called(args: Sequence[str], **kwargs: object) -> ExecResult:
        pytest.fail("Runner should not be called when semgrep is unavailable")

    gate = SastGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="semgrep",
            path=None,
            version=None,
            available=False,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, runner=runner_not_called, changed=["proc.py"])
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert len(outcome.findings) == 1
    assert outcome.findings[0].rule_id == "HEUR_SUBPROCESS_SHELL_TRUE"
    tool_info = outcome.data.get("tool")
    assert isinstance(tool_info, dict)
    assert tool_info.get("available") is False


def test_gate_semgrep_missing_clean_code_skipped_degraded(tmp_path: Path) -> None:
    """When semgrep is missing and code is clean, gate outcome is SKIPPED_DEGRADED (never PASSED)."""
    clean_file = tmp_path / "clean.py"
    clean_file.write_text("x = 42\n", encoding="utf-8")

    def runner_not_called(args: Sequence[str], **kwargs: object) -> ExecResult:
        pytest.fail("Runner should not be called when semgrep is unavailable")

    gate = SastGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="semgrep",
            path=None,
            version=None,
            available=False,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, runner=runner_not_called, changed=["clean.py"])
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.SKIPPED_DEGRADED
    assert outcome.degraded_reason is not None
    assert "semgrep not available" in outcome.degraded_reason
    tool_info = outcome.data.get("tool")
    assert isinstance(tool_info, dict)
    assert tool_info.get("available") is False


def test_gate_file_batching_250_files_makes_3_calls(tmp_path: Path) -> None:
    """Verifies that 250 files are chunked into 100-file batches resulting in 3 runner calls."""
    changed_names: list[str] = []
    for i in range(250):
        name = f"module_{i}.py"
        (tmp_path / name).write_text(f"x = {i}\n", encoding="utf-8")
        changed_names.append(name)

    call_count = 0
    batch_sizes: list[int] = []

    def counting_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        nonlocal call_count
        call_count += 1
        # Calculate how many scanned files were passed in the command line
        files_in_cmd = [a for a in args if a.endswith(".py")]
        batch_sizes.append(len(files_in_cmd))
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout='{"results": []}',
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    gate = SastGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="semgrep",
            path="/bin/semgrep",
            version="1.180.0",
            available=True,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, runner=counting_runner, changed=changed_names)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert call_count == 3
    assert batch_sizes == [100, 100, 50]


def test_gate_non_code_files_ignored(tmp_path: Path) -> None:
    """Only files with code suffixes are scanned; documentation and config are ignored."""
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Doc\n", encoding="utf-8")
    (tmp_path / "package.json").write_text('{"name": "test"}\n', encoding="utf-8")
    (tmp_path / "data.csv").write_text("col1,col2\n1,2\n", encoding="utf-8")
    (tmp_path / "config.toml").write_text("[section]\nkey = 1\n", encoding="utf-8")

    passed_files: list[str] = []

    def capturing_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        passed_files.extend(
            a for a in args if any(a.endswith(ext) for ext in [".py", ".md", ".json", ".csv", ".toml"])
        )
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout='{"results": []}',
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    gate = SastGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="semgrep",
            path="/bin/semgrep",
            version="1.180.0",
            available=True,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(
        tmp_path,
        runner=capturing_runner,
        changed=["app.py", "README.md", "package.json", "data.csv", "config.toml"],
    )
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert passed_files == ["app.py"]


def test_gate_offline_mode_uses_local_rules_dir(tmp_path: Path) -> None:
    """When offline=True, SastGate passes the local rules_dir to --config."""
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    captured_config: str | None = None

    def config_capturing_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        nonlocal captured_config
        for idx, arg in enumerate(args):
            if arg == "--config" and idx + 1 < len(args):
                captured_config = args[idx + 1]
                break
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout='{"results": []}',
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    custom_rules_dir = tmp_path / "custom_semgrep_rules"
    custom_rules_dir.mkdir()

    gate = SastGate(
        offline=True,
        rules_dir=custom_rules_dir,
        tool_detector=lambda r, lk: ToolStatus(
            name="semgrep",
            path="/bin/semgrep",
            version="1.180.0",
            available=True,
            expected_version=None,
            version_matches_lock=None,
        ),
    )

    ctx = _make_context(tmp_path, runner=config_capturing_runner, changed=["app.py"])
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert captured_config == str(custom_rules_dir)
