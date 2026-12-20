"""Brain V3.28 MCP tools: portable recall, lesson learning, checkpointing & health (V8.1)."""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Final

from mcp.types import ToolAnnotations

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer as FastMCP
else:
    try:
        from mcp.server.mcpserver import MCPServer as FastMCP
    except (ImportError, ModuleNotFoundError):
        from mcp.server.fastmcp import FastMCP

from app.memory.brain_store import BrainStore
from app.memory.checkpoint import run_session_checkpoint
from app.memory.lesson_store import LessonStore, SecretInLessonError
from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever

_BRAIN_RO_ANNOT = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
_BRAIN_WRITE_ANNOT = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

__all__ = [
    "register_brain_tools",
]

_ABS_USER_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:[a-z]:[/\\]users[/\\][^/\\\s]+|/users/[^/\s]+|/home/[^/\s]+)"
)
_COMPACT_SEPARATORS: Final[tuple[str, str]] = (",", ":")


def _compact_json(payload: object) -> str:
    """Emit compact UTF-8 JSON to minimize MCP tool token overhead (AvenoxBeyin v3.21.1)."""
    return json.dumps(payload, ensure_ascii=False, separators=_COMPACT_SEPARATORS)


def _contains_local_user_path(text: str) -> bool:
    return bool(_ABS_USER_PATH_RE.search(text))


def _tail_section(path: Path, max_chars: int) -> str:
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return ""
    if len(raw) <= max_chars:
        return raw
    return raw[-max_chars:]


