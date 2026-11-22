"""Closed-loop fast-first VerifyLoop with deterministic log slicing and stagnation circuit breaker."""

from __future__ import annotations

import ast
import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Final, Literal, Protocol

from pydantic import Field

from app.core.errors import GladronError
from app.core.ids import sha256_hex
from app.core.paths import resolve_within
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run_async
from app.core.types import FrozenModel
from app.harness.diff_reviewer import (
    CrossModelDiffReviewer,
    DiffReviewPolicy,
    ReviewCandidateModel,
    ReviewIssue,
    ReviewVerdict,
)
from app.patcher.adaptive import (
    FilePatch,
    PatchApplyError,
    SyntaxValidationError,
    apply_patch_text,
    apply_patches,
    validate_syntax,
)
from app.pipeline.log_slicer import (
    DEFAULT_MAX_SLICED_TOKENS,
    SlicedLog,
    ToolHint,
    slice_verification_log,
)

HaltReason = Literal[
    "passed",
    "stagnation_circuit_breaker",
    "max_attempts_reached",
    "patch_apply_exhausted",
    "review_rejected",
]

StageName = Literal[
    "stage_0_syntax_stubs",
    "stage_1_lint_type",
    "stage_2_targeted_tests",
    "stage_3_security",
]

_STUB_MARKER_RE: Final[re.Pattern[str]] = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")
_PRAGMA_RE: Final[re.Pattern[str]] = re.compile(r"stubcheck:\s*allow\([^)]{10,}\)")

_VERIFY_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    *DEFAULT_ENV_ALLOWLIST,
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "HOME",
)


class StageCommand(FrozenModel):
    """Single deterministic verification command belonging to one VerifyLoop stage."""

    stage: StageName
    tool: ToolHint = "auto"
    argv: list[str] = Field(min_length=1)
    timeout_s: float = Field(default=120.0, gt=0.0, le=1800.0)


class StageOutcome(FrozenModel):
    """Raw outcome of running one verification stage."""

    stage: StageName
    tool: ToolHint
    passed: bool
    raw_output: str = ""


class PatchAttemptRequest(FrozenModel):
    """Compact feedback payload passed to a PatchProducer on each VerifyLoop attempt."""

    attempt: int = Field(ge=1)
    previous_error_slice: str | None = None
    previous_patch_error: str | None = None
    changed_files: list[str] = Field(default_factory=list)


class PatchAttemptOutput(FrozenModel):
    """Patch batch emitted by a PatchProducer for one attempt."""

    patches: list[FilePatch] = Field(default_factory=list)
    patch_text: str | None = None
    author_provider: str = "unknown"
    author_model: str = "unknown"


class VerifyLoopConfig(FrozenModel):
    """Configuration for fast-first verification stages, retries, and circuit breaker."""

    max_attempts: int = Field(default=3, ge=1, le=10)
    max_sliced_tokens: int = Field(default=DEFAULT_MAX_SLICED_TOKENS, ge=100, le=4_000)
    stage_timeout_s: float = Field(default=120.0, gt=0.0, le=1800.0)
    enable_stagnation_breaker: bool = True
    run_builtin_stage0: bool = True


class VerificationHaltReport(FrozenModel):
    """Structured final telemetry and verdict from a VerifyLoop run."""

    passed: bool
    halted_reason: HaltReason
    attempts: int = Field(ge=0)
    patch_apply_failures: int = Field(default=0, ge=0)
    raw_log_tokens: int = Field(default=0, ge=0)
    sliced_log_tokens: int = Field(default=0, ge=0)
    fingerprints_seen: list[list[str]] = Field(default_factory=list)
    last_sliced_log: SlicedLog | None = None
    review_verdict: ReviewVerdict | None = None
    changed_files: list[str] = Field(default_factory=list)
    summary: str


class PatchProducer(Protocol):
    """Pluggable agent/model adapter that produces patches given compressed error feedback."""

    async def produce_patch(self, request: PatchAttemptRequest) -> PatchAttemptOutput:
        """Generate patch instructions for the current verification attempt."""
        ...


