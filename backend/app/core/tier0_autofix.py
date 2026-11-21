"""Tier-0 zero-token deterministic auto-fixers run before spending LLM retry turns (V7-P2)."""

from __future__ import annotations

import shutil
import time
from collections.abc import Sequence
from pathlib import Path

from pydantic import ConfigDict, Field

from app.core.deep_analyzer import DiscoveredVerifySuite
from app.core.safe_exec import safe_run_async
from app.core.types import FrozenModel

__all__ = [
    "Tier0FixResult",
    "run_tier0_autofix",
]


class Tier0FixResult(FrozenModel):
    """Outcome of running deterministic zero-token linters/formatters on changed files."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    applied: bool = False
    tools_run: list[str] = Field(default_factory=list)
    files_modified: list[str] = Field(default_factory=list)
    duration_ms: int = Field(default=0, ge=0)
    notes: list[str] = Field(default_factory=list)


def _snapshot_hashes(repo_root: Path, rel_paths: Sequence[str]) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for rel in rel_paths:
        p = repo_root / rel
        if p.is_file():
            try:
                snap[rel] = p.read_bytes()
            except OSError:
                continue
    return snap


async def run_tier0_autofix(
    repo_root: Path,
    changed_files: Sequence[str],
    suites: Sequence[DiscoveredVerifySuite] = (),
) -> Tier0FixResult:
    """Run deterministic auto-fixers strictly scoped to changed_files (0 LLM tokens)."""
    t0 = time.monotonic()
    norm_files = [f.replace("\\", "/") for f in changed_files if (repo_root / f).is_file()]
    if not norm_files:
        return Tier0FixResult()

    before = _snapshot_hashes(repo_root, norm_files)
    tools_run: list[str] = []
    notes: list[str] = []

    py_files = [f for f in norm_files if f.endswith(".py")]
    js_files = [f for f in norm_files if f.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"))]
    go_files = [f for f in norm_files if f.endswith(".go")]

    # 1. Python: ruff check --fix (prefer suite's venv ruff if discovered)
    if py_files:
        ruff_bin: str | None = None
        for suite in suites:
            for cmd in suite.lint_cmds:
                if cmd and Path(cmd[0]).stem.lower() == "ruff":
                    ruff_bin = cmd[0]
                    break
            if ruff_bin:
                break
        if ruff_bin is None:
            ruff_bin = shutil.which("ruff")
        if ruff_bin is not None:
            res = await safe_run_async(
                [ruff_bin, "check", "--fix", "--quiet", *py_files],
                cwd=repo_root,
                timeout_s=30.0,
            )
            tools_run.append("ruff")
            notes.append(f"ruff --fix exit={res.returncode}")

    # 2. JS/TS: biome check --write (fast Rust) or eslint --fix
    if js_files:
        biome_bin = shutil.which("biome")
        if biome_bin is not None:
            res = await safe_run_async(
                [biome_bin, "check", "--write", *js_files],
                cwd=repo_root,
                timeout_s=30.0,
            )
            tools_run.append("biome")
            notes.append(f"biome --write exit={res.returncode}")
        else:
            eslint_bin = shutil.which("eslint")
            if eslint_bin is not None:
                res = await safe_run_async(
                    [eslint_bin, "--fix", *js_files],
                    cwd=repo_root,
                    timeout_s=30.0,
                )
                tools_run.append("eslint")
                notes.append(f"eslint --fix exit={res.returncode}")

    # 3. Go: gofmt -w
    if go_files:
        gofmt_bin = shutil.which("gofmt")
        if gofmt_bin is not None:
            res = await safe_run_async(
                [gofmt_bin, "-w", *go_files],
                cwd=repo_root,
                timeout_s=20.0,
            )
            tools_run.append("gofmt")
            notes.append(f"gofmt exit={res.returncode}")

    after = _snapshot_hashes(repo_root, norm_files)
    modified = [rel for rel in norm_files if before.get(rel) != after.get(rel)]
    dur = int((time.monotonic() - t0) * 1000)

    return Tier0FixResult(
        applied=bool(modified),
        tools_run=tools_run,
        files_modified=modified,
        duration_ms=dur,
        notes=notes,
    )
