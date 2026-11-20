"""Deterministic offline tests for adaptive surgical patcher, log slicer, and VerifyLoop."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from app.core.errors import PathEscapeError
from app.harness.verify_loop import (
    PatchAttemptOutput,
    PatchAttemptRequest,
    StageCommand,
    StageOutcome,
    VerifyLoop,
    VerifyLoopConfig,
)
from app.patcher.adaptive import (
    FilePatch,
    PatchApplyError,
    PatchStrategyPolicy,
    SearchReplaceHunk,
    SyntaxValidationError,
    apply_patch_text,
    apply_patches,
    parse_patch_blocks,
    select_patch_mode,
)
from app.pipeline.log_slicer import slice_multiple_logs, slice_verification_log


def test_adaptive_policy_selects_full_for_small_and_search_replace_for_large() -> None:
    """Verify exact size/ratio policy boundaries (<=150 lines, >=0.60 ratio, new file)."""
    policy = PatchStrategyPolicy(full_rewrite_max_lines=150, full_rewrite_min_change_ratio=0.60)

    # New file always uses full
    assert select_patch_mode(existing_content=None, estimated_changed_lines=10, policy=policy) == "full"

    # Exactly 150 lines -> full
    small_150 = "\n".join(f"x_{i} = {i}" for i in range(150))
    assert select_patch_mode(existing_content=small_150, estimated_changed_lines=2, policy=policy) == "full"

    # 151 lines with small edit -> search_replace
    large_151 = "\n".join(f"x_{i} = {i}" for i in range(151))
    assert (
        select_patch_mode(existing_content=large_151, estimated_changed_lines=5, policy=policy)
        == "search_replace"
    )

    # 200 lines with 59% changed (118 lines) -> search_replace
    large_200 = "\n".join(f"x_{i} = {i}" for i in range(200))
    assert (
        select_patch_mode(existing_content=large_200, estimated_changed_lines=118, policy=policy)
        == "search_replace"
    )

    # 200 lines with >=60% changed (120 lines) -> full
    assert (
        select_patch_mode(existing_content=large_200, estimated_changed_lines=120, policy=policy)
        == "full"
    )


def test_patcher_atomic_rollback_on_syntax_error(tmp_path: Path) -> None:
    """Batch of 2 patches where file 2 has invalid Python syntax MUST NOT modify file 1 on disk."""
    repo = tmp_path / "repo"
    repo.mkdir()
    file_one = repo / "good.py"
    file_two = repo / "broken.py"
    orig_one = "def greet() -> str:\n    return 'hello'\n"
    orig_two = "def compute(x: int) -> int:\n    return x + 1\n"
    file_one.write_text(orig_one, encoding="utf-8", newline="\n")
    file_two.write_text(orig_two, encoding="utf-8", newline="\n")

    patch_text = "\n".join(
        [
            '<<<FILE path="good.py" mode="search_replace">>>',
            "<<<SEARCH>>>",
            "    return 'hello'",
            "<<<REPLACE>>>",
            "    return 'world'",
            "<<<END_PATCH>>>",
            '<<<FILE path="broken.py" mode="full">>>',
            "def compute(x: int) -> int:",
            "    return (x + ",
            "<<<END_PATCH>>>",
        ]
    )

    with pytest.raises(SyntaxValidationError) as exc_info:
        apply_patch_text(repo, patch_text)

    assert exc_info.value.path == "broken.py"
    assert exc_info.value.line is not None
    # Atomic guarantee: file 1 and file 2 MUST remain completely unchanged on disk
    assert file_one.read_text(encoding="utf-8") == orig_one
    assert file_two.read_text(encoding="utf-8") == orig_two


def test_patcher_rejects_ambiguous_duplicate_search_block_with_line_hints(tmp_path: Path) -> None:
    """Ambiguous SEARCH block occurring multiple times raises PatchApplyError with exact lines."""
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "dup.py"
    original = (
        "def first() -> int:\n"
        "    return 1\n"
        "\n"
        "def second() -> int:\n"
        "    return 1\n"
    )
    target.write_text(original, encoding="utf-8", newline="\n")

    patch = FilePatch(
        path="dup.py",
        mode="search_replace",
        hunks=[SearchReplaceHunk(search="    return 1", replace="    return 42")],
    )

    with pytest.raises(PatchApplyError) as exc_info:
        apply_patches(repo, [patch])

    assert exc_info.value.candidate_lines == (2, 5)
    assert "lines [2, 5]" in exc_info.value.message
    assert "return 1" in exc_info.value.snippet
    assert target.read_text(encoding="utf-8") == original

    # Missing block also returns nearest line hints and actual disk snippet
    missing_patch = FilePatch(
        path="dup.py",
        mode="search_replace",
        hunks=[SearchReplaceHunk(search="    return 999", replace="    return 42")],
    )
    with pytest.raises(PatchApplyError) as miss_exc:
        apply_patches(repo, [missing_patch])
    assert len(miss_exc.value.candidate_lines) >= 1
    assert "return 1" in miss_exc.value.snippet
    assert target.read_text(encoding="utf-8") == original


def test_patcher_blocks_path_escape(tmp_path: Path) -> None:
    """Path traversal (../../outside.py) or Windows reserved name raises PathEscapeError."""
    repo = tmp_path / "repo"
    repo.mkdir()

    escape_patch = FilePatch(path="../../outside.py", mode="full", content="x = 1\n")
    with pytest.raises(PathEscapeError):
        apply_patches(repo, [escape_patch])

    reserved_patch = FilePatch(path="sub/CON.py", mode="full", content="x = 1\n")
    with pytest.raises(PathEscapeError):
        apply_patches(repo, [reserved_patch])


def test_patcher_handles_crlf_trailing_ws_delete_and_ts_syntax_guard(tmp_path: Path) -> None:
    """Verify tier-2 CRLF/trailing-ws matching, file delete, and TypeScript tree-sitter guard."""
    repo = tmp_path / "repo"
    repo.mkdir()
    py_file = repo / "module.py"
    py_file.write_bytes(b"def calc(a: int) -> int:  \r\n    return a + 1   \r\n")
    obsolete = repo / "obsolete.txt"
    obsolete.write_text("bye\n", encoding="utf-8", newline="\n")

    patches = parse_patch_blocks(
        "\n".join(
            [
                '<<<FILE path="module.py" mode="search_replace">>>',
                "<<<SEARCH>>>",
                "def calc(a: int) -> int:",
                "    return a + 1",
                "<<<REPLACE>>>",
                "def calc(a: int) -> int:",
                "    return a + 2",
                "<<<END_PATCH>>>",
                '<<<FILE path="obsolete.txt" mode="delete">>>',
                "<<<END_PATCH>>>",
            ]
        )
    )
    res = apply_patches(repo, patches)
    assert res.applied_files == ["module.py"]
    assert res.deleted_files == ["obsolete.txt"]
    assert res.hunks_applied == 1
    assert "return a + 2" in py_file.read_text(encoding="utf-8")
    assert not obsolete.exists()

    # Broken TypeScript syntax blocked by tree-sitter pre-commit guard
    bad_ts = FilePatch(path="web/app.ts", mode="full", content="export function broken( { return ;;\n")
    with pytest.raises(SyntaxValidationError) as ts_exc:
        apply_patches(repo, [bad_ts])
    assert ts_exc.value.path == "web/app.ts"
    assert not (repo / "web" / "app.ts").exists()


def test_log_slicer_compresses_noisy_pytest_and_mypy_logs_by_over_80_pct(tmp_path: Path) -> None:
    """12k+ char noisy pytest+mypy output compresses by >=80%, stays <=900 tokens, keeps file:line."""
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    src = repo / "app" / "math_ops.py"
    src.write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "",
                "def add(a: int, b: int) -> int:",
                "    total = a - b",
                "    return total",
                "",
                "def mul(a: int, b: int) -> int:",
                "    return a * b",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    noise_block = "\n".join(
        f"INFO     gladron.runner:step_{i}: executing verbose diagnostic heartbeat payload {'x' * 75}"
        for i in range(130)
    )
    mypy_err = (
        'app/math_ops.py:4: error: Incompatible return value type (got "str", expected "int")  [return-value]'
    )
    raw_log = "\n".join(
        [
            "============================= test session starts =============================",
            noise_block,
            mypy_err,
            mypy_err,
            "================================== FAILURES ===================================",
            "app/math_ops.py:4: in add",
            "E   AssertionError: assert -1 == 5",
            "FAILED tests/test_math.py::test_add - AssertionError: assert -1 == 5",
            "src/index.ts(12,5): error TS2322: Type 'number' is not assignable to type 'string'.",
            "error[E0308]: mismatched types",
            " --> src/main.rs:8:12",
            "app/math_ops.py:3:1: E501 Line too long (120 > 110)",
        ]
    )
    assert len(raw_log) > 12_000

    sliced = slice_verification_log(raw_log, tool="auto", repo_root=repo, max_tokens=900)
    assert sliced.sliced_tokens <= 900
    assert sliced.reduction_pct >= 80.0
    assert "app/math_ops.py:4" in sliced.rendered
    assert "total = a - b" in sliced.rendered
    # Deduplicated mypy error appears only once and highest severity (type) sorts before lint
    mypy_diags = [d for d in sliced.diagnostics if d.tool == "mypy"]
    assert len(mypy_diags) == 1
    assert sliced.diagnostics[0].severity_rank == 0
    assert len(sliced.fingerprints) == len(set(sliced.fingerprints))

    # Multi-tool combiner also honors token cap
    combined = slice_multiple_logs([("mypy", raw_log), ("pytest", raw_log)], repo_root=repo, max_tokens=500)
    assert combined.sliced_tokens <= 500
    assert combined.reduction_pct >= 80.0


class _RepeatingBrokenProducer:
    def __init__(self) -> None:
        self.attempts_seen: list[PatchAttemptRequest] = []

    async def produce_patch(self, request: PatchAttemptRequest) -> PatchAttemptOutput:
        self.attempts_seen.append(request)
        return PatchAttemptOutput(
            patches=[
                FilePatch(
                    path="calc.py",
                    mode="full",
                    content="def add(a: int, b: int) -> int:\n    return a - b\n",
                )
            ],
            author_provider="anthropic",
            author_model="claude-sonnet-4-5",
        )


def test_verify_loop_circuit_breaker_stops_on_repeated_error_fingerprint(tmp_path: Path) -> None:
    """Repeated identical failing fingerprint on attempt 2 halts immediately instead of wasting attempt 3."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return 0\n", encoding="utf-8")

    stage_calls: list[str] = []

    async def fake_stage_runner(cmd: StageCommand, workdir: Path) -> StageOutcome:
        _ = workdir
        stage_calls.append(cmd.stage)
        if cmd.stage == "stage_1_lint_type":
            return StageOutcome(stage=cmd.stage, tool="mypy", passed=True, raw_output="")
        return StageOutcome(
            stage=cmd.stage,
            tool="pytest",
            passed=False,
            raw_output=(
                "calc.py:2: in add\n"
                "E   AssertionError: assert -1 == 5\n"
                "FAILED test_calc.py::test_add\n"
            ),
        )

    loop = VerifyLoop(
        repo_root=repo,
        commands=[
            StageCommand(stage="stage_2_targeted_tests", tool="pytest", argv=["pytest", "-q"]),
            StageCommand(stage="stage_1_lint_type", tool="mypy", argv=["mypy", "--strict", "calc.py"]),
        ],
        config=VerifyLoopConfig(max_attempts=3, enable_stagnation_breaker=True),
        stage_runner=fake_stage_runner,
    )
    producer = _RepeatingBrokenProducer()
    report = asyncio.run(loop.run(producer))

    assert report.passed is False
    assert report.halted_reason == "stagnation_circuit_breaker"
    # Halted at attempt 2 instead of wasting attempt 3!
    assert report.attempts == 2
    assert len(producer.attempts_seen) == 2
    assert producer.attempts_seen[1].previous_error_slice is not None
    assert "calc.py:2" in producer.attempts_seen[1].previous_error_slice
    assert len(report.fingerprints_seen) == 2
    assert report.fingerprints_seen[0] == report.fingerprints_seen[1]
    # Stage 1 ran before Stage 2 despite reverse registration order
    assert stage_calls == [
        "stage_1_lint_type",
        "stage_2_targeted_tests",
        "stage_1_lint_type",
        "stage_2_targeted_tests",
    ]


