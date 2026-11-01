"""Tech lock documentation pack, pitfall caching, context section provider, and prompt rendering."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import NotFoundError
from app.core.redactor import get_redactor
from app.core.types import Section
from app.db.models_core import Module
from app.memory.context_builder import ContextRequest
from app.techintel.research import Fact
from app.techintel.tech_lock import TechLock

logger = logging.getLogger(__name__)

TECH_LOCK_RULE: Final[str] = (
    "Use only these versions and APIs. Do not assume a newer or older API from memory. "
    "Propose any other dependency through gladron_propose_dependency."
)


@dataclass(frozen=True, slots=True)
class Pitfall:
    """Documented pitfall or breaking change associated with a component version."""

    component_id: str
    text: str
    source_url: str
    retrieved_at: str


class DocsCache:
    """On-disk cache for verified documentation facts and pitfalls."""

    MAX_BYTES: Final[int] = 16 * 1024

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._redactor = get_redactor()

    def save(self, component_id: str, facts: Sequence[Fact]) -> Path:
        """Atomically persist verified facts under the 16 KB size limit."""
        target = self.root / f"{component_id}.json"
        verified_facts = [f for f in facts if f.verified]

        items = [
            {
                "component_id": component_id,
                "text": f.claim,
                "source_url": f.source_url,
                "retrieved_at": f.retrieved_at,
            }
            for f in verified_facts
        ]

        redacted_json = "[]"
        while items:
            raw_json = json.dumps(items, indent=2)
            candidate_json = self._redactor.redact(raw_json)
            if len(candidate_json.encode("utf-8")) <= self.MAX_BYTES:
                redacted_json = candidate_json
                break
            items.pop()

        tmp_file = self.root / f"{component_id}.tmp.{os.getpid()}"
        tmp_file.write_text(redacted_json, encoding="utf-8")
        tmp_file.replace(target)
        return target

    def load(self, component_id: str) -> list[Pitfall]:
        """Load cached pitfalls for a component, returning empty list if missing or corrupted."""
        target = self.root / f"{component_id}.json"
        if not target.is_file():
            return []

        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                return []
            return [
                Pitfall(
                    component_id=str(item.get("component_id") or component_id),
                    text=str(item.get("text") or ""),
                    source_url=str(item.get("source_url") or ""),
                    retrieved_at=str(item.get("retrieved_at") or ""),
                )
                for item in data
                if isinstance(item, dict)
            ]
        except Exception as exc:
            logger.debug("Failed loading pitfall cache for %s: %s", component_id, exc)
            return []


def render_tech_lock_text(
    lock: TechLock,
    component_ids: Sequence[str],
    pitfalls: Mapping[str, Sequence[Pitfall]],
    *,
    max_pitfalls_per_component: int = 3,
) -> str:
    """Format tech-lock components, status warnings, and pitfalls deterministically for context."""
    lines: list[str] = [
        f"Pinned versions (from tech-lock.json, generated {lock.generated_at}):"
    ]

    seen: set[str] = set()
    unique_ids: list[str] = []
    for cid in component_ids:
        if cid not in seen:
            seen.add(cid)
            unique_ids.append(cid)

    missing: list[str] = []
    special_statuses: Final[frozenset[str]] = frozenset(
        {"DEPRECATED", "EOL", "VULNERABLE", "YANKED"}
    )

    for cid in unique_ids:
        comp = lock.get(cid)
        if comp is None:
            missing.append(cid)
            continue

        pinned_str = comp.pinned if comp.pinned is not None else "unpinned"
        rel_str = comp.pinned_released_at[:10] if comp.pinned_released_at else "unknown"
        lines.append(f"- {comp.id}=={pinned_str} (released {rel_str}, status {comp.status})")

        if comp.status in special_statuses:
            decision_str = comp.decision or "no decision recorded"
            lines.append(f"  ! {comp.status}: {decision_str}")

        comp_pitfalls = pitfalls.get(comp.id, ())[:max_pitfalls_per_component]
        lines.extend(f"  - pitfall: {p.text} [source: {p.source_url}]" for p in comp_pitfalls)

    if missing:
        lines.append(
            f"Not in the lock (request via gladron_propose_dependency): {', '.join(missing)}"
        )

    lines.append(TECH_LOCK_RULE)
    return "\n".join(lines)


def tech_lock_mirror_text(lock: TechLock, *, max_components: int = 40) -> str:
    """Generate a compact comma-separated summary of pinned dependencies for reflection."""
    pinned_comps = [c for c in lock.components if c.pinned is not None]
    pinned_comps.sort(key=lambda c: c.id)
    selected = pinned_comps[:max_components]
    parts = [f"{c.id}=={c.pinned}" for c in selected]
    joined = ", ".join(parts)
    prefix = "Pinned versions (see tech-lock.json): "
    return f"{prefix}{joined}\n{TECH_LOCK_RULE}"


class TechLockProvider:
    """Context section provider supplying tech lock pinned versions, runtime constraints, and pitfalls."""

    name: str = "TECH_LOCK"
    priority: int = 30

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] | Callable[[], Session],
        lock_loader: Callable[[str], TechLock | None],
        docs_cache_for: Callable[[str], DocsCache],
    ) -> None:
        self.name = "TECH_LOCK"
        self.priority = 30
        self.session_factory = session_factory
        self.lock_loader = lock_loader
        self.docs_cache_for = docs_cache_for

    def render(self, request: ContextRequest) -> Section | None:
        """Render tech lock context section tailored to requested module dependencies or full lock."""
        lock = self.lock_loader(request.project_id)
        if lock is None:
            return None

        if request.module_id is not None:
            with self.session_factory() as session:
                module = session.scalar(
                    select(Module).where(
                        Module.id == request.module_id,
                        Module.project_id == request.project_id,
                    )
                )
                if module is None:
                    raise NotFoundError(
                        f"Module {request.module_id!r} not found for project {request.project_id!r}"
                    )
                raw_deps = list(module.allowed_dependencies or [])

            for runtime_name in ("python", "node"):
                if lock.get(runtime_name) is not None and runtime_name not in raw_deps:
                    raw_deps.append(runtime_name)
            component_ids = raw_deps
        else:
            component_ids = [c.id for c in lock.components]

        cache = self.docs_cache_for(request.project_id)
        pitfalls = {cid: cache.load(cid) for cid in component_ids}
        text = render_tech_lock_text(lock, component_ids, pitfalls)

        return Section(
            name=self.name,
            priority=self.priority,
            text=text,
            truncatable=True,
        )
