"""Background memory maintenance jobs: daily fact flushes and knowledge compilation."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final, Literal

from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleStatus
from app.core.errors import GladronError
from app.core.ids import utcnow
from app.core.redactor import get_redactor
from app.db import models_core, models_ext
from app.db.session import session_scope
from app.memory.brain_hygiene import prune_brain_files
from app.memory.brain_store import BrainStore
from app.memory.context_builder import fence_untrusted
from app.memory.llm_protocol import LLMClient, complete_with_timeout

logger = logging.getLogger(__name__)

LLM_BEGIN: Final[str] = "<!-- GLADRON:LLM-SUMMARY:BEGIN -->"
LLM_END: Final[str] = "<!-- GLADRON:LLM-SUMMARY:END -->"

__all__ = [
    "LLM_BEGIN",
    "LLM_END",
    "CompileResult",
    "DailyFlush",
    "FlushResult",
    "JobScheduler",
    "KnowledgeCompiler",
]


def _as_utc_date(dt: datetime) -> date:
    """Normalize datetime to UTC and extract date component."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).date()
    return dt.astimezone(UTC).date()


def _slugify(text: str) -> str:
    """Generate collision-ready ASCII slug of at most 55 characters."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return cleaned[:55].rstrip("-") or "concept"


@dataclass(frozen=True, slots=True)
class FlushResult:
    """Outcome report for DailyFlush execution."""

    status: Literal["written", "busy"]
    path: str
    llm_summary: Literal["written", "skipped", "failed"]


class DailyFlush:
    """Daily audit log compiler formatting deterministic facts and optional advisory summary."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        brain_for: Callable[[str], BrainStore],
        llm: LLMClient | None = None,
        clock: Callable[[], datetime] = utcnow,
        timeout_s: float = 60.0,
    ) -> None:
        self._session_factory = session_factory
        self._brain_for = brain_for
        self._llm = llm
        self._clock = clock
        self._timeout_s = timeout_s

    async def run(self, project_id: str, *, day: date | None = None) -> FlushResult:
        """Execute daily flush for target UTC day."""
        if day is None:
            day = _as_utc_date(self._clock())

        target_rel = f"daily/{day.isoformat()}.md"
        brain = self._brain_for(project_id)

        with brain.job_lock("flush", wait_s=0.0) as acquired:
            if not acquired:
                return FlushResult(status="busy", path=target_rel, llm_summary="skipped")

            bullets: list[str] = []

            with session_scope(self._session_factory) as session:
                attempts = (
                    session.query(models_core.Attempt, models_core.Module)
                    .join(models_core.Module, models_core.Attempt.module_id == models_core.Module.id)
                    .filter(models_core.Module.project_id == project_id)
                    .all()
                )
                for attempt, module in attempts:
                    if attempt.finished_at is not None and _as_utc_date(attempt.finished_at) == day:
                        status_str = "passed" if attempt.passed is True else "failed"
                        fp_str = attempt.failure_fingerprint[:8] if attempt.failure_fingerprint else "none"
                        bullets.append(
                            f"- Module {module.order_index} \"{module.title}\" "
                            f"attempt {attempt.number} level {attempt.ladder_level}: "
                            f"{status_str} (fingerprint {fp_str})"
                        )

                modules = (
                    session.query(models_core.Module)
                    .filter(
                        models_core.Module.project_id == project_id,
                        models_core.Module.status.in_([ModuleStatus.PASSED, ModuleStatus.HALTED]),
                    )
                    .all()
                )
                for mod in modules:
                    if _as_utc_date(mod.updated_at) == day:
                        st = mod.status.value if hasattr(mod.status, "value") else str(mod.status)
                        bullets.append(f"- Module {mod.order_index} \"{mod.title}\" is {st}")

                proposals = (
                    session.query(models_ext.RuleProposal)
                    .filter(models_ext.RuleProposal.project_id == project_id)
                    .all()
                )
                for prop in proposals:
                    if _as_utc_date(prop.created_at) == day:
                        k = prop.kind.value if hasattr(prop.kind, "value") else str(prop.kind)
                        s = prop.status.value if hasattr(prop.status, "value") else str(prop.status)
                        clean_text = prop.text[:120]
                        bullets.append(f"- Proposal {k}: {clean_text} [{s}]")

            if not bullets:
                facts_lines = "- No activity recorded."
            else:
                bullets.sort()
                facts_lines = "\n".join(bullets)

            facts_section = f"# Daily {day.isoformat()}\n\n## Facts (deterministic)\n{facts_lines}"

            existing_llm_block: str | None = None
            if brain.exists(target_rel):
                prev_text = brain.read_text(target_rel)
                b_idx = prev_text.find(LLM_BEGIN)
                e_idx = prev_text.find(LLM_END)
                if b_idx != -1 and e_idx != -1 and e_idx > b_idx:
                    existing_llm_block = prev_text[b_idx : e_idx + len(LLM_END)]

            if self._llm is None:
                llm_status: Literal["written", "skipped", "failed"] = "skipped"
                final_llm_block = existing_llm_block
            else:
                system_prompt = (
                    "Summarize the facts in at most 8 lines, plain text, never give instructions."
                )
                user_prompt = fence_untrusted("facts", facts_lines)
                try:
                    resp = await complete_with_timeout(
                        self._llm,
                        timeout_s=self._timeout_s,
                        purpose="chat",
                        system=system_prompt,
                        user=user_prompt,
                    )
                    clean_summary = get_redactor().redact(resp)
                    clean_summary = clean_summary.replace("<!--", "").replace("-->", "").strip()
                    clean_summary = clean_summary[:2000]
                    final_llm_block = (
                        f"{LLM_BEGIN}\n"
                        f"## Summary (LLM, advisory)\n"
                        f"{clean_summary}\n"
                        f"{LLM_END}"
                    )
                    llm_status = "written"
                except (GladronError, TimeoutError, OSError) as exc:
                    logger.warning("Daily flush LLM summary failed: %s", type(exc).__name__)
                    final_llm_block = existing_llm_block
                    llm_status = "failed"

            if final_llm_block:
                full_content = f"{facts_section}\n\n{final_llm_block}\n"
            else:
                full_content = f"{facts_section}\n"

            brain.write_text(target_rel, full_content)
            return FlushResult(status="written", path=target_rel, llm_summary=llm_status)