class _SelfHealingProducer:
    async def produce_patch(self, request: PatchAttemptRequest) -> PatchAttemptOutput:
        if request.attempt == 1:
            # First attempt emits an empty pass body -> caught by Stage 0 before slower stages!
            return PatchAttemptOutput(
                patches=[
                    FilePatch(
                        path="calc.py",
                        mode="full",
                        content="def add(a: int, b: int) -> int:\n    pass\n",
                    )
                ]
            )
        return PatchAttemptOutput(
            patches=[
                FilePatch(
                    path="calc.py",
                    mode="full",
                    content="def add(a: int, b: int) -> int:\n    return a + b\n",
                )
            ]
        )


def test_verify_loop_stage0_short_circuits_and_heals_on_attempt_2(tmp_path: Path) -> None:
    """Stage 0 catches stub body in milliseconds, skips slower stages, and passes on attempt 2."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return 0\n", encoding="utf-8")

    loop = VerifyLoop(
        repo_root=repo,
        commands=[
            StageCommand(
                stage="stage_2_targeted_tests",
                tool="pytest",
                argv=[sys.executable, "-c", "import calc; assert calc.add(2, 3) == 5"],
            )
        ],
        config=VerifyLoopConfig(max_attempts=3),
    )
    report = asyncio.run(loop.run(_SelfHealingProducer()))
    assert report.passed is True
    assert report.halted_reason == "passed"
    assert report.attempts == 2
    assert report.changed_files == ["calc.py"]

