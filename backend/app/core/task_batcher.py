"""Topological 2-3 File DAG Task Batcher & <4.5-Min Cache-TTL Lane Scheduler (V8-P6)."""

from __future__ import annotations

import time
import uuid
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Protocol

from pydantic import ConfigDict, Field

from app.core.errors import GladronError
from app.core.types import FrozenModel

__all__ = [
    "CACHE_TTL_TARGET_S",
    "DEFAULT_LARGE_MODULE_TOKENS",
    "DEFAULT_MAX_BATCH_TOKENS",
    "DEFAULT_MAX_FILES_PER_BATCH",
    "BatchableModule",
    "CacheTTLScheduler",
    "CycleError",
    "PlanModuleLike",
    "TaskBatch",
    "TaskBatcher",
]

CACHE_TTL_TARGET_S: Final[float] = 270.0  # 4.5 minutes (< 5m provider KV cache TTL)
DEFAULT_MAX_FILES_PER_BATCH: Final[int] = 3
DEFAULT_MAX_BATCH_TOKENS: Final[int] = 24_000
DEFAULT_LARGE_MODULE_TOKENS: Final[int] = 12_000


class CycleError(GladronError):
    """Raised when a module dependency DAG contains a circular dependency."""

    code = "DAG_CYCLE_ERROR"


class PlanModuleLike(Protocol):
    """Structural protocol for schedulable modules fed into TaskBatcher."""

    @property
    def id(self) -> str: ...
    @property
    def depends_on(self) -> Sequence[str]: ...
    @property
    def allowed_paths(self) -> Sequence[str]: ...
    @property
    def estimated_tokens(self) -> int: ...
    @property
    def verify_suite(self) -> str: ...
    @property
    def tier(self) -> str: ...
    @property
    def model_id(self) -> str: ...
    @property
    def zone_a_sha256(self) -> str: ...


class BatchableModule(FrozenModel):
    """Concrete immutable module descriptor for DAG batching and cache-TTL scheduling."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    depends_on: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(default_factory=list)
    estimated_tokens: int = Field(default=2_000, ge=0)
    verify_suite: str = "default"
    tier: str = "tier2_coder"
    model_id: str = "default"
    zone_a_sha256: str = ""


class TaskBatch(FrozenModel):
    """Cohesive 1..3-file batch sharing a single warm prefix cache lane."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: str
    module_ids: list[str] = Field(default_factory=list)
    target_files: list[str] = Field(default_factory=list)
    estimated_tokens: int = Field(default=0, ge=0)
    verify_suite: str = "default"
    tier: str = "tier2_coder"
    model_id: str = "default"
    zone_a_sha256: str = ""


def _dir_prefixes(paths: Sequence[str]) -> set[str]:
    dirs: set[str] = set()
    for p in paths:
        norm = p.strip().replace("\\", "/").lstrip("./")
        if norm:
            parent = Path(norm).parent.as_posix()
            dirs.add(parent)
    return dirs