def register_brain_tools(
    server: FastMCP,
    *,
    repo_root: Path,
    brain_root: Path,
    runtime_root: Path | None = None,
) -> None:
    """Register portable Brain recall, learn, checkpoint & status MCP tools."""
    resolved_repo = repo_root.resolve()
    resolved_brain = brain_root.resolve()
    resolved_runtime = runtime_root.resolve() if runtime_root is not None else resolved_brain
    resolved_brain.mkdir(parents=True, exist_ok=True)
    resolved_runtime.mkdir(parents=True, exist_ok=True)

    def _stores() -> tuple[BrainStore, LessonStore, PassageRetriever]:
        brain = BrainStore(resolved_brain)
        lessons = LessonStore(resolved_brain, resolved_repo, db_dir=resolved_runtime)
        retriever = PassageRetriever(resolved_runtime / PASSAGE_INDEX_DB, [resolved_brain])
        return brain, lessons, retriever

    @server.tool(annotations=_BRAIN_RO_ANNOT)
    def gladron_brain_recall(
        query: str,
        files: list[str] | None = None,
        top_k: int = 6,
    ) -> str:
        """Recall relevant confirmed lessons, passages (with Glossary synonyms), and recent session state."""
        _brain, lessons, retriever = _stores()
        retriever.ensure_fresh_index()
        k = max(1, min(top_k, 12))
        res = retriever.retrieve(
            query,
            max_passages=k,
            token_budget=1_400,
            auto_reindex_stale=True,
            share="balanced",
        )
        scope_files = list(files) if files else []
        injected = lessons.get_injectable_lessons(target_files=scope_files or None)[:8]
        candidates = lessons.list_lessons(status="candidate")
        query_low = query.lower()
        matching_candidates = [
            rec
            for rec in candidates
            if not scope_files
            or any(g.lower() in query_low for g in rec.scope_globs)
            or any(
                tok in rec.text.lower() or tok in rec.slug.lower()
                for tok in query_low.split()
                if len(tok) >= 3
            )
        ][:4]

        payload: dict[str, object] = {
            "skipped_reason": res.skipped_reason,
            "coverage": res.coverage_ratio,
            "last_session": _tail_section(resolved_brain / "Last-Session.md", 900),
            "active_threads": _tail_section(resolved_brain / "Threads.md", 800),
            "confirmed_lessons": [
                {"slug": rec.slug, "text": rec.text, "scope": rec.scope_globs}
                for rec in injected
            ],
            "candidate_lessons": [
                {
                    "slug": rec.slug,
                    "text": rec.text,
                    "seen": len(rec.distinct_sessions_seen),
                    "scope": rec.scope_globs,
                }
                for rec in matching_candidates
            ],
            "passages": [
                {
                    "source": hit.source_path,
                    "heading": hit.heading,
                    "lines": f"{hit.start_line}-{hit.end_line}",
                    "score": hit.score,
                    "text": hit.text,
                }
                for hit in res.passages
            ],
        }
        return _compact_json(payload)

    @server.tool(annotations=_BRAIN_WRITE_ANNOT)
    def gladron_brain_learn(
        slug: str,
        text: str,
        scope_globs: list[str] | None = None,
        session_id: str = "default",
        promote: bool = False,
    ) -> str:
        """Record a verified technical lesson into LessonStore and mirror it to knowledge/Lessons.md."""
        if _contains_local_user_path(text) or _contains_local_user_path(slug):
            return _compact_json(
                {
                    "ok": False,
                    "error": (
                        "Rejected: absolute local user paths or usernames "
                        "are forbidden in portable lessons."
                    ),
                }
            )
        _brain, lessons, retriever = _stores()
        try:
            rec = lessons.stage_candidate(
                slug=slug,
                text=text,
                session_id=session_id or "default",
                scope_globs=scope_globs or [],
            )
        except SecretInLessonError as exc:
            return _compact_json({"ok": False, "error": f"secret_blocked: {exc}"})
        except Exception as exc:
            return _compact_json({"ok": False, "error": str(exc)})

        if promote and rec.status != "confirmed":
            approved = lessons.approve_lesson(rec.slug)
            if approved is not None:
                rec = approved

        mirror_path = lessons.sync_lessons_markdown()
        with contextlib.suppress(Exception):
            retriever.ensure_fresh_index()

        return _compact_json(
            {
                "ok": True,
                "slug": rec.slug,
                "status": rec.status,
                "sessions_seen": len(rec.distinct_sessions_seen),
                "mirror": mirror_path.relative_to(resolved_brain).as_posix(),
            }
        )

    @server.tool(annotations=_BRAIN_WRITE_ANNOT)
    def gladron_brain_checkpoint(
        milestone: str,
        summary: str,
        next_step: str = "",
        open_threads: list[str] | None = None,
        owner: str = "agent",
        session_id: str = "default",
    ) -> str:
        """Atomically record a milestone/session checkpoint to Last-Session.md, Threads.md, and Journal.md."""
        for field_val in (milestone, summary, next_step, *(open_threads or [])):
            if _contains_local_user_path(field_val):
                return _compact_json(
                    {
                        "ok": False,
                        "error": "Rejected: absolute local user paths are forbidden in portable checkpoints.",
                    }
                )
        brain, lessons, retriever = _stores()
        try:
            cp = run_session_checkpoint(
                brain=brain,
                session_id=session_id or "default",
                summary=summary,
                open_threads=open_threads or [],
                lesson_store=lessons,
                owner=owner or "agent",
                runtime_dir=resolved_runtime,
                milestone=milestone,
                next_step=next_step,
            )
        except Exception as exc:
            return _compact_json({"ok": False, "error": str(exc)})

        with contextlib.suppress(Exception):
            retriever.ensure_fresh_index()

        return _compact_json(
            {
                "ok": True,
                "digest": cp.digest,
                "revision": cp.revision,
                "idempotent_noop": cp.idempotent_noop,
                "hygiene_notice": cp.hygiene_notice,
            }
        )

    @server.tool(annotations=_BRAIN_RO_ANNOT)
    def gladron_brain_status() -> str:
        """Return portable Dev Brain health: indexed passages, lesson counts, dead-weight & freshness."""
        _brain, lessons, retriever = _stores()
        reindexed, removed = retriever.ensure_fresh_index()
        confirmed = lessons.list_lessons(status="confirmed")
        candidates = lessons.list_lessons(status="candidate")
        dead = lessons.find_dead_weight()
        return _compact_json(
            {
                "ok": True,
                "indexed_passages": retriever.passage_count(),
                "reindexed": reindexed,
                "removed": removed,
                "confirmed_lessons": len(confirmed),
                "candidate_lessons": len(candidates),
                "dead_weight_items": len(dead),
                "usage": lessons.usage_summary().model_dump(mode="json"),
            }
        )