StageRunnerFn = Callable[[StageCommand, Path], Awaitable[StageOutcome]]
DiffProviderFn = Callable[[Path], Awaitable[str]]


def _is_python_stub_body(body: Sequence[ast.stmt]) -> bool:
    stmts = list(body)
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        stmts = stmts[1:]
    if not stmts:
        return True
    if len(stmts) != 1:
        return False
    only = stmts[0]
    if isinstance(only, ast.Pass):
        return True
    if isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant) and only.value.value is Ellipsis:
        return True
    if isinstance(only, ast.Raise) and only.exc is not None:
        exc = only.exc.func if isinstance(only.exc, ast.Call) else only.exc
        return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
    return False


def _check_python_stubs_fast(rel_path: str, content: str) -> list[str]:
    """Fast in-process AST/marker check mirroring scripts/check_stubs.py on changed Python files."""
    violations: list[str] = []
    lines = content.splitlines()
    for line_no, raw in enumerate(lines, start=1):
        if "#" in raw and not _PRAGMA_RE.search(raw):
            comment = raw.split("#", 1)[1]
            if _STUB_MARKER_RE.search(comment):
                violations.append(f"{rel_path}:{line_no}: error: Stub marker in comment [STUB_MARKER]")

    try:
        tree = ast.parse(content, filename=rel_path)
    except SyntaxError as exc:
        violations.append(f"{rel_path}:{exc.lineno or 1}: error: SyntaxError: {exc.msg} [SYNTAX]")
        return violations

    exempt_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            base_names = {
                b.id if isinstance(b, ast.Name) else (b.attr if isinstance(b, ast.Attribute) else "")
                for b in node.bases
            }
            if base_names & {"Protocol", "ABC"}:
                for item in node.body:
                    exempt_nodes.add(id(item))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if id(node) in exempt_nodes:
                continue
            dec_names = {
                (d.func.id if isinstance(d, ast.Call) and isinstance(d.func, ast.Name) else "")
                or (d.id if isinstance(d, ast.Name) else "")
                or (d.attr if isinstance(d, ast.Attribute) else "")
                for d in node.decorator_list
            }
            if dec_names & {"abstractmethod", "overload"}:
                continue
            line_text = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
            if _is_python_stub_body(node.body) and not _PRAGMA_RE.search(line_text):
                violations.append(
                    f"{rel_path}:{node.lineno}: error: Function '{node.name}' has stub body [STUB_BODY]"
                )
        elif isinstance(node, ast.ExceptHandler):
            line_text = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
            if (
                len(node.body) == 1
                and isinstance(node.body[0], ast.Pass)
                and not _PRAGMA_RE.search(line_text)
            ):
                violations.append(
                    f"{rel_path}:{node.lineno}: error: Silent except handler [SILENT_EXCEPT]"
                )
    return violations


_BINARY_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        ".exe",
        ".dll",
        ".pyd",
        ".so",
        ".dylib",
        ".ico",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".pdf",
        ".zip",
        ".gz",
        ".tar",
        ".7z",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".pyc",
        ".pyo",
        ".class",
        ".bin",
        ".wasm",
    }
)


def _is_binary_file(path: Path) -> bool:
    if path.suffix.lower() in _BINARY_SUFFIXES:
        return True
    try:
        with path.open("rb") as fh:
            chunk = fh.read(4096)
        return b"\x00" in chunk
    except OSError:
        return False