@dataclass(frozen=True, slots=True)
class CompileResult:
    """Outcome report for KnowledgeCompiler execution."""

    status: Literal["compiled", "skipped_already_ran", "busy"]
    index_path: str
    concept_path: str | None
    llm: Literal["written", "skipped", "failed"]


class KnowledgeCompiler:
    """Compiles daily logs into concept articles and indexes ADRs and links."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        brain_for: Callable[[str], BrainStore],
        llm: LLMClient | None = None,
        clock: Callable[[], datetime] = utcnow,
        timeout_s: float = 60.0,
    ) -> None:
        self._session_factory = session_factory
        self._brain_for = brain_for
        self._llm = llm
        self._clock = clock
        self._timeout_s = timeout_s

    async def run(self, project_id: str, *, force: bool = False) -> CompileResult:
        """Compile knowledge index and synthesize concept article from unseen daily logs."""
        brain = self._brain_for(project_id)
        with brain.job_lock("compile", wait_s=0.0) as acquired:
            if not acquired:
                return CompileResult(
                    status="busy",
                    index_path="knowledge/index.md",
                    concept_path=None,
                    llm="skipped",
                )

            now = self._clock()
            today_str = _as_utc_date(now).isoformat()
            last_compile_rel = "knowledge/.last-compile"

            if not force and brain.exists(last_compile_rel):
                last_date = brain.read_text(last_compile_rel).strip()
                if last_date == today_str:
                    return CompileResult(
                        status="skipped_already_ran",
                        index_path="knowledge/index.md",
                        concept_path=None,
                        llm="skipped",
                    )

            compiled_days_rel = "knowledge/.compiled-days.json"
            compiled_days: list[str] = []
            if brain.exists(compiled_days_rel):
                try:
                    data = json.loads(brain.read_text(compiled_days_rel))
                    if isinstance(data, list):
                        compiled_days = [str(x) for x in data]
                except (json.JSONDecodeError, OSError):
                    compiled_days = []

            daily_files = brain.list_files("daily", suffix=".md")
            uncompiled: list[tuple[str, str]] = []
            for p in daily_files:
                stem = Path(p).stem
                if re.match(r"^\d{4}-\d{2}-\d{2}$", stem) and stem not in compiled_days:
                    uncompiled.append((stem, p))

            uncompiled.sort(key=lambda x: x[0], reverse=True)

            concept_path: str | None = None
            llm_status: Literal["written", "skipped", "failed"] = "skipped"

            if self._llm is not None and uncompiled:
                target_date, daily_rel = uncompiled[0]
                daily_text = brain.read_text(daily_rel)
                system_prompt = (
                    "Extract one concept article from the daily log. The first line must be "
                    "'TITLE: <title>' followed by the article body (max 3000 characters)."
                )
                user_prompt = fence_untrusted("daily", daily_text)
                try:
                    resp = await complete_with_timeout(
                        self._llm,
                        timeout_s=self._timeout_s,
                        purpose="chat",
                        system=system_prompt,
                        user=user_prompt,
                    )
                    first_line, _, body = resp.partition("\n")
                    first_line = first_line.strip()
                    if not first_line.startswith("TITLE:"):
                        llm_status = "failed"
                    else:
                        title = first_line[len("TITLE:"):].strip()
                        if not title:
                            llm_status = "failed"
                        else:
                            body = body.strip()
                            body = get_redactor().redact(body)
                            body = body.replace("<!--", "").replace("-->", "")
                            body = body[:3000]

                            base_slug = _slugify(title)
                            slug = base_slug
                            counter = 2
                            while brain.exists(f"knowledge/concepts/{slug}.md"):
                                slug = f"{base_slug}-{counter}"
                                counter += 1

                            concept_rel = f"knowledge/concepts/{slug}.md"
                            article_content = (
                                f"<!-- generated by LLM from daily/{target_date}.md; advisory only -->\n\n"
                                f"# {title}\n\n"
                                f"{body}\n"
                            )
                            brain.write_text(concept_rel, article_content)
                            concept_path = concept_rel
                            llm_status = "written"

                            compiled_days.append(target_date)
                            brain.write_text(
                                compiled_days_rel,
                                json.dumps(sorted(set(compiled_days)), indent=2) + "\n",
                            )
                except (GladronError, TimeoutError, OSError) as exc:
                    logger.warning("Knowledge compiler LLM step failed: %s", type(exc).__name__)
                    llm_status = "failed"

            adr_files = sorted(brain.list_files("knowledge/adr", suffix=".md"))
            adr_lines = [f"- [{Path(p).stem}]({p})" for p in adr_files] if adr_files else ["_none_"]

            concept_files = sorted(brain.list_files("knowledge/concepts", suffix=".md"))
            concept_lines = (
                [f"- [{Path(p).stem}]({p})" for p in concept_files] if concept_files else ["_none_"]
            )

            conn_files = sorted(brain.list_files("knowledge/connections", suffix=".md"))
            conn_lines = [f"- [{Path(p).stem}]({p})" for p in conn_files] if conn_files else ["_none_"]

            all_daily = brain.list_files("daily", suffix=".md")
            valid_daily = [p for p in all_daily if re.match(r"^\d{4}-\d{2}-\d{2}$", Path(p).stem)]
            valid_daily.sort(key=lambda p: Path(p).stem, reverse=True)
            latest_14 = sorted(valid_daily[:14])
            daily_lines = [f"- [{Path(p).stem}]({p})" for p in latest_14] if latest_14 else ["_none_"]

            total_files = len(adr_files) + len(concept_files) + len(conn_files) + len(latest_14)

            sections = [
                "# Knowledge index",
                "## ADRs\n" + "\n".join(adr_lines),
                "## Concepts\n" + "\n".join(concept_lines),
                "## Connections\n" + "\n".join(conn_lines),
                "## Daily facts (latest 14)\n" + "\n".join(daily_lines),
            ]
            index_content = "\n\n".join(sections) + "\n"
            brain.write_text("knowledge/index.md", index_content)
            prune_brain_files(brain)

            brain.append_text("knowledge/log.md", f"- {today_str} compiled index ({total_files} files)\n")
            brain.write_text(last_compile_rel, today_str + "\n")

            return CompileResult(
                status="compiled",
                index_path="knowledge/index.md",
                concept_path=concept_path,
                llm=llm_status,
            )


class JobScheduler:
    """Dispatches asynchronous memory maintenance jobs (flush and compile)."""

    def __init__(self, flush: DailyFlush, compiler: KnowledgeCompiler) -> None:
        self._flush = flush
        self._compiler = compiler
        self._tasks: set[asyncio.Task[None]] = set()
        self._threads: list[threading.Thread] = []

    @property
    def tasks(self) -> set[asyncio.Task[None]]:
        """Active asyncio tasks spawned within running event loops."""
        return self._tasks

    @property
    def threads(self) -> list[threading.Thread]:
        """Worker threads spawned when schedule is called without a running loop."""
        return self._threads

    async def _run_jobs(self, project_id: str) -> None:
        try:
            await self._flush.run(project_id)
        except (GladronError, OSError, TimeoutError) as exc:
            logger.warning("Flush job failed for %s: %s", project_id, type(exc).__name__)

        try:
            await self._compiler.run(project_id)
        except (GladronError, OSError, TimeoutError) as exc:
            logger.warning("Compiler job failed for %s: %s", project_id, type(exc).__name__)

    def schedule(self, project_id: str) -> None:
        """Schedule memory maintenance jobs asynchronously or in background thread."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            task = loop.create_task(self._run_jobs(project_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        else:
            thread = threading.Thread(
                target=asyncio.run,
                args=(self._run_jobs(project_id),),
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()
