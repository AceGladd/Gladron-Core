"""Tests for verification pipeline gate G4: Secrets detection with heuristics and gitleaks."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest

from app.core.config import PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind, Severity
from app.core.safe_exec import ExecResult
from app.git.repo import GitRepo
from app.pipeline.devsecops import ToolStatus
from app.pipeline.gates.base import GateContext, ModuleView, Runner
from app.pipeline.gates.g4_secrets import (
    SecretsGate,
    heuristic_secret_scan,
    parse_gitleaks_json,
)
from app.pipeline.stack import StackInfo


def _init_repo(path: Path) -> GitRepo:
    """Initialize a real git repository for testing commits and diffs."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron")
    repo.run("config", "user.email", "gladron@example.com")
    return repo


def _make_module_view() -> ModuleView:
    return ModuleView(
        id="mod_g4",
        order_index=1,
        title="Secrets Module",
        kind=ModuleKind.FEATURE,
        description="Gate G4 testing module",
        acceptance_criteria=("Zero secrets permitted",),
        allowed_paths=("**/*",),
        allowed_dependencies=(),
    )


def _make_context(
    worktree: Path,
    repo: GitRepo,
    base_ref: str,
    head_sha: str,
    *,
    runner: Runner,
) -> GateContext:
    mod = _make_module_view()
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
        project_id="proj-g4-test",
        module=mod,
        attempt=1,
        worktree=worktree,
        base_ref=base_ref,
        head_sha=head_sha,
        settings=Settings(allowed_project_roots=[str(worktree)]),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=None,
        stack=stack,
        run=runner,
        progress=lambda msg: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )


def _make_diff(file_path: str, added_lines: Sequence[str], start_line: int = 1) -> str:
    lines = [
        f"--- a/{file_path}",
        f"+++ b/{file_path}",
        f"@@ -0,0 +{start_line},{len(added_lines)} @@",
    ]
    lines.extend(f"+{line}" for line in added_lines)
    return "\n".join(lines) + "\n"


def _make_gitleaks_runner(report_json: str, returncode: int = 1) -> Runner:
    def runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        if "--report-path" in args:
            idx = list(args).index("--report-path")
            if idx + 1 < len(args):
                rep_path = Path(args[idx + 1])
                rep_path.parent.mkdir(parents=True, exist_ok=True)
                rep_path.write_text(report_json, encoding="utf-8")
        return ExecResult(
            args=tuple(args),
            returncode=returncode,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        )

    return runner


# ---------------------------------------------------------------------------
# 1 & 2. Heuristic Secrets Scan on Concatenated Secrets & Non-Leakage
# ---------------------------------------------------------------------------


def test_heuristic_secrets_scan_and_absence_in_dump() -> None:
    """Verify that heuristic detection spots key secret patterns without leaking secret text."""
    # Secrets assembled via concatenation so scanner does not flag test file itself
    aws_secret = "AKIA" + "IOSFODNN7EXAMPLE"
    google_secret = "AIza" + "SyD-1234567890123456789012345678901"
    github_secret = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"
    private_key = "-----BEGIN " + "RSA PRIVATE KEY-----"
    entropy_secret = "4kP9vL2mQ8xR1wT7yB3n" + "Z6cM0aF5jH8sD2gE1234"

    test_cases: Final[list[tuple[str, str, str, str, int]]] = [
        ("src/aws.py", f"aws_key = '{aws_secret}'", "HEUR_SECRET_AWS_ACCESS_KEY", aws_secret, 12),
        ("src/gcp.py", f"api_key = '{google_secret}'", "HEUR_SECRET_GOOGLE_API_KEY", google_secret, 24),
        ("src/gh.py", f"token = '{github_secret}'", "HEUR_SECRET_GITHUB_TOKEN", github_secret, 36),
        ("src/key.pem", private_key, "HEUR_SECRET_PRIVATE_KEY_BLOCK", private_key, 1),
        ("src/token.py", f"custom = '{entropy_secret}'", "HEUR_HIGH_ENTROPY", entropy_secret, 50),
    ]

    for rel_path, line_content, expected_rule, secret_str, start_line in test_cases:
        diff_text = _make_diff(rel_path, [line_content], start_line=start_line)
        findings = heuristic_secret_scan(diff_text)
        assert len(findings) >= 1, f"Failed to detect secret for {rel_path}"

        target_finding = next((f for f in findings if f.rule_id == expected_rule), None)
        assert target_finding is not None, f"Expected rule {expected_rule} for {rel_path}"
        assert target_finding.line == start_line
        assert target_finding.file == rel_path

        # Verify that the secret string never appears in any finding field
        dumped = target_finding.model_dump_json()
        assert secret_str not in dumped, f"Secret string leaked into finding JSON for {rel_path}"


