"""TechLock models, JSON schema validation, serialization, and database mirroring."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import jsonschema  # type: ignore[import-untyped]  # type check workaround
from pydantic import ConfigDict, Field, PrivateAttr, field_serializer, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.enums import Severity
from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import new_id
from app.core.types import FrozenModel
from app.db.models_ext import TechComponent

_SCHEMA_PATH: Final[Path] = Path(__file__).parent / "tech-lock.schema.json"
_SCHEMA_CACHE: dict[str, object] | None = None


def _normalize_id(cid: str) -> str:
    """Normalize a component id for case- and underscore-insensitive lookups."""
    return cid.strip().lower().replace("_", "-")


def _get_schema() -> dict[str, object]:
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is None:
        if not _SCHEMA_PATH.is_file():
            raise NotFoundError(f"Tech-lock schema file not found at {_SCHEMA_PATH}")
        with _SCHEMA_PATH.open("r", encoding="utf-8") as f:
            _SCHEMA_CACHE = json.load(f)
    return _SCHEMA_CACHE


class Vuln(FrozenModel):
    """Vulnerability record associated with a locked component."""

    id: str
    severity: Severity
    fixed_in: str | None
    _orig_sev: str | None = PrivateAttr(default=None)

    @field_validator("severity", mode="before")
    @classmethod
    def _validate_severity(cls, val: object) -> object:
        if isinstance(val, str) and val.upper() == "MODERATE":
            return Severity.MEDIUM
        return val

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)
        raw_sev = data.get("severity")
        if isinstance(raw_sev, str) and raw_sev.upper() == "MODERATE":
            self._orig_sev = raw_sev

    @field_serializer("severity")
    def _serialize_severity(self, val: Severity) -> str:
        if self._orig_sev:
            return self._orig_sev
        return val.value


class WindowsInfo(FrozenModel):
    """Windows artifact and build requirements metadata."""

    binary_artifact: bool
    native_build_required: bool


class Rejected(FrozenModel):
    """Record of a newer version rejected by policy."""

    version: str
    reason: str


class Source(FrozenModel):
    """Provenance audit record for registry data fetched during locking."""

    url: str
    retrieved_at: str
    sha256: str


class Component(FrozenModel):
    """Locked third-party or runtime component record."""

    id: str
    kind: str
    pinned: str | None
    pinned_released_at: str | None
    latest_stable: str | None
    latest_released_at: str | None
    status: str
    eol_date: str | None
    vulns: list[Vuln]
    license: str | None
    windows: WindowsInfo
    rejected_newer: list[Rejected]
    sources: list[Source]
    decision: str
    adr: str | None


class TechLock(FrozenModel):
    """The complete Gladron tech-lock document."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    schema_: int = Field(alias="schema")
    generated_at: str
    policy_sha256: str
    components: list[Component] = Field(default_factory=list)

    def get(self, component_id: str) -> Component | None:
        """Find a component by id (case-insensitive, treating '_' and '-' as equivalent)."""
        target = _normalize_id(component_id)
        for c in self.components:
            if _normalize_id(c.id) == target:
                return c
        return None

    def pinned_version(self, component_id: str) -> str | None:
        """Return the pinned version string of a component, or None if not found or unpinned."""
        comp = self.get(component_id)
        return comp.pinned if comp is not None else None


@dataclass(frozen=True, slots=True)
class LockDiff:
    """Summary of added, removed, and changed components between two locks."""

    added: tuple[str, ...]
    removed: tuple[str, ...]
    changed: tuple[tuple[str, str | None, str | None], ...]


def validate_lock_dict(data: Mapping[str, object]) -> None:
    """Validate a tech-lock dictionary against the packaged JSON schema."""
    schema = _get_schema()
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    if errors:
        paths: list[str] = []
        messages: list[str] = []
        for err in errors[:5]:
            path_str = "/" + "/".join(str(p) for p in err.path) if err.path else "/"
            paths.append(path_str)
            messages.append(f"{path_str}: {err.message}")
        raise ValidationFailure(
            f"Tech-lock schema validation failed at: {', '.join(paths)}",
            details={"paths": paths, "errors": messages},
        )