def run_builtin_stage0(repo_root: Path, changed_files: Sequence[str]) -> StageOutcome:
    """Millisecond Stage 0: syntax validation + stub check across changed text files."""
    resolved_root = repo_root.resolve()
    errors: list[str] = []
    for rel in sorted(set(changed_files)):
        try:
            target = resolve_within(rel, [resolved_root])
        except GladronError as exc:
            errors.append(f"{rel}:1: error: {exc.message} [PATH_ERROR]")
            continue
        if not target.is_file() or _is_binary_file(target):
            continue
        try:
            content = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        except OSError as exc:
            errors.append(f"{rel}:1: error: Failed to read file: {exc} [IO_ERROR]")
            continue
        try:
            validate_syntax(target, content, display_path=rel)
        except SyntaxValidationError as exc:
            errors.append(f"{rel}:{exc.line or 1}: error: {exc.message} [SYNTAX]")
            continue
        if target.suffix.lower() == ".py":
            errors.extend(_check_python_stubs_fast(rel, content))

    if errors:
        return StageOutcome(
            stage="stage_0_syntax_stubs",
            tool="mypy",
            passed=False,
            raw_output="\n".join(errors),
        )
    return StageOutcome(stage="stage_0_syntax_stubs", tool="auto", passed=True, raw_output="")


async def _default_stage_runner(command: StageCommand, repo_root: Path) -> StageOutcome:
    res = await safe_run_async(
        command.argv,
        cwd=repo_root,
        timeout_s=command.timeout_s,
        env_allowlist=_VERIFY_ENV_ALLOWLIST,
    )
    combined = "\n".join(part for part in (res.stdout, res.stderr) if part).strip()
    if res.timed_out:
        cmd_str = " ".join(command.argv)
        return StageOutcome(
            stage=command.stage,
            tool=command.tool,
            passed=False,
            raw_output=f"Command timed out after {command.timeout_s:.1f}s: {cmd_str}\n{combined}",
        )
    return StageOutcome(
        stage=command.stage,
        tool=command.tool,
        passed=(res.returncode == 0),
        raw_output=combined,
    )


async def _default_git_diff(repo_root: Path) -> str:
    res = await safe_run_async(
        ["git", "diff", "HEAD"],
        cwd=repo_root,
        timeout_s=30.0,
        env_allowlist=_VERIFY_ENV_ALLOWLIST,
    )
    return res.stdout if res.returncode == 0 else ""


def _format_blocking_review_issues(issues: Sequence[ReviewIssue]) -> str:
    lines = ["Cross-model diff review REJECTED with blocking issue(s):"]
    for idx, issue in enumerate(issues, start=1):
        loc = issue.file or "<diff>"
        if issue.line is not None:
            loc = f"{loc}:{issue.line}"
        fix = f" Suggested fix: {issue.suggested_fix}" if issue.suggested_fix else ""
        lines.append(f"{idx}. [{issue.severity.upper()}] {loc}: {issue.message}{fix}")
    return "\n".join(lines)


def _review_fingerprints(issues: Sequence[ReviewIssue]) -> list[str]:
    fps: set[str] = set()
    for issue in issues:
        key = f"review|{(issue.file or '').lower()}|{issue.line or 0}|{issue.message.strip().lower()}"
        fps.add(sha256_hex(key)[:16])
    return sorted(fps) if fps else [sha256_hex("review|rejected")[:16]]


_STAGE_PRIORITY: Final[dict[StageName, int]] = {
    "stage_0_syntax_stubs": 0,
    "stage_1_lint_type": 1,
    "stage_2_targeted_tests": 2,
    "stage_3_security": 3,
}