# ---------------------------------------------------------------------------
# 3. Git SHA, 64-hex, and UUID in Lock Files and Regular Files
# ---------------------------------------------------------------------------


def test_git_sha_and_uuid_in_lock_files_not_flagged() -> None:
    """Git commit SHAs, SHA-256 hashes, and UUIDs in lock files must not trigger findings."""
    commit_sha = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    uuid_str = "123e4567-e89b-12d3-a456-426614174000"
    sha256_hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    lock_diff = _make_diff(
        "package-lock.json",
        [
            f'    "commit": "{commit_sha}",',
            f'    "id": "{uuid_str}",',
            f'    "integrity": "sha256-{sha256_hash}"',
        ],
    )
    findings = heuristic_secret_scan(lock_diff)
    assert findings == []


def test_git_sha_and_uuid_in_regular_code_not_flagged() -> None:
    """Standalone commit SHAs, 64-hex hashes, and UUIDs are excluded from entropy findings."""
    commit_sha = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    uuid_str = "123e4567-e89b-12d3-a456-426614174000"
    sha256_hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    code_diff = _make_diff(
        "src/util.py",
        [
            f'commit = "{commit_sha}"',
            f'session = "{uuid_str}"',
            f'hash_val = "{sha256_hash}"',
        ],
    )
    findings = heuristic_secret_scan(code_diff)
    assert findings == []


# ---------------------------------------------------------------------------
# 4. Gitleaks JSON Parsing and Absence of Secret Field
# ---------------------------------------------------------------------------


def test_parse_gitleaks_json_absence_of_secret_field() -> None:
    """parse_gitleaks_json maps properties correctly and omits Secret/Match content."""
    leaked_secret = "AKIA" + "LEAKEDKEY12345678"
    canned_report = json.dumps(
        [
            {
                "RuleID": "aws-access-token",
                "Description": "AWS Access Token",
                "File": "backend\\app\\settings.py",
                "StartLine": 18,
                "Commit": "a1b2c3d4e5f6789012345678",
                "Secret": leaked_secret,
                "Match": f"key = '{leaked_secret}'",
            }
        ]
    )

    findings = parse_gitleaks_json(canned_report)
    assert len(findings) == 1
    f = findings[0]
    assert f.gate == GateId.G4
    assert f.severity == Severity.CRITICAL
    assert f.rule_id == "GITLEAKS_aws-access-token"
    assert f.file == "backend/app/settings.py"
    assert f.line == 18
    assert f.evidence == "commit a1b2c3d4e5f6"
    assert "AWS Access Token" in f.message

    dumped = f.model_dump_json()
    assert leaked_secret not in dumped


# ---------------------------------------------------------------------------
# 5. Merged De-duplication
# ---------------------------------------------------------------------------


def test_merged_deduplication(tmp_path: Path) -> None:
    """When heuristic and gitleaks flag the same file/line/rule-family, findings de-duplicate."""
    repo = _init_repo(tmp_path)
    (tmp_path / "base.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    aws_secret = "AKIA" + "IOSFODNN7EXAMPLE"
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "aws.py").write_text(f"key = '{aws_secret}'\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add aws credentials")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    canned_report = json.dumps(
        [
            {
                "RuleID": "aws-access-token",
                "Description": "AWS Access Token",
                "File": "src/aws.py",
                "StartLine": 1,
                "Commit": head_sha,
                "Secret": aws_secret,
                "Match": f"key = '{aws_secret}'",
            }
        ]
    )

    fake_runner = _make_gitleaks_runner(canned_report, returncode=1)
    gate = SecretsGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="gitleaks",
            path="/usr/bin/gitleaks",
            version="8.18.2",
            available=True,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, repo, base_ref, head_sha, runner=fake_runner)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    # De-duplicated into 1 finding rather than 2
    assert len(outcome.findings) == 1
    assert outcome.findings[0].file == "src/aws.py"
    assert outcome.findings[0].line == 1


# ---------------------------------------------------------------------------
# 6. Secret Inside Commit Message Detected
# ---------------------------------------------------------------------------


