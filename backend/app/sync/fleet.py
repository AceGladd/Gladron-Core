"""Persistent attached-project fleet registry, backups, rollback, and Fleet Upgrade All."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ConfigDict, Field

from app.core.ids import to_iso_z
from app.core.types import FrozenModel
from app.sync.compiler import ALL_IDES, IdeName, SyncResult, apply_sync

_BACKUP_IGNORE_PATTERNS: tuple[str, ...] = (
    ".runtime",
    ".legacy_migrated",
    "__pycache__",
    "*.sqlite",
    "*.sqlite3",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.log",
    "*.png",
)
_MAX_BACKUPS_PER_PROJECT: int = 5

_BACKUP_PATHS: tuple[str, ...] = (
    "AGENTS.md",
    ".devbrain",
    ".agents/mcp_config.json",
    ".agents/hooks.json",
    ".agents/plugins",
    ".codex/config.toml",
    ".codex/hooks.json",
    ".mcp.json",
    ".claude/settings.local.json",
    ".gemini/settings.json",
    ".cursor/mcp.json",
    ".cursor/hooks.json",
    "opencode.jsonc",
)


class FleetProject(FrozenModel):
    """Single repository registered with Gladron Brain Studio."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    repo_root: str
    selected_ides: list[IdeName] = Field(default_factory=lambda: list(ALL_IDES))
    companion_enabled: bool = False
    attached_at: str
    last_synced_at: str | None = None
    last_health_status: str = "UNKNOWN"


def _default_state_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        return Path(local) / "Gladron"
    return Path.home() / ".gladron"


def _repo_id(repo_root: Path) -> str:
    norm = repo_root.resolve().as_posix().lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


class FleetManager:
    """Manages `%LOCALAPPDATA%\\Gladron\\fleet.json` and per-project rollback backups."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self._state_dir = (state_dir or _default_state_dir()).resolve()
        self._fleet_file = self._state_dir / "fleet.json"
        self._backups_dir = self._state_dir / "backups"

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def fleet_file(self) -> Path:
        return self._fleet_file

    def _load(self) -> list[FleetProject]:
        if not self._fleet_file.is_file():
            return []
        try:
            raw: object = json.loads(self._fleet_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        return [FleetProject.model_validate(item) for item in raw if isinstance(item, dict)]

    def _save(self, projects: Sequence[FleetProject]) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_dir / f".fleet.json.tmp.{os.getpid()}"
        payload = [p.model_dump(mode="json") for p in projects]
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        tmp.replace(self._fleet_file)

    def list_projects(self) -> list[FleetProject]:
        return self._load()

    def get_project(self, project_id: str) -> FleetProject | None:
        for proj in self._load():
            if proj.id == project_id:
                return proj
        return None

    def attach_project(
        self,
        repo_root: Path,
        *,
        name: str | None = None,
        selected_ides: Sequence[IdeName] = ALL_IDES,
        companion_enabled: bool = False,
    ) -> FleetProject:
        resolved = repo_root.resolve()
        pid = _repo_id(resolved)
        projects = self._load()
        now = to_iso_z(datetime.now(UTC))
        updated = FleetProject(
            id=pid,
            name=name or resolved.name,
            repo_root=resolved.as_posix(),
            selected_ides=list(selected_ides),
            companion_enabled=companion_enabled,
            attached_at=now,
            last_synced_at=None,
            last_health_status="UNKNOWN",
        )
        kept = [p for p in projects if p.id != pid]
        kept.append(updated)
        self._save(kept)
        return updated

    def remove_project(self, project_id: str) -> bool:
        projects = self._load()
        kept = [p for p in projects if p.id != project_id]
        if len(kept) == len(projects):
            return False
        self._save(kept)
        return True

    def update_project_config(
        self,
        project_id: str,
        *,
        selected_ides: Sequence[IdeName] | None = None,
        companion_enabled: bool | None = None,
    ) -> FleetProject | None:
        projects = self._load()
        target: FleetProject | None = None
        updated_list: list[FleetProject] = []
        for p in projects:
            if p.id == project_id:
                target = p.model_copy(
                    update={
                        "selected_ides": list(selected_ides)
                        if selected_ides is not None
                        else p.selected_ides,
                        "companion_enabled": companion_enabled
                        if companion_enabled is not None
                        else p.companion_enabled,
                    }
                )
                updated_list.append(target)
            else:
                updated_list.append(p)
        if target is not None:
            self._save(updated_list)
        return target

    def mark_synced(self, project_id: str, *, health_status: str | None = None) -> FleetProject | None:
        projects = self._load()
        now = to_iso_z(datetime.now(UTC))
        target: FleetProject | None = None
        updated_list: list[FleetProject] = []
        for p in projects:
            if p.id == project_id:
                target = p.model_copy(
                    update={
                        "last_synced_at": now,
                        "last_health_status": health_status or p.last_health_status,
                    }
                )
                updated_list.append(target)
            else:
                updated_list.append(p)
        if target is not None:
            self._save(updated_list)
        return target

    def backup_project(self, project_id: str) -> Path | None:
        proj = self.get_project(project_id)
        if proj is None:
            return None
        repo = Path(proj.repo_root)
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest = self._backups_dir / proj.id / ts
        dest.mkdir(parents=True, exist_ok=True)
        ignore_fn = shutil.ignore_patterns(*_BACKUP_IGNORE_PATTERNS)
        for rel in _BACKUP_PATHS:
            src = repo / rel
            dst = dest / rel
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            elif src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore_fn)
        self._prune_old_backups(proj.id)
        return dest

    def _prune_old_backups(self, project_id: str) -> None:
        proj_backups = self._backups_dir / project_id
        if not proj_backups.is_dir():
            return
        snaps = sorted(p for p in proj_backups.iterdir() if p.is_dir())
        excess = len(snaps) - _MAX_BACKUPS_PER_PROJECT
        for old in snaps[: max(0, excess)]:
            shutil.rmtree(old, ignore_errors=True)

    def rollback_project(self, project_id: str) -> bool:
        proj = self.get_project(project_id)
        if proj is None:
            return False
        proj_backups = self._backups_dir / proj.id
        if not proj_backups.is_dir():
            return False
        snaps = sorted(p for p in proj_backups.iterdir() if p.is_dir())
        if not snaps:
            return False
        latest = snaps[-1]
        repo = Path(proj.repo_root)
        for item in latest.rglob("*"):
            if item.is_file():
                rel = item.relative_to(latest)
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
        return True

    def upgrade_all(self, *, edge_binary_path: Path | None = None) -> dict[str, SyncResult]:
        """Re-sync every attached project while backing up first and preserving user notes."""
        results: dict[str, SyncResult] = {}
        for proj in self._load():
            self.backup_project(proj.id)
            res = apply_sync(
                Path(proj.repo_root),
                proj.selected_ides,
                companion_enabled=proj.companion_enabled,
                edge_binary_path=edge_binary_path,
            )
            self.mark_synced(proj.id)
            results[proj.id] = res
        return results