class VerifyLoop:
    """Fast-first verification loop with log slicing, stagnation circuit breaker, and diff review."""

    def __init__(
        self,
        *,
        repo_root: Path,
        commands: Sequence[StageCommand] = (),
        config: VerifyLoopConfig | None = None,
        stage_runner: StageRunnerFn | None = None,
        diff_reviewer: CrossModelDiffReviewer | None = None,
        review_models: Sequence[ReviewCandidateModel] = (),
        review_policy: DiffReviewPolicy | None = None,
        diff_provider: DiffProviderFn | None = None,
    ) -> None:
        self._repo_root: Path = repo_root.resolve()
        self._commands: tuple[StageCommand, ...] = tuple(
            sorted(commands, key=lambda c: _STAGE_PRIORITY[c.stage])
        )
        self._config: VerifyLoopConfig = config if config is not None else VerifyLoopConfig()
        self._stage_runner: StageRunnerFn = (
            stage_runner if stage_runner is not None else _default_stage_runner
        )
        self._diff_reviewer = diff_reviewer
        self._review_models: tuple[ReviewCandidateModel, ...] = tuple(review_models)
        self._review_policy = review_policy
        self._diff_provider: DiffProviderFn = (
            diff_provider if diff_provider is not None else _default_git_diff
        )

    async def _run_stages_fast_first(self, changed_files: Sequence[str]) -> StageOutcome | None:
        """Run stages 0 -> 1 -> 2 -> 3 and return the first failing StageOutcome, or None if all pass."""
        if self._config.run_builtin_stage0 and changed_files:
            s0 = run_builtin_stage0(self._repo_root, changed_files)
            if not s0.passed:
                return s0

        for cmd in self._commands:
            outcome = await self._stage_runner(cmd, self._repo_root)
            if not outcome.passed:
                return outcome
        return None

    async def run(
        self,
        producer: PatchProducer,
        *,
        task_criteria: str = "",
        affected_signatures: Sequence[str] = (),
    ) -> VerificationHaltReport:
        """Execute patch -> verify -> slice -> optional cross-model review until pass or halt."""
        previous_error_slice: str | None = None
        previous_patch_error: str | None = None
        prev_fp_set: list[str] | None = None
        fingerprints_seen: list[list[str]] = []
        changed_files: set[str] = set()
        patch_apply_failures = 0
        raw_log_tokens = 0
        sliced_log_tokens = 0
        last_sliced: SlicedLog | None = None
        last_verdict: ReviewVerdict | None = None
        attempts_run = 0

        for attempt in range(1, self._config.max_attempts + 1):
            attempts_run = attempt
            output = await producer.produce_patch(
                PatchAttemptRequest(
                    attempt=attempt,
                    previous_error_slice=previous_error_slice,
                    previous_patch_error=previous_patch_error,
                    changed_files=sorted(changed_files),
                )
            )

            # 1. Apply patch batch atomically
            try:
                if output.patch_text is not None:
                    batch = apply_patch_text(self._repo_root, output.patch_text)
                else:
                    batch = apply_patches(self._repo_root, output.patches)
                changed_files.update(batch.applied_files)
                changed_files.update(batch.deleted_files)
                previous_patch_error = None
            except (PatchApplyError, SyntaxValidationError, GladronError) as exc:
                patch_apply_failures += 1
                fp = [sha256_hex(f"patch|{exc.code}|{exc.message.strip().lower()}")[:16]]
                fingerprints_seen.append(fp)
                if self._config.enable_stagnation_breaker and prev_fp_set is not None and fp == prev_fp_set:
                    return VerificationHaltReport(
                        passed=False,
                        halted_reason="stagnation_circuit_breaker",
                        attempts=attempts_run,
                        patch_apply_failures=patch_apply_failures,
                        raw_log_tokens=raw_log_tokens,
                        sliced_log_tokens=sliced_log_tokens,
                        fingerprints_seen=fingerprints_seen,
                        last_sliced_log=last_sliced,
                        review_verdict=last_verdict,
                        changed_files=sorted(changed_files),
                        summary=(
                            f"Halted at attempt {attempts_run}: repeated patch/syntax error "
                            f"fingerprint {fp}."
                        ),
                    )
                prev_fp_set = fp
                previous_patch_error = exc.message
                previous_error_slice = None
                continue

            # 2. Run fastest-fail-first verification stages
            failed_stage = await self._run_stages_fast_first(sorted(changed_files))
            if failed_stage is not None:
                sliced = slice_verification_log(
                    failed_stage.raw_output,
                    tool=failed_stage.tool,
                    repo_root=self._repo_root,
                    max_tokens=self._config.max_sliced_tokens,
                )
                last_sliced = sliced
                raw_log_tokens += sliced.raw_tokens
                sliced_log_tokens += sliced.sliced_tokens

                fp_set = (
                    sorted(set(sliced.fingerprints))
                    if sliced.fingerprints
                    else [sha256_hex(f"{failed_stage.stage}|{failed_stage.raw_output.strip()}")[:16]]
                )
                fingerprints_seen.append(fp_set)

                if (
                    self._config.enable_stagnation_breaker
                    and prev_fp_set is not None
                    and fp_set == prev_fp_set
                ):
                    return VerificationHaltReport(
                        passed=False,
                        halted_reason="stagnation_circuit_breaker",
                        attempts=attempts_run,
                        patch_apply_failures=patch_apply_failures,
                        raw_log_tokens=raw_log_tokens,
                        sliced_log_tokens=sliced_log_tokens,
                        fingerprints_seen=fingerprints_seen,
                        last_sliced_log=last_sliced,
                        review_verdict=last_verdict,
                        changed_files=sorted(changed_files),
                        summary=(
                            f"Halted at attempt {attempts_run}: identical error fingerprint set "
                            f"{fp_set} repeated on consecutive attempts in {failed_stage.stage}."
                        ),
                    )
                prev_fp_set = fp_set
                previous_error_slice = sliced.rendered
                previous_patch_error = None
                continue

            # 3. Optional risk-gated cross-model diff review after deterministic stages pass
            if self._diff_reviewer is not None:
                diff_text = await self._diff_provider(self._repo_root)
                verdict = await self._diff_reviewer.review_diff(
                    task_criteria=task_criteria or "Satisfy all verification stages safely.",
                    unified_diff=diff_text,
                    affected_signatures=affected_signatures,
                    author_provider=output.author_provider,
                    author_model=output.author_model,
                    available_models=self._review_models,
                    policy=self._review_policy,
                )
                last_verdict = verdict
                if not verdict.approved:
                    review_fps = _review_fingerprints(verdict.blocking_issues)
                    fingerprints_seen.append(review_fps)
                    if (
                        self._config.enable_stagnation_breaker
                        and prev_fp_set is not None
                        and review_fps == prev_fp_set
                    ):
                        return VerificationHaltReport(
                            passed=False,
                            halted_reason="stagnation_circuit_breaker",
                            attempts=attempts_run,
                            patch_apply_failures=patch_apply_failures,
                            raw_log_tokens=raw_log_tokens,
                            sliced_log_tokens=sliced_log_tokens,
                            fingerprints_seen=fingerprints_seen,
                            last_sliced_log=last_sliced,
                            review_verdict=last_verdict,
                            changed_files=sorted(changed_files),
                            summary=(
                                f"Halted at attempt {attempts_run}: repeated blocking diff review "
                                f"issue fingerprint {review_fps}."
                            ),
                        )
                    prev_fp_set = review_fps
                    previous_error_slice = _format_blocking_review_issues(verdict.blocking_issues)
                    previous_patch_error = None
                    continue

            return VerificationHaltReport(
                passed=True,
                halted_reason="passed",
                attempts=attempts_run,
                patch_apply_failures=patch_apply_failures,
                raw_log_tokens=raw_log_tokens,
                sliced_log_tokens=sliced_log_tokens,
                fingerprints_seen=fingerprints_seen,
                last_sliced_log=last_sliced,
                review_verdict=last_verdict,
                changed_files=sorted(changed_files),
                summary=f"Verification passed in {attempts_run} attempt(s).",
            )

        final_reason: HaltReason = (
            "patch_apply_exhausted"
            if patch_apply_failures == attempts_run
            else (
                "review_rejected"
                if (last_verdict is not None and not last_verdict.approved)
                else "max_attempts_reached"
            )
        )
        return VerificationHaltReport(
            passed=False,
            halted_reason=final_reason,
            attempts=attempts_run,
            patch_apply_failures=patch_apply_failures,
            raw_log_tokens=raw_log_tokens,
            sliced_log_tokens=sliced_log_tokens,
            fingerprints_seen=fingerprints_seen,
            last_sliced_log=last_sliced,
            review_verdict=last_verdict,
            changed_files=sorted(changed_files),
            summary=f"Halted after {attempts_run} attempt(s): {final_reason}.",
        )