class TaskBatcher:
    """Topologically sorts modules and merges 2-3 cohesive sibling files under token cap."""

    def build_batches(
        self,
        modules: Sequence[PlanModuleLike],
        *,
        max_files_per_batch: int = DEFAULT_MAX_FILES_PER_BATCH,
        max_batch_tokens: int = DEFAULT_MAX_BATCH_TOKENS,
        large_module_tokens: int = DEFAULT_LARGE_MODULE_TOKENS,
    ) -> list[TaskBatch]:
        """Return topologically ordered TaskBatches respecting dependencies, dirs, and token cap."""
        if not modules:
            return []

        by_id: dict[str, PlanModuleLike] = {m.id: m for m in modules}
        in_degree: dict[str, int] = {m.id: 0 for m in modules}
        dependents: dict[str, list[str]] = {m.id: [] for m in modules}

        for m in modules:
            for dep in m.depends_on:
                if dep in by_id:
                    in_degree[m.id] += 1
                    dependents[dep].append(m.id)

        # Kahn's topological sort by waves so siblings in the same wave can batch cleanly
        ready_q: deque[str] = deque(m.id for m in modules if in_degree[m.id] == 0)
        waves: list[list[PlanModuleLike]] = []
        visited = 0

        while ready_q:
            wave_size = len(ready_q)
            wave: list[PlanModuleLike] = []
            for _ in range(wave_size):
                mid = ready_q.popleft()
                visited += 1
                wave.append(by_id[mid])
                for nxt in dependents[mid]:
                    in_degree[nxt] -= 1
                    if in_degree[nxt] == 0:
                        ready_q.append(nxt)
            waves.append(wave)

        if visited != len(modules):
            cycle_nodes = sorted(mid for mid, deg in in_degree.items() if deg > 0)
            raise CycleError(f"Circular module dependency detected involving: {', '.join(cycle_nodes)}")

        batches: list[TaskBatch] = []
        for wave in waves:
            used_ids: set[str] = set()
            for mod in wave:
                if mod.id in used_ids:
                    continue
                used_ids.add(mod.id)
                mod_files = [p.strip().replace("\\", "/") for p in mod.allowed_paths if p.strip()]

                # Large modules always run isolated
                if mod.estimated_tokens > large_module_tokens or len(mod_files) >= max_files_per_batch:
                    batches.append(
                        TaskBatch(
                            batch_id=f"batch_{uuid.uuid4().hex[:8]}",
                            module_ids=[mod.id],
                            target_files=mod_files,
                            estimated_tokens=mod.estimated_tokens,
                            verify_suite=mod.verify_suite,
                            tier=mod.tier,
                            model_id=mod.model_id,
                            zone_a_sha256=mod.zone_a_sha256,
                        )
                    )
                    continue

                group_ids = [mod.id]
                group_files = list(mod_files)
                group_tokens = mod.estimated_tokens
                group_dirs = _dir_prefixes(mod_files)

                for cand in wave:
                    if cand.id in used_ids:
                        continue
                    if cand.estimated_tokens > large_module_tokens:
                        continue
                    if cand.verify_suite != mod.verify_suite or cand.tier != mod.tier:
                        continue
                    if cand.model_id != mod.model_id or cand.zone_a_sha256 != mod.zone_a_sha256:
                        continue
                    cand_files = [p.strip().replace("\\", "/") for p in cand.allowed_paths if p.strip()]
                    # No conflicting write targets
                    if set(group_files) & set(cand_files):
                        continue
                    if len(group_files) + len(cand_files) > max_files_per_batch:
                        continue
                    if group_tokens + cand.estimated_tokens > max_batch_tokens:
                        continue
                    cand_dirs = _dir_prefixes(cand_files)
                    # Merge only when sharing overlapping directories (or both unspecified)
                    if group_dirs and cand_dirs and not (group_dirs & cand_dirs):
                        continue

                    used_ids.add(cand.id)
                    group_ids.append(cand.id)
                    group_files.extend(cand_files)
                    group_tokens += cand.estimated_tokens
                    group_dirs |= cand_dirs

                batches.append(
                    TaskBatch(
                        batch_id=f"batch_{uuid.uuid4().hex[:8]}",
                        module_ids=group_ids,
                        target_files=group_files,
                        estimated_tokens=group_tokens,
                        verify_suite=mod.verify_suite,
                        tier=mod.tier,
                        model_id=mod.model_id,
                        zone_a_sha256=mod.zone_a_sha256,
                    )
                )
        return batches


class CacheTTLScheduler:
    """Prioritizes ready batches matching a warm (project, model, zone_a) lane < 270s."""

    def __init__(self, *, ttl_seconds: float = CACHE_TTL_TARGET_S) -> None:
        self._ttl_s = max(1.0, ttl_seconds)
        self._lanes: dict[tuple[str, str, str], float] = {}

    def record_dispatch(
        self,
        project_id: str,
        model_id: str,
        zone_a_sha256: str,
        *,
        now_monotonic: float | None = None,
    ) -> None:
        ts = now_monotonic if now_monotonic is not None else time.monotonic()
        self._lanes[(project_id, model_id, zone_a_sha256)] = ts

    def is_lane_warm(
        self,
        project_id: str,
        model_id: str,
        zone_a_sha256: str,
        *,
        now_monotonic: float | None = None,
    ) -> bool:
        ts = self._lanes.get((project_id, model_id, zone_a_sha256))
        if ts is None:
            return False
        now = now_monotonic if now_monotonic is not None else time.monotonic()
        elapsed = now - ts
        if elapsed >= self._ttl_s:
            self._lanes.pop((project_id, model_id, zone_a_sha256), None)
            return False
        return True

    def pick_next_batch(
        self,
        project_id: str,
        ready_batches: Sequence[TaskBatch],
        *,
        now_monotonic: float | None = None,
    ) -> TaskBatch | None:
        """Select the highest-priority ready batch preferring warm (<270s) prefix lanes."""
        if not ready_batches:
            return None
        now = now_monotonic if now_monotonic is not None else time.monotonic()

        best_warm: tuple[float, TaskBatch] | None = None
        for batch in ready_batches:
            key = (project_id, batch.model_id, batch.zone_a_sha256)
            last_ts = self._lanes.get(key)
            if last_ts is None:
                continue
            elapsed = now - last_ts
            if elapsed >= self._ttl_s:
                self._lanes.pop(key, None)
                continue
            if best_warm is None or elapsed < best_warm[0]:
                best_warm = (elapsed, batch)

        if best_warm is not None:
            return best_warm[1]
        return ready_batches[0]