def load_lock(path: Path) -> TechLock:
    """Load, validate, and parse a TechLock document from a JSON file."""
    if not path.is_file():
        raise NotFoundError(f"Tech-lock file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except Exception as exc:
        raise ValidationFailure(f"Failed to read JSON from {path}: {exc}") from None

    if not isinstance(data, Mapping):
        raise ValidationFailure(f"Tech-lock root must be a dict, got {type(data).__name__}")

    validate_lock_dict(data)
    try:
        return TechLock.model_validate(data)
    except Exception as exc:
        raise ValidationFailure(f"Failed to instantiate TechLock model: {exc}") from None


def dump_lock(lock: TechLock, *, sort_components: bool = False) -> str:
    """Serialize TechLock to canonical JSON with 2-space indentation and LF newline.

    Matches the spike script's format (preserving component order by default) to ensure
    exact byte-for-byte round-tripping with tech-lock.json.
    """
    raw = lock.model_dump(by_alias=True, mode="json")
    if sort_components:
        comps = raw.get("components")
        if isinstance(comps, list):
            raw["components"] = sorted(comps, key=lambda c: str(c.get("id", "")))
    return json.dumps(raw, indent=2, ensure_ascii=False) + "\n"


def write_lock(path: Path, lock: TechLock) -> None:
    """Validate and atomically write a TechLock document to disk."""
    content = dump_lock(lock)
    raw = json.loads(content)
    validate_lock_dict(raw)

    dir_path = path.parent
    dir_path.mkdir(parents=True, exist_ok=True)
    temp_path = dir_path / f".tmp_{new_id()}.json"
    try:
        temp_path.write_text(content, encoding="utf-8", newline="\n")
        temp_path.replace(path)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError as err:
                _ = err


def diff_locks(old: TechLock, new: TechLock) -> LockDiff:
    """Compute structural differences in component pinned versions between two locks."""
    old_map = {c.id: c for c in old.components}
    new_map = {c.id: c for c in new.components}

    added = tuple(sorted(cid for cid in new_map if cid not in old_map))
    removed = tuple(sorted(cid for cid in old_map if cid not in new_map))
    changed = tuple(
        sorted(
            (cid, old_map[cid].pinned, new_map[cid].pinned)
            for cid in old_map
            if cid in new_map and old_map[cid].pinned != new_map[cid].pinned
        )
    )
    return LockDiff(added=added, removed=removed, changed=changed)


def add_component(lock: TechLock, component: Component) -> TechLock:
    """Add a new component to the lock. Raises ValidationFailure if id exists."""
    if lock.get(component.id) is not None:
        raise ValidationFailure(f"Component {component.id!r} already exists in tech-lock")

    new_components = [*lock.components, component]
    return TechLock(
        schema_=lock.schema_,
        generated_at=lock.generated_at,
        policy_sha256=lock.policy_sha256,
        components=new_components,
    )


def replace_pinned(
    lock: TechLock,
    component_id: str,
    *,
    pinned: str,
    released_at: str,
    decision: str,
    sources: Sequence[Source],
) -> TechLock:
    """Replace pinned version and update metadata for a component in the lock."""
    target = _normalize_id(component_id)
    found = False
    new_components: list[Component] = []

    for c in lock.components:
        if _normalize_id(c.id) == target:
            found = True
            updated = c.model_copy(
                update={
                    "pinned": pinned,
                    "pinned_released_at": released_at,
                    "decision": decision,
                    "sources": list(sources),
                }
            )
            new_components.append(updated)
        else:
            new_components.append(c)

    if not found:
        raise NotFoundError(f"Component {component_id!r} not found in tech-lock")

    return TechLock(
        schema_=lock.schema_,
        generated_at=lock.generated_at,
        policy_sha256=lock.policy_sha256,
        components=new_components,
    )


def mirror_to_db(
    session_factory: Callable[[], Session],
    project_id: str | None,
    lock: TechLock,
) -> int:
    """Upsert lock components into the database, handling SQLite NULL project constraints."""
    with session_factory() as session:
        if project_id is None:
            stmt = select(TechComponent).where(TechComponent.project_id.is_(None))
        else:
            stmt = select(TechComponent).where(TechComponent.project_id == project_id)

        existing_rows = list(session.scalars(stmt).all())
        existing_map = {row.component_id: row for row in existing_rows}
        current_ids = {c.id for c in lock.components}

        # Remove rows for components no longer in the lock
        for comp_id, row in list(existing_map.items()):
            if comp_id not in current_ids:
                session.delete(row)
                del existing_map[comp_id]

        # Upsert components currently in the lock
        for c in lock.components:
            existing_row = existing_map.get(c.id)
            c_dict = c.model_dump(mode="json")
            if existing_row is not None:
                existing_row.kind = c.kind
                existing_row.pinned = c.pinned
                existing_row.latest_stable = c.latest_stable
                existing_row.status = c.status
                existing_row.license = c.license
                existing_row.data_json = c_dict
            else:
                new_row = TechComponent(
                    id=new_id(),
                    project_id=project_id,
                    component_id=c.id,
                    kind=c.kind,
                    pinned=c.pinned,
                    latest_stable=c.latest_stable,
                    status=c.status,
                    license=c.license,
                    data_json=c_dict,
                )
                session.add(new_row)
                existing_map[c.id] = new_row

        session.commit()
        return len(lock.components)
