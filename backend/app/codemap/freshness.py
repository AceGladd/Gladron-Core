"""Code map freshness manager, trusted caching, and worker map publishing."""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.provider import CodeGraph, GraphSummary
from app.codemap.registry import ProviderRegistry
from app.core.config import DataDirs
from app.core.errors import ExecError, ValidationFailure
from app.core.paths import resolve_within
from app.db.models_ext import CodeMapState

MAP_DIR_DEFAULT: Final[str] = "graphify-out"
IGNORE_LINES: Final[tuple[str, ...]] = (
    "node_modules/",
    ".venv/",
    "venv/",
    "dist/",
    "build/",
    ".git/",
    "graphify-out/",
    ".gladron/",
    "__pycache__/",
    "*.log",
)
_COMMIT_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{7,64}$")
_TRUSTED_OUTPUTS: Final[tuple[str, ...]] = ("graph.json", "GRAPH_REPORT.md", "graph.html")


@dataclass(frozen=True, slots=True)
class MapResult:
    """Outcome of building, refreshing, or loading a structural code map."""

    ok: bool
    provider: str
    degraded: bool
    commit: str | None
    out_dir: Path | None
    summary: GraphSummary | None
    message: str


def trusted_map_dir(dirs: DataDirs, project_id: str, commit: str) -> Path:
    """Return path to trusted code map directory for project and commit."""
    if not _COMMIT_RE.match(commit):
        raise ValidationFailure(f"invalid commit SHA: {commit!r}")
    return dirs.projects / project_id / "codemap" / commit


def write_graph_ignore(checkout: Path) -> Path:
    """Write default .graphifyignore in checkout if not already present."""
    checkout.mkdir(parents=True, exist_ok=True)
    target = checkout / ".graphifyignore"
    if not target.exists():
        content = "\n".join(IGNORE_LINES) + "\n"
        target.write_text(content, encoding="utf-8")
    return target


def _resolve_git_dir(repo: Path) -> Path:
    """Locate the git directory for a normal repository or worktree."""
    dot_git = repo / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ExecError(f"failed to read .git file in {repo}: {exc}") from exc

        for line in content.splitlines():
            clean = line.strip()
            if clean.startswith("gitdir:"):
                raw_target = clean[len("gitdir:") :].strip()
                target_p = Path(raw_target)
                if not target_p.is_absolute():
                    target_p = (repo / target_p).resolve()
                return target_p
    raise ExecError(f"not a git repository: {repo}")


def ensure_info_exclude(repo: Path, entries: Sequence[str]) -> bool:
    """Append missing entries to <gitdir>/info/exclude; idempotent, never touches .gitignore."""
    git_dir = _resolve_git_dir(repo)
    info_dir = git_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude_file = info_dir / "exclude"

    existing_lines: list[str] = []
    if exclude_file.is_file():
        try:
            existing_lines = exclude_file.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ExecError(f"failed to read info/exclude: {exc}") from exc

    existing_set = {
        line.strip()
        for line in existing_lines
        if line.strip() and not line.strip().startswith("#")
    }

    to_add: list[str] = []
    for entry in entries:
        clean = entry.strip()
        if clean and clean not in existing_set:
            to_add.append(clean)
            existing_set.add(clean)

    if not to_add:
        return False

    try:
        with exclude_file.open("a", encoding="utf-8", newline="\n") as f:
            for item in to_add:
                f.write(item + "\n")
    except OSError as exc:
        raise ExecError(f"failed to write info/exclude: {exc}") from exc

    return True


def publish_worker_map(
    trusted_dir: Path,
    repo: Path,
    *,
    map_dir_name: str = MAP_DIR_DEFAULT,
) -> Path:
    """Atomically copy trusted map outputs into worker repository and ensure git exclusion."""
    target_dir = repo / map_dir_name
    validated_target = resolve_within(target_dir, [repo])

    temp_dir = Path(tempfile.mkdtemp(dir=repo, prefix=f".{map_dir_name}_tmp_"))
    try:
        for fname in _TRUSTED_OUTPUTS:
            src_f = trusted_dir / fname
            if src_f.is_file():
                shutil.copy2(src_f, temp_dir / fname)

        # Atomic directory replacement with backup rollback
        backup_dir = repo / f".{map_dir_name}_old_{uuid4().hex[:8]}"
        if validated_target.exists():
            validated_target.replace(backup_dir)
        try:
            temp_dir.replace(validated_target)
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
        except Exception:
            if backup_dir.exists():
                backup_dir.replace(validated_target)
            raise
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)

    try:
        ensure_info_exclude(repo, [f"{map_dir_name}/"])
    except ExecError as exc:
        _ = exc

    return validated_target


