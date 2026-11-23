"""Windows WorktreeHydrator: isolated ports, test DBs, .worktreeinclude, hardlink cache (V7-P5)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.paths import resolve_within
from app.core.safe_exec import safe_run
from app.core.types import FrozenModel

__all__ = [
    "BASE_WORKTREE_PORT",
    "PORT_STRIDE",
    "WorktreeEnv",
    "WorktreeHydrator",
    "hydrate_worktree",
]

BASE_WORKTREE_PORT: Final[int] = 18_000
PORT_STRIDE: Final[int] = 20


class WorktreeEnv(FrozenModel):
    """Isolated runtime environment allocated for a parallel Windows git worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    worktree_path: Path
    slot_index: int = Field(ge=0)
    port_base: int = Field(ge=1024)
    test_db_path: Path
    env_overrides: dict[str, str] = Field(default_factory=dict)
    hydrated_managers: list[str] = Field(default_factory=list)
    copied_includes: list[str] = Field(default_factory=list)


def hydrate_worktree(
    repo_root: Path,
    worktree_path: Path,
    *,
    slot_index: int,
    include_manifest: str = ".worktreeinclude",
) -> WorktreeEnv:
    """Hydrate a git worktree with autocrlf=false, safe .worktreeinclude copies, and port/DB isolation."""
    worktree_path.mkdir(parents=True, exist_ok=True)

    # 1. Enforce core.autocrlf = false so Windows CRLF never corrupts diffs
    if (worktree_path / ".git").exists():
        safe_run(
            ["git", "config", "core.autocrlf", "false"],
            cwd=worktree_path,
            timeout_s=10.0,
        )

    # 2. Copy safe gitignored local files listed in .worktreeinclude (never overwrite tracked files)
    copied: list[str] = []
    manifest_file = repo_root / include_manifest
    if manifest_file.is_file():
        for raw_line in manifest_file.read_text(encoding="utf-8", errors="replace").splitlines():
            rel = raw_line.strip().replace("\\", "/")
            if not rel or rel.startswith("#") or ".." in rel.split("/"):
                continue
            src = resolve_within(repo_root / rel, [repo_root], must_exist=False)
            dst = resolve_within(worktree_path / rel, [worktree_path], must_exist=False)
            if src.is_file() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied.append(rel)

    # 3. Deterministic non-colliding PORT_BASE and isolated TEST_DB_PATH
    port_base = BASE_WORKTREE_PORT + (slot_index * PORT_STRIDE)
    tmp_dir = worktree_path / ".gladron" / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    test_db_path = tmp_dir / f"test_slot_{slot_index}.db"

    # 4. Detect hardlink-friendly package managers (never blind-symlink mutable node_modules)
    managers: list[str] = []
    env_overrides: dict[str, str] = {
        "PORT_BASE": str(port_base),
        "TEST_DB_PATH": str(test_db_path),
        "PYTHONUTF8": "1",
        "UV_LINK_MODE": "hardlink",
    }
    if shutil.which("uv") is not None:
        managers.append("uv")
    if shutil.which("pnpm") is not None:
        managers.append("pnpm")

    return WorktreeEnv(
        worktree_path=worktree_path,
        slot_index=slot_index,
        port_base=port_base,
        test_db_path=test_db_path,
        env_overrides=env_overrides,
        hydrated_managers=managers,
        copied_includes=copied,
    )


class WorktreeHydrator:
    """Stateful helper managing Windows worktree hydration and clean teardown."""

    def __init__(self, repo_root: Path, *, include_manifest: str = ".worktreeinclude") -> None:
        self._repo_root = repo_root.resolve()
        self._include_manifest = include_manifest

    def hydrate(self, worktree_path: Path, *, slot_index: int) -> WorktreeEnv:
        """Hydrate an isolated module worktree with ports, test DB, and .worktreeinclude."""
        return hydrate_worktree(
            self._repo_root,
            worktree_path,
            slot_index=slot_index,
            include_manifest=self._include_manifest,
        )

    def teardown(self, worktree_path: Path) -> None:
        """Clean up ephemeral `.gladron/tmp` artifacts inside a hydrated worktree."""
        tmp_dir = resolve_within(worktree_path / ".gladron" / "tmp", [worktree_path], must_exist=False)
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
