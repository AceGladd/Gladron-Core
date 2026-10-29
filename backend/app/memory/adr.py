"""Architecture Decision Record (ADR) domain model, deterministic parser, and service."""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from collections.abc import Callable, Sequence
from datetime import date
from typing import Any, Final

from pydantic import Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import AdrStatus
from app.core.errors import (
    NotFoundError,
    PolicyViolation,
    ValidationFailure,
)
from app.core.ids import new_id
from app.core.redactor import get_redactor
from app.core.types import FrozenModel
from app.db import models_core, models_ext
from app.db.session import session_scope
from app.memory.actor import UserActor, require_user
from app.memory.brain_store import BrainStore

__all__ = [
    "ADR_TRANSITIONS",
    "AdrDoc",
    "AdrService",
    "EnforceRules",
    "adr_filename",
    "apply_polished_body",
    "draft_from_facts",
    "merge_enforce",
    "parse_adr",
    "render_adr",
    "slugify",
]

_LAYER_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_./-]+(->[a-z0-9_./-]+)+$")
_PLAIN_ITEM_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_./:@+<>=~^* -]+$")
_KEY_PATTERN: Final[re.Pattern[str]] = re.compile(r"^ADR-\d{3,4}$")


class EnforceRules(FrozenModel):
    """Enforceable architectural constraints extracted from an accepted ADR."""

    forbidden_dependencies: tuple[str, ...] = ()
    required_layers: tuple[str, ...] = ()
    forbidden_imports: tuple[str, ...] = ()
    runtime_constraints: dict[str, str] = Field(default_factory=dict)
    no_network_at_runtime_for: tuple[str, ...] = ()

    @field_validator(
        "forbidden_dependencies",
        "forbidden_imports",
        "no_network_at_runtime_for",
        mode="after",
    )
    @classmethod
    def _validate_plain_tuples(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if len(v) > 100:
            raise ValueError("tuple holds at most 100 entries")
        for item in v:
            if len(item) > 200:
                raise ValueError("entry holds at most 200 characters")
        return v

    @field_validator("required_layers", mode="after")
    @classmethod
    def _validate_required_layers(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if len(v) > 100:
            raise ValueError("tuple holds at most 100 entries")
        for item in v:
            if len(item) > 200:
                raise ValueError("entry holds at most 200 characters")
            if not _LAYER_PATTERN.match(item):
                raise ValueError(
                    f"required_layers entry '{item}' must match pattern '^[a-z0-9_./-]+(->[a-z0-9_./-]+)+$'"
                )
        return v

    def is_empty(self) -> bool:
        """Return True when all rule collections are empty."""
        return not (
            self.forbidden_dependencies
            or self.required_layers
            or self.forbidden_imports
            or self.runtime_constraints
            or self.no_network_at_runtime_for
        )


def merge_enforce(items: Sequence[EnforceRules]) -> EnforceRules:
    """Merge sequence of EnforceRules preserving order and unioning constraints."""

    def merge_tuple(getter: Callable[[EnforceRules], tuple[str, ...]]) -> tuple[str, ...]:
        seen: set[str] = set()
        res: list[str] = []
        for it in items:
            for entry in getter(it):
                if entry not in seen:
                    seen.add(entry)
                    res.append(entry)
        return tuple(res)

    rc: dict[str, str] = {}
    for it in items:
        rc.update(it.runtime_constraints)

    return EnforceRules(
        forbidden_dependencies=merge_tuple(lambda r: r.forbidden_dependencies),
        required_layers=merge_tuple(lambda r: r.required_layers),
        forbidden_imports=merge_tuple(lambda r: r.forbidden_imports),
        runtime_constraints=rc,
        no_network_at_runtime_for=merge_tuple(lambda r: r.no_network_at_runtime_for),
    )


class AdrDoc(FrozenModel):
    """Architecture Decision Record document representation."""

    key: str = Field(pattern=r"^ADR-\d{3,4}$")
    title: str = Field(min_length=1, max_length=300)
    status: AdrStatus = AdrStatus.PROPOSED
    date: date
    supersedes: str | None = Field(default=None, pattern=r"^ADR-\d{3,4}$")
    enforce: EnforceRules = Field(default_factory=EnforceRules)
    body_markdown: str = Field(default="", max_length=60000)


def slugify(title: str) -> str:
    """Generate ASCII alphanumeric lowercase slug capped at 50 chars."""
    preprocessed = title.replace("\u0131", "i").replace("\u0130", "i")
    decomposed = unicodedata.normalize("NFKD", preprocessed)
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii").lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")
    collapsed = re.sub(r"-+", "-", cleaned)
    slug = collapsed[:50].rstrip("-")
    return slug if slug else "untitled"


def adr_filename(doc: AdrDoc) -> str:
    """Compute standard ADR filename <key>-<slug>.md."""
    return f"{doc.key}-{slugify(doc.title)}.md"


def render_adr(doc: AdrDoc) -> str:
    """Render deterministic ADR markdown document with strict front matter."""
    lines: list[str] = [
        "---",
        f"id: {doc.key}",
        f"title: {json.dumps(doc.title, ensure_ascii=False)}",
        f"status: {doc.status.value}",
        f"date: {doc.date.isoformat()}",
    ]
    if doc.supersedes is not None:
        lines.append(f"supersedes: {doc.supersedes}")

    enf = doc.enforce
    if enf.is_empty():
        lines.append("enforce: {}")
    else:
        lines.append("enforce:")
        if enf.forbidden_dependencies:
            items_str = ", ".join(json.dumps(x, ensure_ascii=False) for x in enf.forbidden_dependencies)
            lines.append(f"  forbidden_dependencies: [{items_str}]")
        if enf.required_layers:
            items_str = ", ".join(json.dumps(x, ensure_ascii=False) for x in enf.required_layers)
            lines.append(f"  required_layers: [{items_str}]")
        if enf.forbidden_imports:
            items_str = ", ".join(json.dumps(x, ensure_ascii=False) for x in enf.forbidden_imports)
            lines.append(f"  forbidden_imports: [{items_str}]")
        if enf.runtime_constraints:
            items_list = [
                f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
                for k, v in sorted(enf.runtime_constraints.items())
            ]
            lines.append(f"  runtime_constraints: {{{', '.join(items_list)}}}")
        if enf.no_network_at_runtime_for:
            items_str = ", ".join(json.dumps(x, ensure_ascii=False) for x in enf.no_network_at_runtime_for)
            lines.append(f"  no_network_at_runtime_for: [{items_str}]")

    lines.append("---")
    header = "\n".join(lines)
    stripped_body = doc.body_markdown.strip()
    if stripped_body:
        return f"{header}\n\n{stripped_body}\n"
    return f"{header}\n\n"


def _parse_flow_item(item: str, line_no: int) -> str:
    """Parse single flow item, either JSON-quoted string or validated plain scalar."""
    item = item.strip()
    if not item:
        raise ValidationFailure(f"line {line_no}: empty item in flow collection")
    if item.startswith(("&", "*")):
        raise ValidationFailure(f"line {line_no}: anchors are not allowed")
    if item.startswith('"'):
        try:
            val = json.loads(item)
            if not isinstance(val, str):
                raise ValidationFailure(f"line {line_no}: expected string in quotes")
            return val
        except json.JSONDecodeError as exc:
            raise ValidationFailure(f"line {line_no}: invalid JSON string in flow collection: {exc}") from exc
    if not _PLAIN_ITEM_PATTERN.match(item):
        raise ValidationFailure(f"line {line_no}: plain item '{item}' contains invalid characters")
    return item


def _parse_flow_list(raw: str, line_no: int) -> tuple[str, ...]:
    """Parse flow list [a, 'b'] into tuple of strings."""
    s = raw.strip()
    if s.startswith(("&", "*")):
        raise ValidationFailure(f"line {line_no}: anchors are not allowed")
    if not (s.startswith("[") and s.endswith("]")):
        raise ValidationFailure(f"line {line_no}: flow list must be enclosed in '[' and ']'")
    inner = s[1:-1].strip()
    if not inner:
        return ()

    items: list[str] = []
    current: list[str] = []
    in_quotes = False
    escape = False

    for ch in inner:
        if escape:
            current.append(ch)
            escape = False
        elif ch == "\\":
            current.append(ch)
            escape = True
        elif ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
        elif ch == "," and not in_quotes:
            item_str = "".join(current).strip()
            if not item_str:
                raise ValidationFailure(f"line {line_no}: empty item in flow list")
            items.append(_parse_flow_item(item_str, line_no))
            current = []
        elif ch in ("[", "{") and not in_quotes:
            raise ValidationFailure(f"line {line_no}: nested collections not allowed in flow list")
        else:
            current.append(ch)

    if in_quotes:
        raise ValidationFailure(f"line {line_no}: unterminated quote in flow list")

    last_item = "".join(current).strip()
    if not last_item:
        raise ValidationFailure(f"line {line_no}: trailing comma or empty item in flow list")
    items.append(_parse_flow_item(last_item, line_no))

    return tuple(items)


def _parse_flow_mapping(raw: str, line_no: int) -> dict[str, str]:
    """Parse flow mapping {k: 'v'} into dict of strings."""
    s = raw.strip()
    if s.startswith(("&", "*")):
        raise ValidationFailure(f"line {line_no}: anchors are not allowed")
    if not (s.startswith("{") and s.endswith("}")):
        raise ValidationFailure(f"line {line_no}: flow mapping must be enclosed in '{{' and '}}'")
    inner = s[1:-1].strip()
    if not inner:
        return {}

    entries: list[str] = []
    current: list[str] = []
    in_quotes = False
    escape = False

    for ch in inner:
        if escape:
            current.append(ch)
            escape = False
        elif ch == "\\":
            current.append(ch)
            escape = True
        elif ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
        elif ch == "," and not in_quotes:
            entry_str = "".join(current).strip()
            if not entry_str:
                raise ValidationFailure(f"line {line_no}: empty entry in flow mapping")
            entries.append(entry_str)
            current = []
        elif ch in ("[", "{") and not in_quotes:
            raise ValidationFailure(f"line {line_no}: nested collections not allowed in flow mapping")
        else:
            current.append(ch)

    if in_quotes:
        raise ValidationFailure(f"line {line_no}: unterminated quote in flow mapping")

    last_entry = "".join(current).strip()
    if not last_entry:
        raise ValidationFailure(f"line {line_no}: trailing comma or empty entry in flow mapping")
    entries.append(last_entry)

    res: dict[str, str] = {}
    for entry in entries:
        colon_idx = -1
        e_in_quotes = False
        e_escape = False
        for idx, ch in enumerate(entry):
            if e_escape:
                e_escape = False
            elif ch == "\\":
                e_escape = True
            elif ch == '"':
                e_in_quotes = not e_in_quotes
            elif ch == ":" and not e_in_quotes:
                colon_idx = idx
                break
        if colon_idx == -1:
            raise ValidationFailure(f"line {line_no}: invalid mapping entry '{entry}'")
        raw_k = entry[:colon_idx].strip()
        raw_v = entry[colon_idx + 1 :].strip()
        k = _parse_flow_item(raw_k, line_no)
        v = _parse_flow_item(raw_v, line_no)
        if k in res:
            raise ValidationFailure(f"line {line_no}: duplicate mapping key '{k}'")
        res[k] = v

    return res


def _parse_scalar(raw: str, line_no: int) -> str:
    """Parse top-level scalar value decoding JSON quotes when present."""
    raw = raw.strip()
    if not raw:
        raise ValidationFailure(f"line {line_no}: value cannot be empty")
    if raw.startswith(("&", "*")):
        raise ValidationFailure(f"line {line_no}: anchors are not allowed")
    if raw.startswith('"'):
        try:
            val = json.loads(raw)
            if not isinstance(val, str):
                raise ValidationFailure(f"line {line_no}: expected string in quotes")
            return val
        except json.JSONDecodeError as exc:
            raise ValidationFailure(f"line {line_no}: invalid JSON string: {exc}") from exc
    return raw


def parse_adr(markdown: str) -> AdrDoc:
    """Parse markdown ADR document verifying strict deterministic front matter subset."""
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        raise ValidationFailure("line 1: document must start with front matter marker '---'")

    lines = normalized.split("\n")
    closing_idx = -1
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            closing_idx = idx
            break

    if closing_idx == -1:
        raise ValidationFailure(f"line {len(lines)}: unclosed front matter marker '---'")

    body = "\n".join(lines[closing_idx + 1 :])

    top_level_keys: dict[str, tuple[int, str]] = {}
    enforce_rules: EnforceRules | None = None
    in_enforce_block = False
    enforce_keys: set[str] = set()
    enforce_dict: dict[str, Any] = {}

    for idx in range(1, closing_idx):
        line_no = idx + 1
        raw_line = lines[idx]

        if "\t" in raw_line:
            raise ValidationFailure(f"line {line_no}: tab characters are not allowed")

        if in_enforce_block:
            if raw_line.startswith("   "):
                msg = f"line {line_no}: nested blocks deeper than two levels are not supported"
                raise ValidationFailure(msg)
            if raw_line.startswith("  "):
                content = raw_line[2:]
                k, sep, v_str = content.partition(":")
                if not sep:
                    raise ValidationFailure(f"line {line_no}: invalid enforce line format")
                enf_key = k.strip()
                v_str = v_str.strip()
                if not enf_key:
                    raise ValidationFailure(f"line {line_no}: empty enforce key")
                if enf_key in enforce_keys:
                    raise ValidationFailure(f"line {line_no}: duplicate enforce key '{enf_key}'")
                enforce_keys.add(enf_key)
                if enf_key not in {
                    "forbidden_dependencies",
                    "required_layers",
                    "forbidden_imports",
                    "runtime_constraints",
                    "no_network_at_runtime_for",
                }:
                    raise ValidationFailure(f"line {line_no}: unknown enforce key '{enf_key}'")

                if enf_key == "runtime_constraints":
                    enforce_dict[enf_key] = _parse_flow_mapping(v_str, line_no)
                else:
                    enforce_dict[enf_key] = _parse_flow_list(v_str, line_no)
                continue
            in_enforce_block = False

        if raw_line.startswith(" "):
            raise ValidationFailure(f"line {line_no}: unexpected indentation")

        if not raw_line.strip():
            raise ValidationFailure(f"line {line_no}: unexpected empty line in front matter")

        k, sep, v_str = raw_line.partition(":")
        if not sep:
            raise ValidationFailure(f"line {line_no}: invalid line format, expected 'key: value'")
        top_key = k.strip()
        val_str = v_str.strip()
        if not top_key:
            raise ValidationFailure(f"line {line_no}: empty key")
        if top_key in top_level_keys:
            raise ValidationFailure(f"line {line_no}: duplicate key '{top_key}'")

        if top_key not in {"id", "title", "status", "date", "supersedes", "enforce"}:
            raise ValidationFailure(f"line {line_no}: unknown top-level key '{top_key}'")

        top_level_keys[top_key] = (line_no, val_str)

        if top_key == "enforce":
            if val_str == "{}":
                enforce_rules = EnforceRules()
            elif val_str == "":
                in_enforce_block = True
            else:
                msg = f"line {line_no}: enforce must be '{{}}' or followed by indented block"
                raise ValidationFailure(msg)

    if enforce_rules is None:
        try:
            enforce_rules = EnforceRules(**enforce_dict)
        except (ValidationError, ValueError) as exc:
            raise ValidationFailure(f"line {closing_idx}: invalid enforce rules: {exc}") from exc

    if "id" not in top_level_keys:
        raise ValidationFailure(f"line {closing_idx}: missing required field 'id'")
    id_line, id_raw = top_level_keys["id"]
    id_val = _parse_scalar(id_raw, id_line)
    if not _KEY_PATTERN.match(id_val):
        raise ValidationFailure(f"line {id_line}: invalid ADR key '{id_val}'")

    if "status" not in top_level_keys:
        raise ValidationFailure(f"line {closing_idx}: missing required field 'status'")
    status_line, status_raw = top_level_keys["status"]
    status_val = _parse_scalar(status_raw, status_line)
    try:
        status_enum = AdrStatus(status_val)
    except ValueError as exc:
        raise ValidationFailure(f"line {status_line}: invalid status '{status_val}'") from exc

    if "date" not in top_level_keys:
        raise ValidationFailure(f"line {closing_idx}: missing required field 'date'")
    date_line, date_raw = top_level_keys["date"]
    date_str = _parse_scalar(date_raw, date_line)
    try:
        date_parsed = date.fromisoformat(date_str)
    except ValueError as exc:
        raise ValidationFailure(f"line {date_line}: invalid date '{date_str}'") from exc

    sup_val: str | None = None
    if "supersedes" in top_level_keys:
        sup_line, sup_raw = top_level_keys["supersedes"]
        sup_val_str = _parse_scalar(sup_raw, sup_line)
        if sup_val_str:
            if not _KEY_PATTERN.match(sup_val_str):
                raise ValidationFailure(f"line {sup_line}: invalid supersedes key '{sup_val_str}'")
            sup_val = sup_val_str

    if "title" in top_level_keys:
        title_line, title_raw = top_level_keys["title"]
        title_val = _parse_scalar(title_raw, title_line)
        if not (1 <= len(title_val) <= 300):
            raise ValidationFailure(f"line {title_line}: title length must be between 1 and 300 characters")
    else:
        found_title: str | None = None
        for b_line in body.split("\n"):
            stripped = b_line.strip()
            if stripped.startswith("# "):
                heading_text = stripped[2:].strip()
                clean_heading = re.sub(r"^ADR-\d{3,4}:\s*", "", heading_text, flags=re.IGNORECASE).strip()
                if clean_heading:
                    found_title = clean_heading
                    break
        if not found_title:
            raise ValidationFailure(f"line {closing_idx}: missing title in front matter and body")
        if not (1 <= len(found_title) <= 300):
            raise ValidationFailure(f"line {closing_idx}: title length must be between 1 and 300 characters")
        title_val = found_title

    stripped_body = body.strip()
    if len(stripped_body) > 60000:
        raise ValidationFailure(f"line {closing_idx}: body exceeds 60000 characters")

    return AdrDoc(
        key=id_val,
        title=title_val,
        status=status_enum,
        date=date_parsed,
        supersedes=sup_val,
        enforce=enforce_rules,
        body_markdown=stripped_body,
    )


def draft_from_facts(
    *,
    key: str,
    module_order: int,
    module_title: str,
    diff_stat: str,
    decisions: Sequence[str],
    findings_summary: Sequence[str],
    new_dependencies: Sequence[str],
    on: date,
) -> AdrDoc:
    """Construct deterministic ADR draft from execution facts and sanitize secrets."""
    redactor = get_redactor()
    clean_diff = diff_stat.strip()[:2000] if diff_stat.strip() else "None recorded."

    if decisions:
        decisions_block = "\n".join(f"- {d.strip()}" for d in decisions if d.strip()) or "None recorded."
    else:
        decisions_block = "None recorded."

    if new_dependencies:
        deps_list = [f"- {dep.strip()}" for dep in new_dependencies if dep.strip()]
        deps_block = "\n".join(deps_list) or "No new dependencies."
    else:
        deps_block = "No new dependencies."

    if findings_summary:
        capped_findings = [f.strip() for f in findings_summary if f.strip()][:10]
        findings_block = "\n".join(f"- {f}" for f in capped_findings) or "None recorded."
    else:
        findings_block = "None recorded."

    sections = [
        "## Context",
        f"Diff stat: {clean_diff}",
        "",
        "## Decision",
        decisions_block,
        "",
        "## Alternatives rejected",
        "None recorded.",
        "",
        "## Consequences",
        deps_block,
        "",
        "## Security implications",
        findings_block,
    ]
    raw_body = "\n".join(sections)
    redacted_body = redactor.redact(raw_body)
    return AdrDoc(
        key=key,
        title=f"Module {module_order}: {module_title}",
        status=AdrStatus.PROPOSED,
        date=on,
        enforce=EnforceRules(),
        body_markdown=redacted_body,
    )


def apply_polished_body(doc: AdrDoc, polished: str) -> AdrDoc:
    """Replace body_markdown with polished text while protecting front matter integrity."""
    stripped = polished.strip()
    if not stripped:
        raise ValidationFailure("polished body must not be empty")
    if len(polished) > 60000:
        raise ValidationFailure("polished body exceeds maximum length of 60000 characters")
    if stripped.startswith("---") or polished.startswith("---"):
        raise ValidationFailure("polished body cannot start with front matter marker '---'")

    lines = polished.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for i, line in enumerate(lines):
        if line.strip() == "---":
            for next_line in lines[i + 1 : min(i + 4, len(lines))]:
                if next_line.strip().startswith("enforce:"):
                    raise ValidationFailure("detected front matter smuggling attempt in polished body")

    return doc.model_copy(update={"body_markdown": stripped})


ADR_TRANSITIONS: Final[dict[AdrStatus, frozenset[AdrStatus]]] = {
    AdrStatus.PROPOSED: frozenset({AdrStatus.ACCEPTED, AdrStatus.REJECTED}),
    AdrStatus.ACCEPTED: frozenset({AdrStatus.SUPERSEDED}),
    AdrStatus.SUPERSEDED: frozenset(),
    AdrStatus.REJECTED: frozenset(),
}


class AdrService:
    """Service managing ADR persistence, state transitions, and brain mirroring."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        brain_for: Callable[[str], BrainStore],
    ) -> None:
        self._session_factory = session_factory
        self._brain_for = brain_for
        self._lock = threading.Lock()

    def next_key(self, project_id: str) -> str:
        """Compute next ADR key for project, e.g. ADR-001."""
        with session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is None:
                raise NotFoundError(f"project '{project_id}' not found")
            rows = s.scalars(
                select(models_ext.Adr.adr_key).where(models_ext.Adr.project_id == project_id)
            ).all()

        max_num = 0
        pattern = re.compile(r"^ADR-(\d+)$")
        for k in rows:
            m = pattern.match(k)
            if m:
                max_num = max(max_num, int(m.group(1)))
        return f"ADR-{max_num + 1:03d}"

    def create(self, project_id: str, doc: AdrDoc) -> AdrDoc:
        """Create new ADR row and mirror document into project brain."""
        if doc.status in (AdrStatus.SUPERSEDED, AdrStatus.REJECTED):
            raise ValidationFailure(f"status {doc.status.value} not allowed at creation")

        with self._lock, session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is None:
                raise NotFoundError(f"project '{project_id}' not found")

            existing = s.scalar(
                select(models_ext.Adr).where(
                    models_ext.Adr.project_id == project_id,
                    models_ext.Adr.adr_key == doc.key,
                )
            )
            if existing is not None:
                raise ValidationFailure(f"ADR key '{doc.key}' already exists for project '{project_id}'")

            row = models_ext.Adr(
                id=new_id(),
                project_id=project_id,
                adr_key=doc.key,
                title=doc.title,
                status=doc.status,
                body_markdown=doc.body_markdown,
                enforce_json=doc.enforce.model_dump(mode="json"),
                supersedes_key=doc.supersedes,
            )
            s.add(row)

        filename = adr_filename(doc)
        brain = self._brain_for(project_id)
        brain.write_text(f"knowledge/adr/{filename}", render_adr(doc))
        return doc

    def get(self, project_id: str, key: str) -> AdrDoc:
        """Retrieve ADR by key, preserving original date from mirror file when present."""
        with session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is None:
                raise NotFoundError(f"project '{project_id}' not found")
            row = s.scalar(
                select(models_ext.Adr).where(
                    models_ext.Adr.project_id == project_id,
                    models_ext.Adr.adr_key == key,
                )
            )
            if row is None:
                raise NotFoundError(f"ADR '{key}' not found for project '{project_id}'")
            title = row.title
            status = row.status
            supersedes = row.supersedes_key
            enforce_json = dict(row.enforce_json)
            body = row.body_markdown
            fallback_date = row.created_at.date()

        date_val = fallback_date
        brain = self._brain_for(project_id)
        filename = f"{key}-{slugify(title)}.md"
        rel_path = f"knowledge/adr/{filename}"
        if brain.exists(rel_path):
            try:
                mirror_doc = parse_adr(brain.read_text(rel_path))
                date_val = mirror_doc.date
            except (ValidationFailure, OSError):
                date_val = fallback_date

        return AdrDoc(
            key=key,
            title=title,
            status=status,
            date=date_val,
            supersedes=supersedes,
            enforce=EnforceRules.model_validate(enforce_json),
            body_markdown=body,
        )

    def list(self, project_id: str, *, status: AdrStatus | None = None) -> list[AdrDoc]:
        """List all ADRs for project sorted by key."""
        with session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is None:
                raise NotFoundError(f"project '{project_id}' not found")
            query = select(models_ext.Adr.adr_key).where(models_ext.Adr.project_id == project_id)
            if status is not None:
                query = query.where(models_ext.Adr.status == status)
            query = query.order_by(models_ext.Adr.adr_key.asc())
            keys = s.scalars(query).all()

        return [self.get(project_id, k) for k in keys]

    def accept(self, project_id: str, key: str, *, actor: UserActor) -> AdrDoc:
        """Accept proposed ADR with authorized user actor."""
        require_user(actor)
        with self._lock, session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is None:
                raise NotFoundError(f"project '{project_id}' not found")
            row = s.scalar(
                select(models_ext.Adr).where(
                    models_ext.Adr.project_id == project_id,
                    models_ext.Adr.adr_key == key,
                )
            )
            if row is None:
                raise NotFoundError(f"ADR '{key}' not found")
            allowed = ADR_TRANSITIONS.get(row.status, frozenset())
            if AdrStatus.ACCEPTED not in allowed:
                raise ValidationFailure(
                    f"cannot transition ADR '{key}' from {row.status.value} to ACCEPTED"
                )
            row.status = AdrStatus.ACCEPTED

        doc = self.get(project_id, key)
        brain = self._brain_for(project_id)
        brain.write_text(f"knowledge/adr/{adr_filename(doc)}", render_adr(doc))
        return doc

    def reject(self, project_id: str, key: str, *, actor: UserActor) -> AdrDoc:
        """Reject proposed ADR with authorized user actor."""
        require_user(actor)
        with self._lock, session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is None:
                raise NotFoundError(f"project '{project_id}' not found")
            row = s.scalar(
                select(models_ext.Adr).where(
                    models_ext.Adr.project_id == project_id,
                    models_ext.Adr.adr_key == key,
                )
            )
            if row is None:
                raise NotFoundError(f"ADR '{key}' not found")
            allowed = ADR_TRANSITIONS.get(row.status, frozenset())
            if AdrStatus.REJECTED not in allowed:
                raise ValidationFailure(
                    f"cannot transition ADR '{key}' from {row.status.value} to REJECTED"
                )
            row.status = AdrStatus.REJECTED

        doc = self.get(project_id, key)
        brain = self._brain_for(project_id)
        brain.write_text(f"knowledge/adr/{adr_filename(doc)}", render_adr(doc))
        return doc

    def update_draft(
        self,
        project_id: str,
        key: str,
        *,
        actor: UserActor,
        title: str | None = None,
        body_markdown: str | None = None,
        enforce: EnforceRules | None = None,
    ) -> AdrDoc:
        """Update proposed ADR draft fields with authorized user actor."""
        require_user(actor)
        brain = self._brain_for(project_id)
        with self._lock:
            with session_scope(self._session_factory) as s:
                p = s.get(models_core.Project, project_id)
                if p is None:
                    raise NotFoundError(f"project '{project_id}' not found")
                row = s.scalar(
                    select(models_ext.Adr).where(
                        models_ext.Adr.project_id == project_id,
                        models_ext.Adr.adr_key == key,
                    )
                )
                if row is None:
                    raise NotFoundError(f"ADR '{key}' not found")
                if row.status != AdrStatus.PROPOSED:
                    msg = "accepted ADRs are immutable; open an Architecture Revision Request"
                    raise PolicyViolation(msg)

                old_title = row.title
                if title is not None:
                    if not (1 <= len(title) <= 300):
                        raise ValidationFailure("title length must be between 1 and 300 characters")
                    row.title = title
                if body_markdown is not None:
                    if len(body_markdown) > 60000:
                        raise ValidationFailure("body markdown exceeds 60000 characters")
                    row.body_markdown = body_markdown
                if enforce is not None:
                    row.enforce_json = enforce.model_dump(mode="json")

            if title is not None and slugify(title) != slugify(old_title):
                old_file = f"knowledge/adr/{key}-{slugify(old_title)}.md"
                brain.delete(old_file)

        doc = self.get(project_id, key)
        brain.write_text(f"knowledge/adr/{adr_filename(doc)}", render_adr(doc))
        return doc

    def supersede(
        self,
        project_id: str,
        old_key: str,
        new_key: str,
        *,
        actor: UserActor,
    ) -> AdrDoc:
        """Mark accepted ADR as superseded and link new ADR to it."""
        require_user(actor)
        with self._lock, session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is None:
                raise NotFoundError(f"project '{project_id}' not found")
            old_row = s.scalar(
                select(models_ext.Adr).where(
                    models_ext.Adr.project_id == project_id,
                    models_ext.Adr.adr_key == old_key,
                )
            )
            if old_row is None:
                raise NotFoundError(f"ADR '{old_key}' not found")
            if old_row.status != AdrStatus.ACCEPTED:
                raise ValidationFailure(
                    f"cannot supersede ADR '{old_key}': status is {old_row.status.value}, expected ACCEPTED"
                )

            new_row = s.scalar(
                select(models_ext.Adr).where(
                    models_ext.Adr.project_id == project_id,
                    models_ext.Adr.adr_key == new_key,
                )
            )
            if new_row is None:
                raise NotFoundError(f"ADR '{new_key}' not found")
            if new_row.status not in (AdrStatus.PROPOSED, AdrStatus.ACCEPTED):
                raise ValidationFailure(
                    f"cannot supersede with ADR '{new_key}': status is {new_row.status.value}"
                )

            old_row.status = AdrStatus.SUPERSEDED
            new_row.supersedes_key = old_key

        brain = self._brain_for(project_id)
        old_doc = self.get(project_id, old_key)
        new_doc = self.get(project_id, new_key)
        brain.write_text(f"knowledge/adr/{adr_filename(old_doc)}", render_adr(old_doc))
        brain.write_text(f"knowledge/adr/{adr_filename(new_doc)}", render_adr(new_doc))
        return new_doc

    def import_from_markdown(self, project_id: str, markdown: str) -> AdrDoc:
        """Parse ADR markdown and register into database and brain mirror."""
        doc = parse_adr(markdown)
        return self.create(project_id, doc)

    def repo_files(self, project_id: str, key: str) -> dict[str, str]:
        """Render target repository path and markdown content for git layer commit."""
        doc = self.get(project_id, key)
        filename = adr_filename(doc)
        return {f"docs/adr/{filename}": render_adr(doc)}

    def enforce_rules_for(self, project_id: str, module_id: str | None = None) -> EnforceRules:
        """Combine enforce rules across all ACCEPTED ADRs of the project."""
        _ = module_id
        with session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is None:
                raise NotFoundError(f"project '{project_id}' not found")
            rows = s.scalars(
                select(models_ext.Adr)
                .where(
                    models_ext.Adr.project_id == project_id,
                    models_ext.Adr.status == AdrStatus.ACCEPTED,
                )
                .order_by(models_ext.Adr.adr_key.asc())
            ).all()
            rules_list = [EnforceRules.model_validate(r.enforce_json) for r in rows]
        return merge_enforce(rules_list)
