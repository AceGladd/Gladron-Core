"""Deterministic offline tests for adaptive surgical patcher, log slicer, and VerifyLoop."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.errors import PathEscapeError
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