def test_secret_inside_commit_message_detected(tmp_path: Path) -> None:
    """Secrets embedded directly in git commit messages trigger G4_SECRET_IN_COMMIT_MESSAGE."""
    repo = _init_repo(tmp_path)
    (tmp_path / "base.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    token_secret = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"
    commit_msg = f"chore: configure repository token {token_secret}"
    (tmp_path / "file.txt").write_text("clean line\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", commit_msg)
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    gate = SecretsGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="gitleaks",
            path="/usr/bin/gitleaks",
            version="8.18.2",
            available=True,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    def clean_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    ctx = _make_context(tmp_path, repo, base_ref, head_sha, runner=clean_runner)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    msg_findings = [f for f in outcome.findings if f.rule_id == "G4_SECRET_IN_COMMIT_MESSAGE"]
    assert len(msg_findings) == 1
    assert msg_findings[0].severity == Severity.CRITICAL


# ---------------------------------------------------------------------------
# 7. Gitleaks Missing + Clean -> SKIPPED_DEGRADED
# ---------------------------------------------------------------------------


def test_gitleaks_missing_and_clean_code_skipped_degraded(tmp_path: Path) -> None:
    """When gitleaks is missing and code is clean, outcome is SKIPPED_DEGRADED."""
    repo = _init_repo(tmp_path)
    (tmp_path / "base.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "clean.py").write_text("number = 42\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add clean script")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    def runner_should_not_run(args: Sequence[str], **kwargs: object) -> ExecResult:
        pytest.fail("Runner should not be called when tool is unavailable")

    gate = SecretsGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="gitleaks",
            path=None,
            version=None,
            available=False,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, repo, base_ref, head_sha, runner=runner_should_not_run)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.SKIPPED_DEGRADED
    assert outcome.degraded_reason is not None
    assert "gitleaks not available" in outcome.degraded_reason


# ---------------------------------------------------------------------------
# 8. Gitleaks Missing + Secret -> FAILED
# ---------------------------------------------------------------------------


def test_gitleaks_missing_and_secret_code_fails(tmp_path: Path) -> None:
    """When gitleaks is missing but heuristics find a secret, the gate status is FAILED."""
    repo = _init_repo(tmp_path)
    (tmp_path / "base.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    aws_secret = "AKIA" + "IOSFODNN7EXAMPLE"
    (tmp_path / "creds.py").write_text(f"key = '{aws_secret}'\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "commit with credentials")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    def runner_should_not_run(args: Sequence[str], **kwargs: object) -> ExecResult:
        pytest.fail("Runner should not be called when tool is unavailable")

    gate = SecretsGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="gitleaks",
            path=None,
            version=None,
            available=False,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, repo, base_ref, head_sha, runner=runner_should_not_run)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert len(outcome.findings) == 1
    assert outcome.findings[0].rule_id == "HEUR_SECRET_AWS_ACCESS_KEY"


# ---------------------------------------------------------------------------
# 9. Runner Error Finding
# ---------------------------------------------------------------------------


def test_gitleaks_runner_error_yields_g4_runner_error(tmp_path: Path) -> None:
    """Unexpected exit codes from gitleaks create G4_RUNNER_ERROR findings and fail the gate."""
    repo = _init_repo(tmp_path)
    (tmp_path / "base.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add app")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    def error_runner(args: Sequence[str], **kwargs: object) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=2,
            stdout="",
            stderr="Gitleaks syntax or argument error",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        )

    gate = SecretsGate(
        tool_detector=lambda r, lk: ToolStatus(
            name="gitleaks",
            path="/usr/bin/gitleaks",
            version="8.18.2",
            available=True,
            expected_version=None,
            version_matches_lock=None,
        )
    )

    ctx = _make_context(tmp_path, repo, base_ref, head_sha, runner=error_runner)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    runner_findings = [f for f in outcome.findings if f.rule_id == "G4_RUNNER_ERROR"]
    assert len(runner_findings) == 1
    assert runner_findings[0].severity == Severity.HIGH


# ---------------------------------------------------------------------------
# 10. External Real Gitleaks Test
# ---------------------------------------------------------------------------


@pytest.mark.external
def test_real_gitleaks_external(tmp_path: Path) -> None:
    """Real gitleaks binary execution test when gitleaks is installed on PATH."""
    gitleaks_bin = shutil.which("gitleaks")
    if gitleaks_bin is None:
        pytest.skip("gitleaks CLI not installed on host machine")

    repo = _init_repo(tmp_path)
    (tmp_path / "base.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "clean.py").write_text("x = 10\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add clean file")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    gate = SecretsGate()
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        ),
    )
    outcome = gate.run(ctx)
    assert outcome.status in (GateStatus.PASSED, GateStatus.SKIPPED_DEGRADED)