class MapManager:
    """Manages trusted code map lifecycle, builds, freshness, and publishing."""

    def __init__(
        self,
        *,
        registry: ProviderRegistry,
        dirs: DataDirs,
        session_factory: sessionmaker[Session],
        build_timeout_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._dirs = dirs
        self._session_factory = session_factory
        self._build_timeout_s = build_timeout_s
        self._clock = clock
        self._project_locks: dict[str, asyncio.Lock] = {}
        self._in_flight: dict[tuple[str, str], asyncio.Future[MapResult]] = {}
        self._last_ensure_fresh: dict[str, tuple[float, MapResult]] = {}

    def _get_project_lock(self, project_id: str) -> asyncio.Lock:
        if project_id not in self._project_locks:
            self._project_locks[project_id] = asyncio.Lock()
        return self._project_locks[project_id]

    def _upsert_state(
        self,
        *,
        project_id: str,
        commit_sha: str,
        provider: str,
        provider_version: str | None,
        schema_version: str | None,
        status: str,
        stats_json: dict[str, object],
        built_at: datetime,
    ) -> None:
        with self._session_factory() as session:
            stmt = select(CodeMapState).where(
                CodeMapState.project_id == project_id,
                CodeMapState.commit_sha == commit_sha,
                CodeMapState.provider == provider,
            )
            existing = session.scalars(stmt).first()
            if existing is not None:
                existing.status = status
                existing.provider_version = provider_version
                existing.schema_version = schema_version
                existing.built_at = built_at
                existing.stats_json = stats_json
            else:
                new_state = CodeMapState(
                    project_id=project_id,
                    commit_sha=commit_sha,
                    provider=provider,
                    provider_version=provider_version,
                    schema_version=schema_version,
                    built_at=built_at,
                    status=status,
                    stats_json=stats_json,
                )
                session.add(new_state)
            session.commit()

    async def _execute_build_or_update(
        self,
        project_id: str,
        checkout: Path,
        commit: str,
        out_dir: Path,
        *,
        incremental: bool,
    ) -> MapResult:
        write_graph_ignore(checkout)
        provider, degraded = self._registry.resolve()
        provider_name = provider.name

        method = provider.build
        if incremental and not degraded:
            latest = self.latest_ok(project_id)
            if latest is not None:
                earlier_dir = trusted_map_dir(self._dirs, project_id, latest.commit_sha)
                if (earlier_dir / "graph.json").is_file():
                    method = provider.update

        try:
            summary = await asyncio.wait_for(
                asyncio.to_thread(method, checkout, out_dir, commit=commit),
                timeout=self._build_timeout_s,
            )
        except TimeoutError:
            self._upsert_state(
                project_id=project_id,
                commit_sha=commit,
                provider=provider_name,
                provider_version=None,
                schema_version=None,
                status="FAILED",
                stats_json={"error": "build timed out"},
                built_at=datetime.now(UTC),
            )
            return MapResult(
                ok=False,
                provider=provider_name,
                degraded=True,
                commit=commit,
                out_dir=out_dir,
                summary=None,
                message="build timed out",
            )
        except Exception as exc:
            self._upsert_state(
                project_id=project_id,
                commit_sha=commit,
                provider=provider_name,
                provider_version=None,
                schema_version=None,
                status="FAILED",
                stats_json={"error": str(exc)},
                built_at=datetime.now(UTC),
            )
            return MapResult(
                ok=False,
                provider=provider_name,
                degraded=True,
                commit=commit,
                out_dir=out_dir,
                summary=None,
                message=str(exc),
            )

        is_degraded = degraded or summary.degraded
        status_val = "DEGRADED" if is_degraded else "OK"
        stats_json: dict[str, object] = {
            "node_count": summary.node_count,
            "edge_count": summary.edge_count,
            "languages": summary.languages,
            "notes": summary.notes,
            "degraded": is_degraded,
        }
        self._upsert_state(
            project_id=project_id,
            commit_sha=commit,
            provider=provider_name,
            provider_version=summary.provider_version,
            schema_version=summary.schema_version,
            status=status_val,
            stats_json=stats_json,
            built_at=datetime.now(UTC),
        )

        return MapResult(
            ok=True,
            provider=provider_name,
            degraded=is_degraded,
            commit=commit,
            out_dir=out_dir,
            summary=summary,
            message="ok",
        )

    async def build_trusted(
        self,
        project_id: str,
        checkout: Path,
        commit: str,
        *,
        incremental: bool = True,
    ) -> MapResult:
        """Build trusted code map with single-flight deduplication per project and commit."""
        if not _COMMIT_RE.match(commit):
            raise ValidationFailure(f"invalid commit SHA: {commit!r}")

        key = (project_id, commit)
        if key in self._in_flight:
            return await self._in_flight[key]

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[MapResult] = loop.create_future()
        self._in_flight[key] = fut

        lock = self._get_project_lock(project_id)
        out_dir = trusted_map_dir(self._dirs, project_id, commit)
        out_dir.mkdir(parents=True, exist_ok=True)

        try:
            async with lock:
                res = await self._execute_build_or_update(
                    project_id,
                    checkout,
                    commit,
                    out_dir,
                    incremental=incremental,
                )
                if not fut.done():
                    fut.set_result(res)
                return res
        except asyncio.CancelledError:
            if not fut.done():
                fut.cancel()
            raise
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            self._in_flight.pop(key, None)

    async def ensure_fresh(
        self,
        project_id: str,
        repo: Path,
        checkout: Path,
        base_head: str,
        *,
        wait_s: float = 60.0,
    ) -> MapResult:
        """Ensure a fresh code map is available and published to the worker repository."""
        now = self._clock()
        if project_id in self._last_ensure_fresh:
            last_time, cached_res = self._last_ensure_fresh[project_id]
            if now - last_time < 2.0:
                return cached_res

        # Reuse existing OK or DEGRADED state if directory exists
        with self._session_factory() as session:
            stmt = (
                select(CodeMapState)
                .where(
                    CodeMapState.project_id == project_id,
                    CodeMapState.commit_sha == base_head,
                    CodeMapState.status.in_(("OK", "DEGRADED")),
                )
                .order_by(CodeMapState.built_at.desc())
                .limit(1)
            )
            state_row = session.scalars(stmt).first()

        target_dir = trusted_map_dir(self._dirs, project_id, base_head)
        if state_row is not None and (target_dir / "graph.json").is_file():
            res = MapResult(
                ok=True,
                provider=state_row.provider,
                degraded=(state_row.status == "DEGRADED"),
                commit=base_head,
                out_dir=target_dir,
                summary=None,
                message="reused existing map",
            )
            try:
                publish_worker_map(target_dir, repo)
            except Exception as exc:
                res = MapResult(
                    ok=res.ok,
                    provider=res.provider,
                    degraded=res.degraded,
                    commit=res.commit,
                    out_dir=res.out_dir,
                    summary=res.summary,
                    message=f"{res.message}; publish failed: {exc}",
                )
            self._last_ensure_fresh[project_id] = (self._clock(), res)
            return res

        # Otherwise build trusted bounded by wait_s
        try:
            res = await asyncio.wait_for(
                self.build_trusted(project_id, checkout, base_head),
                timeout=wait_s,
            )
        except TimeoutError:
            res = MapResult(
                ok=False,
                provider="none",
                degraded=True,
                commit=base_head,
                out_dir=None,
                summary=None,
                message="map refresh timed out; run full regression, no pruning",
            )

        if res.ok and res.out_dir is not None:
            try:
                publish_worker_map(res.out_dir, repo)
            except Exception as exc:
                res = MapResult(
                    ok=res.ok,
                    provider=res.provider,
                    degraded=res.degraded,
                    commit=res.commit,
                    out_dir=res.out_dir,
                    summary=res.summary,
                    message=f"{res.message}; publish failed: {exc}",
                )

        self._last_ensure_fresh[project_id] = (self._clock(), res)
        return res

    def latest_ok(self, project_id: str) -> CodeMapState | None:
        """Newest row for project_id with status in ('OK', 'DEGRADED')."""
        with self._session_factory() as session:
            stmt = (
                select(CodeMapState)
                .where(
                    CodeMapState.project_id == project_id,
                    CodeMapState.status.in_(("OK", "DEGRADED")),
                )
                .order_by(CodeMapState.built_at.desc(), CodeMapState.created_at.desc())
                .limit(1)
            )
            return session.scalars(stmt).first()

    def load_graph(self, project_id: str, commit: str) -> CodeGraph | None:
        """Load code graph from trusted directory for the given project and commit."""
        with self._session_factory() as session:
            stmt = (
                select(CodeMapState)
                .where(
                    CodeMapState.project_id == project_id,
                    CodeMapState.commit_sha == commit,
                    CodeMapState.status.in_(("OK", "DEGRADED")),
                )
                .order_by(CodeMapState.built_at.desc())
                .limit(1)
            )
            row = session.scalars(stmt).first()

        if row is None:
            return None

        out_dir = trusted_map_dir(self._dirs, project_id, commit)
        if not (out_dir / "graph.json").is_file():
            return None

        provider = self._registry.get(row.provider)
        return provider.load(out_dir)
