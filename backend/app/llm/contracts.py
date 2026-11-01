"""Contract freeze verification, architecture revision request (ARR) workflow, and hash tracking."""

from __future__ import annotations

import fnmatch
import hashlib
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ArrStatus
from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import new_id, utcnow
from app.core.redactor import get_redactor
from app.core.types import FrozenModel
from app.db.models_core import Project
from app.db.models_ext import Arr, ContractFreeze
from app.memory.actor import UserActor, require_user
from app.memory.adr import AdrService, draft_from_facts
from app.memory.brain_store import validate_project_id

SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {".git", "node_modules", ".venv", "graphify-out", ".gladron"}
)

FROZEN_MESSAGE: Final[str] = (
    "The contract is frozen. Open an Architecture Revision Request (gladron_request_contract_change)."
)


def hash_file(path: Path) -> str:
    """Compute deterministic SHA-256 digest of exact raw file bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True, slots=True)
class ContractFreezeView:
    """Immutable view of a contract snapshot and its file hashes."""

    contract_version: int
    files: dict[str, str]


@dataclass(frozen=True, slots=True)
class FrozenViolation:
    """Discrepancy detected between frozen contract hashes and working tree files."""

    path: str
    kind: Literal["modified", "deleted", "renamed_from"]
    expected_sha: str
    actual_sha: str | None


def freeze_contract(
    session_factory: sessionmaker[Session],
    project_id: str,
    module_id: str,
    repo: Path,
    patterns: Sequence[str],
) -> ContractFreezeView:
    """Expand contract file globs, hash contents, record a new freeze snapshot, and increment version."""
    valid_id = validate_project_id(project_id)
    files_map: dict[str, str] = {}

    for file_path in sorted(repo.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(repo).as_posix()
        parts = set(rel.split("/"))
        if parts & SKIP_DIRS:
            continue

        matched = False
        for pat in patterns:
            norm_pat = pat.replace("\\", "/")
            if file_path.relative_to(repo).match(norm_pat) or fnmatch.fnmatch(rel, norm_pat):
                matched = True
                break

        if matched:
            files_map[rel] = hash_file(file_path)

    if not files_map:
        raise ValidationFailure("contract module produced no files")

    with session_factory() as session:
        proj = session.get(Project, valid_id)
        if proj is None:
            raise NotFoundError(
                f"Project {valid_id!r} not found", details={"project_id": valid_id}
            )

        new_version = proj.contract_version + 1
        proj.contract_version = new_version

        freeze_record = ContractFreeze(
            id=new_id(),
            project_id=valid_id,
            contract_version=new_version,
            files_json=files_map,
            module_id=module_id,
        )
        session.add(freeze_record)
        session.commit()

        return ContractFreezeView(contract_version=new_version, files=files_map)


def current_freeze(
    session_factory: sessionmaker[Session],
    project_id: str,
) -> ContractFreezeView | None:
    """Return the newest contract freeze snapshot for the project, or None if unfrozen."""
    valid_id = validate_project_id(project_id)
    with session_factory() as session:
        stmt = (
            select(ContractFreeze)
            .where(ContractFreeze.project_id == valid_id)
            .order_by(ContractFreeze.contract_version.desc())
            .limit(1)
        )
        row = session.scalars(stmt).first()
        if row is None:
            return None
        clean_files = {k: v for k, v in row.files_json.items() if not k.startswith("__")}
        return ContractFreezeView(contract_version=row.contract_version, files=clean_files)


def check_frozen(
    repo: Path,
    frozen: Mapping[str, str],
    *,
    changed_paths: Collection[str] | None = None,
) -> list[FrozenViolation]:
    """Check working directory files against frozen contract hashes."""
    violations: list[FrozenViolation] = []
    norm_changed = (
        {p.replace("\\", "/") for p in changed_paths} if changed_paths is not None else None
    )

    for rel_path, expected_sha in sorted(frozen.items()):
        if rel_path.startswith("__"):
            continue
        if norm_changed is not None and rel_path not in norm_changed:
            continue

        file_path = repo / rel_path
        if not file_path.is_file():
            violations.append(
                FrozenViolation(
                    path=rel_path,
                    kind="deleted",
                    expected_sha=expected_sha,
                    actual_sha=None,
                )
            )
        else:
            actual_sha = hash_file(file_path)
            if actual_sha != expected_sha:
                violations.append(
                    FrozenViolation(
                        path=rel_path,
                        kind="modified",
                        expected_sha=expected_sha,
                        actual_sha=actual_sha,
                    )
                )

    return violations


class ArrView(FrozenModel):
    """Immutable projection of an Architecture Revision Request."""

    id: str
    project_id: str
    module_id: str | None
    kind: Literal["contract", "adr"]
    target: str
    title: str
    justification: str
    proposed_diff: str
    status: ArrStatus
    decision_note: str | None
    created_at: datetime
    decided_at: datetime | None


def _row_to_arr_view(row: Arr) -> ArrView:
    """Construct an ArrView from an Arr database model row."""
    title_str = row.title
    kind: Literal["contract", "adr"] = "contract"
    target: str = "contract"
    clean_title: str = title_str

    if title_str.startswith("[contract] "):
        kind = "contract"
        target = "contract"
        clean_title = title_str[len("[contract] ") :]
    else:
        m = re.match(r"^\[adr:([^\]]+)\]\s*(.*)$", title_str)
        if m:
            kind = "adr"
            target = m.group(1).strip()
            clean_title = m.group(2)
        else:
            m_c = re.match(r"^\[contract:([^\]]+)\]\s*(.*)$", title_str)
            if m_c:
                kind = "contract"
                target = m_c.group(1).strip()
                clean_title = m_c.group(2)

    return ArrView(
        id=row.id,
        project_id=row.project_id,
        module_id=row.module_id,
        kind=kind,
        target=target,
        title=clean_title,
        justification=row.justification,
        proposed_diff=row.proposed_diff,
        status=row.status,
        decision_note=row.decision_note if row.decision_note else None,
        created_at=row.created_at,
        decided_at=row.decided_at,
    )


class ArrService:
    """Service managing Architecture Revision Requests and contract modification approval lifecycles."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        adrs: AdrService,
        *,
        on_open: Callable[[str, str], None] | None = None,
        dirty_marker: Callable[[str], list[str]] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self.adrs = adrs
        self._on_open = on_open
        self._dirty_marker = dirty_marker

    def open(
        self,
        project_id: str,
        *,
        kind: Literal["contract", "adr"],
        target: str,
        title: str,
        justification: str,
        proposed_diff: str,
        module_id: str | None = None,
    ) -> str:
        """Create an open Architecture Revision Request or return existing duplicate."""
        valid_id = validate_project_id(project_id)
        redactor = get_redactor()

        clean_title_raw = redactor.redact(title.strip())[:300]
        clean_justification = redactor.redact(justification.strip())[:4000]
        clean_diff = redactor.redact(proposed_diff.strip())[:50000]

        prefix = (
            f"[contract:{target.strip()}] "
            if (kind == "contract" and target and target != "contract")
            else ("[contract] " if kind == "contract" else f"[adr:{target.strip()}] ")
        )
        stored_title = (prefix + clean_title_raw)[:300]

        with self._session_factory() as session:
            # Check for an identical OPEN ARR for the same target
            stmt = select(Arr).where(
                Arr.project_id == valid_id,
                Arr.status == ArrStatus.OPEN,
            )
            for row in session.scalars(stmt).all():
                if row.title == stored_title:
                    return row.id

            arr_id = new_id()
            new_arr = Arr(
                id=arr_id,
                project_id=valid_id,
                module_id=module_id,
                title=stored_title,
                justification=clean_justification,
                proposed_diff=clean_diff,
                status=ArrStatus.OPEN,
                decision_note="",
            )
            session.add(new_arr)
            session.commit()

        if self._on_open is not None:
            self._on_open(valid_id, arr_id)

        return arr_id

    def list(
        self,
        project_id: str,
        status: ArrStatus | None = None,
    ) -> list[ArrView]:
        """List ARRs for a project, optionally filtered by status, ordered newest first."""
        valid_id = validate_project_id(project_id)
        with self._session_factory() as session:
            stmt = select(Arr).where(Arr.project_id == valid_id)
            if status is not None:
                stmt = stmt.where(Arr.status == status)
            stmt = stmt.order_by(Arr.created_at.desc())
            rows = session.scalars(stmt).all()
            return [_row_to_arr_view(r) for r in rows]

    def get(self, arr_id: str) -> ArrView:
        """Retrieve an ARR by identifier."""
        with self._session_factory() as session:
            row = session.get(Arr, arr_id)
            if row is None:
                raise NotFoundError(f"ARR {arr_id!r} not found", details={"arr_id": arr_id})
            return _row_to_arr_view(row)

    def approve(
        self,
        arr_id: str,
        *,
        actor: UserActor,
        note: str = "",
    ) -> ArrView:
        """Approve an open ARR, updating contract version/ADR records and marking blast radius dirty."""
        require_user(actor)

        # 1. Validate that the ARR exists and is in OPEN status
        view = self.get(arr_id)
        if view.status != ArrStatus.OPEN:
            raise ValidationFailure(
                f"Cannot approve ARR {arr_id!r} in status {view.status.value}; only OPEN allowed",
                details={"arr_id": arr_id, "status": view.status.value},
            )

        with self._session_factory() as session:
            proj_peek = session.get(Project, view.project_id)
            if proj_peek is None:
                raise NotFoundError(
                    f"Project {view.project_id!r} not found",
                    details={"project_id": view.project_id},
                )
            next_contract_version = proj_peek.contract_version + 1

        # 2. Execute ADR operations outside the ARR transaction to prevent nested SQLite locks
        if view.kind == "contract":
            adr_key = self.adrs.next_key(view.project_id)
            adr_doc = draft_from_facts(
                key=adr_key,
                module_order=0,
                module_title=f"Contract Revision v{next_contract_version}: {view.title}",
                diff_stat=view.proposed_diff[:2000],
                decisions=[f"Approved contract change from ARR {arr_id}: {note or view.title}"],
                findings_summary=[],
                new_dependencies=[],
                on=date.today(),
            )
            self.adrs.create(view.project_id, adr_doc)

            dirty_ids: list[str] = []
            if self._dirty_marker is not None:
                dirty_ids = self._dirty_marker(view.project_id)

            recorded_note = (
                f"{note.strip()}\nDirty modules: {', '.join(dirty_ids)}"
                if dirty_ids
                else note.strip()
            )
        else:
            new_adr_key = self.adrs.next_key(view.project_id)
            adr_doc = draft_from_facts(
                key=new_adr_key,
                module_order=0,
                module_title=f"Replacement for {view.target}: {view.title}",
                diff_stat=view.proposed_diff[:2000],
                decisions=[f"Supersedes {view.target} via ARR {arr_id}: {note or view.title}"],
                findings_summary=[],
                new_dependencies=[],
                on=date.today(),
            )
            self.adrs.create(view.project_id, adr_doc)
            self.adrs.supersede(view.project_id, view.target, new_adr_key, actor=actor)
            recorded_note = note.strip()

        # 3. Commit ARR approval, contract freeze row, and version bump
        with self._session_factory() as session:
            row = session.get(Arr, arr_id)
            if row is None:
                raise NotFoundError(f"ARR {arr_id!r} not found", details={"arr_id": arr_id})

            if row.status != ArrStatus.OPEN:
                raise ValidationFailure(
                    f"Cannot approve ARR {arr_id!r} in status {row.status.value}; only OPEN allowed",
                    details={"arr_id": arr_id, "status": row.status.value},
                )

            proj = session.get(Project, row.project_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {row.project_id!r} not found",
                    details={"project_id": row.project_id},
                )

            if view.kind == "contract":
                proj.contract_version = next_contract_version
                latest_freeze = session.scalars(
                    select(ContractFreeze)
                    .where(ContractFreeze.project_id == proj.id)
                    .order_by(ContractFreeze.contract_version.desc())
                    .limit(1)
                ).first()

                files_copy = dict(latest_freeze.files_json) if latest_freeze else {}
                files_copy["__pending_arr__"] = arr_id

                new_freeze = ContractFreeze(
                    id=new_id(),
                    project_id=proj.id,
                    contract_version=proj.contract_version,
                    files_json=files_copy,
                    module_id=row.module_id,
                )
                session.add(new_freeze)

            row.status = ArrStatus.APPROVED
            row.decided_at = utcnow()
            row.decision_note = recorded_note
            session.commit()

            return _row_to_arr_view(row)

    def reject(
        self,
        arr_id: str,
        *,
        actor: UserActor,
        note: str = "",
    ) -> ArrView:
        """Reject an open ARR."""
        require_user(actor)

        with self._session_factory() as session:
            row = session.get(Arr, arr_id)
            if row is None:
                raise NotFoundError(f"ARR {arr_id!r} not found", details={"arr_id": arr_id})

            if row.status != ArrStatus.OPEN:
                raise ValidationFailure(
                    f"Cannot reject ARR {arr_id!r} in status {row.status.value}; only OPEN allowed",
                    details={"arr_id": arr_id, "status": row.status.value},
                )

            row.status = ArrStatus.REJECTED
            row.decided_at = utcnow()
            row.decision_note = note.strip()
            session.commit()

            return _row_to_arr_view(row)
