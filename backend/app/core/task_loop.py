"""Unified Prompt-Centric Task Loop (V6-P3): Compile -> Dispatch -> Verify -> Auto-Retry -> Brain."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, Protocol

from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.context_packer import pack_task_context
from app.codemap.freshness import MapManager, publish_worker_map
from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB, HybridRetriever
from app.codemap.provider import CodeGraph
from app.codemap.repomap import DEFAULT_GLOBAL_MAP_BUDGET, build_focus_repo_map, build_repo_map
from app.codemap.symbol_tools import search_text
from app.core.deep_analyzer import (
    REPO_MAP_FILE,
    VERIFY_SUITES_FILE,
    DiscoveredVerifySuite,
    discover_project_suites,
)
from app.core.dual_gear import (
    ModelTier,
    is_architectural_revision,
    is_prompt_already_structured,
    select_cascade_plan,
    select_execution_gear,
)
from app.core.errors import GladronError
from app.core.ids import sha256_hex, to_iso_z
from app.core.preflight import PreflightBlockedError, run_preflight_check
from app.core.redactor import get_redactor
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run_async
from app.core.task_economics import (
    GearKind,
    TaskEconomicsRecord,
    ZoneAVariant,
    record_task_economics,
)
from app.core.tier0_autofix import run_tier0_autofix
from app.core.types import FrozenModel
from app.core.verify_hardening import (
    BoundaryRule,
    StagnationTracker,
    check_architecture_boundaries,
    check_diff_line_coverage,
    detect_reward_hacking,
    scan_diff_secrets,
    scrub_test_env,
)
from app.db import models_core
from app.harness.diff_reviewer import CrossModelDiffReviewer
from app.harness.engine import ChangeRequest, HarnessEngine
from app.harness.verify_loop import StageCommand, run_builtin_stage0
from app.llm.model_sync import (
    ModelTiersProfile,
    TierKey,
    global_model_tiers_path,
    load_global_model_tiers,
    resolve_project_model_tiers,
)
from app.llm.providers.antigravity_cli import DEFAULT_AGY_AGENT_TIMEOUT_S
from app.llm.types import CompletionResponse, LLMBadRequest, LLMMessage, Purpose
from app.memory.brain_hygiene import (
    LESSONS_FILE,
    decay_stale_rules,
    evaluate_graduated_rules,
    prune_brain_files,
    record_verified_lesson,
)
from app.memory.brain_store import BrainStore
from app.memory.checkpoint import run_session_checkpoint
from app.memory.context_builder import (
    BatchCompactionPolicy,
    CompactionState,
    HistoryTurn,
    assert_no_volatile_tokens,
    compile_cache_stable_prompt,
    compile_zone_a,
    estimate_tokens,
    load_glob_scoped_rules,
)
from app.memory.global_rules import merge_global_and_project_rules, read_rules_file
from app.memory.lesson_store import (
    AstAnchor,
    LessonStore,
    SecretInLessonError,
    compute_symbol_sha256,
    load_brain_profile,
)
from app.memory.native_memory_sync import sync_native_cli_memory
from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever
from app.pipeline.log_slicer import slice_verification_log
from app.workers.base import TaskPackage, WorkerState, extract_cli_worker_from_settings
from app.workers.output_proxy import compress_command_output
from app.workers.registry import AdapterRegistry

logger = logging.getLogger(__name__)

__all__ = [
    "RETRY_TICKETS_DIR",
    "AutonomousTaskLoop",
    "GateCheckSummary",
    "PendingRetryTicket",
    "StageTelemetry",
    "TaskLoopResult",
    "TaskStageEvent",
    "compile_surgical_task_prompt",
    "enforce_diff_scope_allowlist",
    "format_stacked_stage_summary",
    "format_tier_calibrated_brief",
    "load_retry_ticket",
    "parse_need_context_request",
    "parse_scope_requests",
    "parse_t1_output",
    "parse_t3_verdict",
    "save_retry_ticket",
    "verify_workspace_changes",
]

RETRY_TICKETS_DIR: Final[str] = ".retry_tickets"
_SAFE_TICKET_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DIRECT_API_PRICING_PER_1M: Final[tuple[tuple[str, float, float], ...]] = (
    ("opus", 15.0, 75.0),
    ("sonnet", 3.0, 15.0),
    ("haiku", 0.8, 4.0),
    ("gpt-5", 2.5, 10.0),
    ("gpt-4o-mini", 0.15, 0.6),
    ("gpt-4o", 2.5, 10.0),
    ("o3", 2.0, 8.0),
    ("gemini-4", 1.25, 5.0),
    ("gemini-3", 0.5, 2.0),
    ("gemini-2", 0.3, 1.2),
)


def _estimate_cost_usd(
    provider: str,
    model: str,
    tokens_in: int,
    tokens_out: int,
    tokens_cache_read: int,
) -> tuple[float, str]:
    """Return `(estimated_cost_usd, billing_mode)` for CLI subscription vs direct API."""
    prov = (provider or "").strip().lower()
    if (
        not prov
        or prov in ("antigravity_cli", "antigravity", "ollama", "lmstudio", "local")
        or prov.endswith("_cli")
    ):
        return 0.0, "subscription_quota"

    low_model = (model or "").strip().lower()
    in_rate = 2.0
    out_rate = 8.0
    for key, r_in, r_out in _DIRECT_API_PRICING_PER_1M:
        if key in low_model:
            in_rate, out_rate = r_in, r_out
            break
    cache_rate = in_rate * 0.1
    cost = (
        (max(0, tokens_in) * in_rate)
        + (max(0, tokens_out) * out_rate)
        + (max(0, tokens_cache_read) * cache_rate)
    ) / 1_000_000.0
    return round(cost, 6), "direct_api"

_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b")
_FILE_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}\b"
)
_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "this",
        "that",
        "with",
        "from",
        "into",
        "have",
        "when",
        "then",
        "should",
        "must",
        "please",
        "update",
        "change",
        "file",
        "files",
        "code",
        "function",
        "class",
        "method",
        "module",
        "return",
        "make",
        "ensure",
        "only",
    }
)
_BARE_TYPE_IGNORE_RE: Final[re.Pattern[str]] = re.compile(r"^\+.*#\s*type:\s*ignore\s*$", re.MULTILINE)
_SKIP_TEST_RE: Final[re.Pattern[str]] = re.compile(
    r"^\+.*(?:@pytest\.mark\.skip|@pytest\.mark\.xfail|\b(?:it|test|describe)\.skip\()",
    re.MULTILINE,
)
_SECRET_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\+.*(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|BEGIN PRIVATE KEY)",
    re.MULTILINE,
)
_GIT_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    *DEFAULT_ENV_ALLOWLIST,
    "HOME",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)
_ANTI_EXPLORATION_DIRECTIVE: Final[str] = (
    "TARGETED EXECUTION DIRECTIVE: Exact target files, symbol signatures, architecture invariants, "
    "and rules are provided above. Do NOT scan unrelated folders or read the entire repository. "
    "Inspect only the listed files (plus direct imports if strictly needed), apply complete "
    "production-ready changes with zero stubs/TODOs, run ONLY fast targeted tests for edited files "
    "(do NOT run the full repository test suite inside the worker — external 0-token verification "
    "gates handle broader checks), never weaken or skip tests, never run `git push`, and strictly "
    "obey EVERY rule in ACTIVE_RULES without skipping any (including output language, format, and "
    "character limits)."
)
MAX_FINAL_REPLY_CHARS: Final[int] = 200
_GLOBAL_ENGLISH_200_CHAR_RULE: Final[str] = (
    "MANDATORY FINAL RESPONSE RULE (ALL PROJECTS): Your final chat reply MUST be strictly in "
    "English and at most 200 characters total. State only changed files and outcome in 1-2 short "
    "sentences. No markdown headings, no bullet lists, no code blocks, no Turkish."
)
_STREAMLINED_EXECUTION_DIRECTIVE: Final[str] = (
    "TARGETED EXECUTION DIRECTIVE: Exact target files, symbol signatures, architecture invariants, "
    "and rules are provided above. Do NOT scan unrelated folders, do NOT run test suites or "
    "linters, batch file edits in the fewest possible turns, write complete production-ready code "
    "with zero incomplete bodies, and never run `git push`. "
    f"{_GLOBAL_ENGLISH_200_CHAR_RULE}"
)


def _enforce_max_reply_chars(text: str, max_chars: int = MAX_FINAL_REPLY_CHARS) -> str:
    """Collapse whitespace and enforce a hard max character ceiling on final chat summaries."""
    collapsed = " ".join(text.split())
    if not collapsed or len(collapsed) <= max_chars:
        return collapsed
    cutoff = max(1, max_chars - 3)
    trimmed = collapsed[:cutoff].rstrip()
    if " " in trimmed and len(trimmed) > 20:
        trimmed = trimmed.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{trimmed}..."


def _replace_task_block_in_tail(tail_text: str, new_task_text: str) -> str:
    """Replace the `### Task` section with the Stage-1 English prompt (no raw Turkish leak)."""
    clean_new = new_task_text.strip()
    if not clean_new:
        return tail_text
    marker = "### Task\n"
    start = tail_text.find(marker)
    if start < 0:
        return f"### Task\n{clean_new}\n\n{tail_text}"
    next_heading = tail_text.find("\n### ", start + len(marker))
    if next_heading < 0:
        return f"{tail_text[:start]}### Task\n{clean_new}"
    return f"{tail_text[:start]}### Task\n{clean_new}{tail_text[next_heading:]}"
_STAGE3_REVIEW_MAX_DIFF_TOKENS: Final[int] = 3_000
_STAGE3_SENSITIVE_PATH_TOKENS: Final[tuple[str, ...]] = (
    "auth",
    "security",
    "vault",
    "middleware",
    "router",
    "winapi",
    "safe_exec",
    "preflight",
    "policy",
    "migrations",
    "core/config",
    "db/session",
)


def _should_run_stage3_diff_review(changed_files: Sequence[str], unified_diff: str) -> bool:
    """Gate Stage-3 LLM diff review to security-sensitive/core paths within a strict token ceiling."""
    if not unified_diff.strip() or not changed_files:
        return False
    if estimate_tokens(unified_diff) > _STAGE3_REVIEW_MAX_DIFF_TOKENS:
        return False
    non_trivial_paths: list[str] = []
    for raw in changed_files:
        norm = raw.replace("\\", "/").lower()
        if (
            norm.startswith("docs/")
            or norm.endswith((".md", ".txt", ".json", ".css", ".svg"))
            or "/tests/" in f"/{norm}"
            or Path(norm).name.startswith("test_")
            or ".test." in Path(norm).name
        ):
            continue
        non_trivial_paths.append(norm)
    if not non_trivial_paths:
        return False
    return any(
        any(tok in path for tok in _STAGE3_SENSITIVE_PATH_TOKENS)
        for path in non_trivial_paths
    )


def _is_expired_conversation_error(exc: Exception) -> bool:
    """Return True when CLI rejected an expired or unknown --conversation session ID."""
    if not isinstance(exc, LLMBadRequest):
        return False
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in (
            "conversation",
            "session not found",
            "unknown session",
            "expired",
            "invalid session",
        )
    )


class TaskLoopRouter(Protocol):
    """Subset of LLMRouter consumed by AutonomousTaskLoop."""

    async def complete(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int = 1000,
        timeout_s: float = 60.0,
        cwd: Path | None = None,
        execution_mode: Literal["plan", "accept-edits"] = "plan",
        conversation_id: str | None = None,
        mode: str = "update",
        task_id: str | None = None,
    ) -> CompletionResponse: ...


StageEventCallback = Callable[["TaskStageEvent"], Awaitable[None] | None]


class TaskStageEvent(FrozenModel):
    """Live stage progress update emitted during AutonomousTaskLoop execution."""

    stage: Literal[
        "discovering",
        "compiling_prompt",
        "dispatching_worker",
        "verifying",
        "retrying_fix",
        "updating_brain",
        "completed",
        "halted",
    ]
    attempt: int = Field(ge=1)
    max_attempts: int = Field(ge=1)
    message: str
    detail: dict[str, object] = Field(default_factory=dict)


_NEED_CONTEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*NEED_CONTEXT:\s*([^\s\r\n]+)",
    re.MULTILINE,
)
_REQUEST_SCOPE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*REQUEST_SCOPE:\s*([^\s\r\n]+)",
    re.MULTILINE,
)


def parse_need_context_request(reply_text: str) -> str | None:
    """Extract a `NEED_CONTEXT: <symbol_or_path>` escape request from worker output."""
    m = _NEED_CONTEXT_RE.search(reply_text)
    return m.group(1).strip().strip("`\"'") if m else None


def parse_scope_requests(reply_text: str) -> list[str]:
    """Extract `REQUEST_SCOPE: <rel_path>` expansion requests from worker output."""
    return [
        m.group(1).strip().strip("`\"'").replace("\\", "/")
        for m in _REQUEST_SCOPE_RE.finditer(reply_text)
    ][:4]


async def enforce_diff_scope_allowlist(
    repo_root: Path,
    changed_files: Sequence[str],
    allowed_scope: set[str],
) -> tuple[list[str], list[str]]:
    """Revert tracked files edited outside allowed_scope; returns (kept, reverted)."""
    if not allowed_scope:
        return list(changed_files), []
    kept: list[str] = []
    reverted: list[str] = []
    for rel in changed_files:
        norm = rel.replace("\\", "/")
        if norm in allowed_scope:
            kept.append(norm)
        else:
            res = await safe_run_async(
                ["git", "checkout", "--", norm],
                cwd=repo_root,
                timeout_s=15.0,
            )
            if res.returncode == 0:
                reverted.append(norm)
            else:
                kept.append(norm)
    return kept, reverted


class GateCheckSummary(FrozenModel):
    """Single verification stage verdict returned to the UI and persisted in Brain."""

    stage: str
    tool: str
    passed: bool
    duration_ms: int = Field(default=0, ge=0)
    error_excerpt: str | None = None


class PendingRetryTicket(FrozenModel):
    """Persisted human-in-the-loop retry approval ticket (zero silent LLM auto-retries)."""

    ticket_id: str
    project_id: str
    chat_id: str = ""
    user_prompt: str
    failed_stage: str
    error_code: str
    error_output: str = ""
    files_changed: list[str] = Field(default_factory=list)
    attempt_number: int = Field(default=1, ge=1)
    tokens_in_so_far: int = Field(default=0, ge=0)
    tokens_out_so_far: int = Field(default=0, ge=0)
    suggested_action: str = ""
    created_at: str = Field(default_factory=lambda: to_iso_z(datetime.now(UTC)))
    status: Literal["pending", "approved_retried", "aborted"] = "pending"


def _retry_ticket_path(brain: BrainStore, ticket_id: str) -> Path:
    if not _SAFE_TICKET_ID_RE.fullmatch(ticket_id):
        raise GladronError(f"Invalid retry ticket ID: {ticket_id!r}")
    return brain.root / RETRY_TICKETS_DIR / f"{ticket_id}.json"


def save_retry_ticket(brain: BrainStore, ticket: PendingRetryTicket) -> Path:
    """Atomically persist a PendingRetryTicket under `<brain.root>/.retry_tickets/`."""
    path = _retry_ticket_path(brain, ticket.ticket_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    redacted_ticket = ticket.model_copy(
        update={"error_output": get_redactor().redact(ticket.error_output)[:4_000]}
    )
    tmp = path.parent / f"{path.name}.tmp.{uuid.uuid4().hex}"
    tmp.write_text(
        json.dumps(redacted_ticket.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    tmp.replace(path)
    return path


def load_retry_ticket(brain: BrainStore, ticket_id: str) -> PendingRetryTicket | None:
    """Load a persisted PendingRetryTicket by ID, or return None if missing/invalid."""
    if not _SAFE_TICKET_ID_RE.fullmatch(ticket_id):
        return None
    path = brain.root / RETRY_TICKETS_DIR / f"{ticket_id}.json"
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        return PendingRetryTicket.model_validate(json.loads(raw))
    except Exception:
        return None


class StageTelemetry(FrozenModel):
    """Per-stage token and action telemetry for the 4-stage cascaded tier pipeline."""

    stage: Literal["T1", "T2", "T3", "T4"]
    model: str = "skipped"
    action: str = "skipped"
    files_changed_count: int = Field(default=0, ge=0)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    tokens_cache_read: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)


_T1_MAX_TOKENS: Final[int] = 600
_T1_MAX_REPOMAP_CHARS: Final[int] = 1_000
_T3_MAX_TOKENS: Final[int] = 350
_T3_MAX_DIFF_CHARS: Final[int] = 6_000
_T3_SKIP_MAX_CHANGED_LINES: Final[int] = 80
_T4_MAX_TOKENS: Final[int] = 2_000
_BULLET_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+")
_NO_TOOLS_INSTRUCTION: Final[str] = (
    "NO TOOLS: Do NOT call any file, search, or command tools. "
    "Reply in a single turn using ONLY the provided input."
)
_COMPACT_DIFF_EXCLUDES: Final[tuple[str, ...]] = (
    ":(exclude)*.lock",
    ":(exclude)package-lock.json",
    ":(exclude)yarn.lock",
    ":(exclude)pnpm-lock.yaml",
    ":(exclude)*.min.js",
    ":(exclude)*.min.css",
    ":(exclude)*.map",
)


def parse_t1_output(reply_text: str) -> tuple[Literal["pass_through", "refined_plan"], str | None]:
    """Parse Stage-1 T1 Architect output into `pass_through` or a compact <=15-line brief."""
    lines = [ln.rstrip() for ln in reply_text.splitlines() if ln.strip()]
    if not lines:
        return "pass_through", None
    first = lines[0].strip().strip("`*_").upper()
    if first.startswith("PASS_THROUGH") or first == "PASS THROUGH":
        return "pass_through", None
    return "refined_plan", "\n".join(lines[:15])


def parse_t3_verdict(reply_text: str) -> tuple[Literal["approve", "revise"], list[str]]:
    """Parse Stage-3 T3 Reviewer output into `approve` or `revise` with up to 5 bullets."""
    lines = [ln.strip() for ln in reply_text.splitlines() if ln.strip()]
    if not lines:
        return "approve", []
    first_upper = lines[0].strip("`*_ ").upper()
    if first_upper.startswith("APPROVE") and not any("REVISE:" in ln.upper() for ln in lines):
        return "approve", []
    bullets: list[str] = []
    for ln in lines:
        upper = ln.upper()
        if upper.startswith("REVISE:"):
            rest = ln.split(":", 1)[1].strip()
            if rest:
                bullets.append(_BULLET_PREFIX_RE.sub("", rest).strip())
            continue
        if _BULLET_PREFIX_RE.match(ln):
            cleaned = _BULLET_PREFIX_RE.sub("", ln).strip()
            if cleaned:
                bullets.append(cleaned)
        elif bullets or any("REVISE" in prev.upper() for prev in lines[:2]):
            bullets.append(ln)
    if not bullets and "APPROVE" in first_upper and "REVISE" not in first_upper:
        return "approve", []
    return "revise", (bullets or [lines[0][:300]])[:5]


_TURKISH_DIACRITIC_RE: Final[re.Pattern[str]] = re.compile(
    r"[\u00e7\u011f\u0131\u00f6\u015f\u00fc\u00c7\u011e\u0130\u00d6\u015e\u00dc]"
)
_TURKISH_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:yap|ekle|duzenle|duzelt|kaldir|sil|mimari|proje|hata|coz|temizle"
    r"|lutfen|istiyorum|olmasin|olsun|guncelle|degistir|calis|sayfa|dosya"
    r"|bunun|sunu|bunu|icin|gibi|olarak|veya|ancak|fakat)\b",
    re.IGNORECASE,
)


def _should_skip_prompt_architect_english(user_prompt: str) -> bool:
    """Return True when a prompt is already detailed/structured English (0-token pass-through)."""
    text = user_prompt.strip()
    if not text:
        return False
    if _TURKISH_DIACRITIC_RE.search(text) or _TURKISH_WORD_RE.search(text):
        return False
    return bool(is_prompt_already_structured(text) or len(text) >= 400)


def _build_streamlined_prompt_architect_messages(
    user_prompt: str,
    target_files: Sequence[str],
    repomap_excerpt: str,
) -> list[LLMMessage]:
    """Build a read-only Stage-1 Prompt Model request that outputs a detailed English prompt."""
    sys_msg = LLMMessage(
        role="system",
        content=(
            "You are the Prompt & Architecture Model (READ-ONLY). NEVER edit files. "
            f"{_NO_TOOLS_INSTRUCTION} "
            "Read and deeply understand the user's request (which may be written in Turkish or "
            "English). Translate and compile it into a detailed, comprehensive, high-precision "
            "technical English implementation prompt for the Coding Model. Preserve EVERY "
            "requirement, feature, architecture detail, edge case, and constraint with zero "
            "quality loss. Write ALL instructions strictly in English (never Turkish). If the "
            "user explicitly wants Turkish UI copy or Turkish end-user content inside the product "
            "being built, specify that clearly in English (for example: 'Render user-facing UI "
            "text in Turkish'). Output ONLY the detailed English implementation prompt with zero "
            "preamble."
        ),
    )
    parts = [f"### User Request\n{user_prompt.strip()}"]
    if target_files:
        parts.append("### Target Files\n" + "\n".join(f"- `{f}`" for f in target_files[:8]))
    if repomap_excerpt.strip():
        parts.append(f"### Compact RepoMap\n{repomap_excerpt.strip()[:_T1_MAX_REPOMAP_CHARS]}")
    return [sys_msg, LLMMessage(role="user", content="\n\n".join(parts))]


def _build_t1_optimizer_messages(
    user_prompt: str,
    target_files: Sequence[str],
    repomap_excerpt: str,
) -> list[LLMMessage]:
    """Build a compact read-only Stage-1 T1 Architect prompt."""
    sys_msg = LLMMessage(
        role="system",
        content=(
            "You are Stage-1 T1 Architect (READ-ONLY). NEVER edit files. "
            f"{_NO_TOOLS_INSTRUCTION} "
            "If the user prompt is already clear, concrete, and complete, immediately output "
            "`PASS_THROUGH` on line 1 (plus at most 3 target file lines) without rewriting it. "
            "Otherwise, output a tight, surgical, step-by-step execution brief (max 15 lines) "
            "optimized for the T2 Coder."
        ),
    )
    parts = [f"### User Prompt\n{user_prompt.strip()}"]
    if target_files:
        parts.append("### Target Files\n" + "\n".join(f"- `{f}`" for f in target_files[:8]))
    if repomap_excerpt.strip():
        parts.append(f"### Compact RepoMap\n{repomap_excerpt.strip()[:_T1_MAX_REPOMAP_CHARS]}")
    return [sys_msg, LLMMessage(role="user", content="\n\n".join(parts))]


def _build_t3_review_messages(
    user_prompt: str,
    unified_diff: str,
    gate_results: Sequence[GateCheckSummary],
) -> list[LLMMessage]:
    """Build a compact read-only Stage-3 T3 Reviewer prompt with bounded diff."""
    sys_msg = LLMMessage(
        role="system",
        content=(
            "You are Stage-3 T3 Diff Auditor (READ-ONLY). Review ONLY the diff against the "
            f"requirements and gate summary. {_NO_TOOLS_INSTRUCTION} "
            "IMPORTANT: Multi-file diffs may be truncated per file for token budget. "
            "NEVER claim a requirement is 'missing' just because part of a file was truncated; "
            "only report concrete bugs, regressions, or conflicts actually visible in the diff. "
            "Output strictly:\n"
            "- `APPROVE` (1 line) if visible changes and gates are clean; OR\n"
            "- `REVISE:` followed by a bullet list of concrete visible defects (max 5 bullets)."
        ),
    )
    diff_text = unified_diff.strip()
    if len(diff_text) > _T3_MAX_DIFF_CHARS:
        diff_text = _slice_diff_balanced(diff_text, _T3_MAX_DIFF_CHARS)
    gate_lines = [
        f"- {g.stage}:{g.tool} = {'PASS' if g.passed else 'FAIL'}"
        for g in gate_results[:12]
    ]
    parts = [
        f"### Requirements\n{user_prompt.strip()[:1_500]}",
        "### Verification Gates\n" + ("\n".join(gate_lines) if gate_lines else "- none"),
        f"### Bounded Git Diff\n```diff\n{diff_text}\n```",
    ]
    return [sys_msg, LLMMessage(role="user", content="\n\n".join(parts))]


def _build_t4_localized_fix_messages(
    system_prompt: str | None,
    *,
    target_files: Sequence[str],
    failure_kind: str,
    error_or_bullets: str,
) -> list[LLMMessage]:
    """Build a minimal Stage-4 T4 Fast Fixer prompt containing ONLY sliced errors/bullets."""
    msgs: list[LLMMessage] = []
    if system_prompt and system_prompt.strip():
        msgs.append(LLMMessage(role="system", content=system_prompt))
    files_str = ", ".join(f"`{f}`" for f in target_files[:8]) if target_files else "(modified files)"
    msgs.append(
        LLMMessage(
            role="user",
            content=(
                "### STAGE-4 T4 LOCALIZED FIX (Minimal Surgical Patch)\n"
                f"Source: `{failure_kind}`\n"
                f"Target Files: {files_str}\n\n"
                f"### Issues to Fix\n```\n{error_or_bullets.strip()[:2_500]}\n```\n\n"
                "Apply the smallest complete fix ONLY for the items above. "
                "Do NOT revert working changes, skip tests, or explore unrelated files."
            ),
        )
    )
    return msgs


def format_stacked_stage_summary(
    stages: Sequence[StageTelemetry],
    *,
    gates_passed: bool,
) -> str:
    """Render the zero-bloat 4-stage stacked telemetry summary without an extra LLM call."""
    by_stage: dict[str, StageTelemetry] = {s.stage: s for s in stages}
    lines: list[str] = []
    total_in = 0
    total_out = 0
    total_cache = 0
    for key in ("T1", "T2", "T3", "T4"):
        s = by_stage.get(key)
        if s is None:
            lines.append(f"{key} [skipped] — skipped | in: 0 | out: 0 | cache: 0")
            continue
        total_in += s.tokens_in
        total_out += s.tokens_out
        total_cache += s.tokens_cache_read
        if key == "T2" and s.action == "implemented":
            action_str = f"implemented ({s.files_changed_count} files)"
        else:
            action_str = s.action
        lines.append(
            f"{key} [{s.model}] — {action_str} | in: {s.tokens_in} "
            f"| out: {s.tokens_out} | cache: {s.tokens_cache_read}"
        )
    gate_status = "PASS" if gates_passed else "FAIL"
    total_in_all = total_in + total_cache
    cache_pct = round((total_cache / total_in_all) * 100) if total_in_all > 0 else 0
    lines.append(
        f"TOTAL — in: {total_in} | out: {total_out} | cache: {total_cache} "
        f"| gates: {gate_status} | saved: {cache_pct}%"
    )
    return "\n".join(lines)


class TaskLoopResult(FrozenModel):
    """Final verified result and token economy metrics of one closed-loop chat task."""

    status: Literal[
        "verified_passed",
        "halted_max_attempts",
        "halted_stagnation",
        "halted_no_changes",
        "halted_anti_cheat",
        "halted_awaiting_retry_approval",
        "ask_answered",
    ]
    attempts: int = Field(ge=0)
    max_attempts: int = Field(ge=1)
    files_changed: list[str] = Field(default_factory=list)
    unified_diff: str = ""
    gate_results: list[GateCheckSummary] = Field(default_factory=list)
    worker_tool: str = "antigravity_cli"
    worker_model: str = "unknown"
    model_tier: ModelTier = "primary"
    active_tier: TierKey = "tier2_coder"
    tiers_used: list[str] = Field(default_factory=list)
    stage_telemetry: list[StageTelemetry] = Field(default_factory=list)
    runner_kind: str = "CLI"
    provider: str = "antigravity_cli"
    used_fallback: bool = False
    gear_used: str = "gear2_cli"
    tier0_autofix_saves: int = Field(default=0, ge=0)
    need_context_count: int = Field(default=0, ge=0)
    diff_coverage_pct: float | None = None
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    cost_billing_mode: str = "subscription_quota"
    prompt_tokens_estimated: int = Field(default=0, ge=0)
    total_tokens_in: int = Field(default=0, ge=0)
    total_tokens_out: int = Field(default=0, ge=0)
    total_tokens_cache_read: int = Field(default=0, ge=0)
    total_tokens_cache_write: int = Field(default=0, ge=0)
    cache_hit_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    cache_savings_usd: float = 0.0
    raw_log_tokens: int = Field(default=0, ge=0)
    sliced_log_tokens: int = Field(default=0, ge=0)
    zone_a_sha256: str = ""
    compaction_performed: bool = False
    next_compaction_state: CompactionState = Field(default_factory=CompactionState)
    assistant_summary: str = ""
    halt_reason: str | None = None
    retry_ticket: PendingRetryTicket | None = None
    brain_updated: bool = False


def format_tier_calibrated_brief(
    tier: str,
    task_prompt: str,
    *,
    target_files: Sequence[str] = (),
    invariants: Sequence[str] = (),
    verify_cmd: str | None = None,
) -> str:
    """Format a tier-calibrated worker brief (fable-orchestration pattern)."""
    low = (tier or "tier2_coder").strip().lower()
    files_str = ", ".join(f"`{f}`" for f in target_files[:8]) if target_files else "(scoped by context)"
    inv_block = (
        "\n".join(f"- {inv.strip()}" for inv in invariants[:8] if inv.strip())
        if invariants
        else "- Follow active workspace rules and maintain zero stubs."
    )
    verify_line = f"`{verify_cmd}`" if verify_cmd else "(targeted verification gate)"

    if low == "tier1_architect":
        return (
            "### TIER-1 ARCHITECT BRIEF (Judgment & Invariants)\n"
            f"Goal: {task_prompt.strip()}\n\n"
            f"Invariants & Constraints:\n{inv_block}\n\n"
            "Focus on architectural soundness, contract fidelity, and minimal blast radius."
        )
    if low == "tier4_fast":
        return (
            "### TIER-4 FAST-FIX BRIEF (Minimal Surgical Patch)\n"
            f"Allowed Targets: {files_str}\n"
            f"Verify Command: {verify_line}\n"
            f"Surgical Fix Specification:\n{task_prompt.strip()}\n"
            "Touch ONLY the listed target files; make the smallest complete fix."
        )
    return (
        "### TIER-2 CODER BRIEF (Scoped Implementation)\n"
        f"Target Files: {files_str}\n"
        f"Verify Command: {verify_line}\n"
        f"Invariants:\n{inv_block}\n\n"
        f"Task:\n{task_prompt.strip()}"
    )


def _extract_terms(prompt: str) -> list[str]:
    seen: set[str] = set()
    terms: list[str] = []
    for m in _IDENT_RE.finditer(prompt):
        tok = m.group(0)
        if tok.lower() in _STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        terms.append(tok)
    return terms[:6]


def _discover_targets_zero_token(
    repo_root: Path,
    prompt: str,
    graph: CodeGraph | None,
    *,
    brain: BrainStore | None = None,
) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    for match in _FILE_PATH_RE.finditer(prompt):
        rel = match.group(0).replace("\\", "/")
        if (repo_root / rel).is_file() and rel not in seen:
            seen.add(rel)
            found.append(rel)

    # V7 Hybrid RRF Retriever (SQLite FTS5 + Git Co-Change + Seeded PPR, 0 LLM tokens)
    if brain is not None:
        try:
            retriever = HybridRetriever(brain.root / RETRIEVAL_INDEX_DB, repo_root)
            retriever.sync_delta()
            for hit in retriever.retrieve(prompt, top_k=8, graph=graph):
                if hit.path not in seen and (repo_root / hit.path).is_file():
                    seen.add(hit.path)
                    found.append(hit.path)
                if len(found) >= 8:
                    break
        except Exception as exc:
            logger.debug("Hybrid RRF retrieval fallback to lexical search: %s", exc)

    for term in _extract_terms(prompt):
        hits = search_text(repo_root, term, max_hits=15)
        for m in hits.matches:
            if m.file not in seen:
                seen.add(m.file)
                found.append(m.file)
            if len(found) >= 8:
                break
        if len(found) >= 8:
            break

    if graph is not None and found:
        try:
            all_syms = (
                list(graph.symbols.values())
                if isinstance(graph.symbols, Mapping)
                else list(graph.symbols)
            )
            seed_syms = [s.id for s in all_syms if s.file in set(found[:4])][:6]
            if seed_syms:
                reached = graph.dependents(seed_syms, depth=1)
                sym_file = {s.id: s.file for s in all_syms}
                for sid in reached:
                    fpath = sym_file.get(sid)
                    if fpath and fpath not in seen and (repo_root / fpath).is_file():
                        seen.add(fpath)
                        found.append(fpath)
                        if len(found) >= 8:
                            break
        except Exception as exc:
            logger.debug("Blast radius neighbor lookup skipped: %s", exc)

    return found[:8]


def _load_verify_suites(brain: BrainStore, repo_root: Path) -> list[DiscoveredVerifySuite]:
    for candidate in (brain.root / VERIFY_SUITES_FILE, repo_root / ".gladron_brain" / VERIFY_SUITES_FILE):
        if candidate.is_file():
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(raw, list) and len(raw) > 0:
                    return [DiscoveredVerifySuite.model_validate(item) for item in raw]
            except Exception as exc:
                logger.debug("Skipping invalid verify suites file %s: %s", candidate, exc)
                continue
    discovered = discover_project_suites(repo_root)
    if discovered:
        try:
            brain.write_text(
                VERIFY_SUITES_FILE,
                json.dumps([s.model_dump(mode="json") for s in discovered], indent=2) + "\n",
            )
        except Exception as exc:
            logger.debug("Could not cache newly discovered verify suites: %s", exc)
    return discovered


def compile_surgical_task_prompt(
    *,
    repo_root: Path,
    brain: BrainStore,
    user_prompt: str,
    history: Sequence[HistoryTurn],
    compaction_state: CompactionState | None,
    compaction_policy: BatchCompactionPolicy,
    graph: CodeGraph | None = None,
    suites: Sequence[DiscoveredVerifySuite] = (),
    zone_a_variant: ZoneAVariant = "minimal",
    global_rules_path: Path | None = None,
    streamlined: bool = False,
    brain_context_block: str = "",
) -> tuple[list[LLMMessage], str, bool, CompactionState, list[str], int]:
    """Compile a 3-zone cache-stable, surgical Worker Task Prompt."""
    zone_a_sections: dict[str, str] = {}
    if zone_a_variant != "none":
        if brain.exists("Core.md"):
            core_txt = brain.read_text("Core.md").strip()
            if core_txt:
                zone_a_sections["INVARIANTS"] = core_txt
        global_rules_txt = read_rules_file(global_rules_path)
        project_rules_txt = brain.read_text("Rules.md").strip() if brain.exists("Rules.md") else ""
        repo_rules_txt = read_rules_file(repo_root / ".gladron_brain" / "Rules.md")
        combined_project_rules = merge_global_and_project_rules(project_rules_txt, repo_rules_txt)
        merged_rules_txt = merge_global_and_project_rules(global_rules_txt, combined_project_rules)
        if merged_rules_txt:
            zone_a_sections["ACTIVE_RULES"] = merged_rules_txt
        if zone_a_variant == "full":
            if brain.exists("CONVENTIONS.md"):
                conv_txt = brain.read_text("CONVENTIONS.md").strip()
                if conv_txt:
                    zone_a_sections["CONVENTIONS"] = conv_txt
            if brain.exists(LESSONS_FILE):
                lessons_txt = brain.read_text(LESSONS_FILE).strip()
                if lessons_txt:
                    zone_a_sections["LESSONS"] = lessons_txt

        repomap_txt = brain.read_text(REPO_MAP_FILE).strip() if brain.exists(REPO_MAP_FILE) else ""
        if not repomap_txt:
            rm = build_repo_map(repo_root, graph=graph, token_budget=DEFAULT_GLOBAL_MAP_BUDGET)
            repomap_txt = rm.text
            if repomap_txt:
                brain.write_text(REPO_MAP_FILE, repomap_txt)
        if repomap_txt:
            zone_a_sections["REPO_MAP"] = repomap_txt

    zone_a_text, zone_a_sha = compile_zone_a(zone_a_sections, strict=False)
    if zone_a_text:
        assert_no_volatile_tokens(zone_a_text)

    target_files = _discover_targets_zero_token(repo_root, user_prompt, graph, brain=brain)
    tail_parts: list[str] = [f"### Task\n{user_prompt.strip()}"]
    if target_files:
        tail_parts.append("### Target Files\n" + "\n".join(f"- `{f}`" for f in target_files))
        focus = build_focus_repo_map(repo_root, focus_files=target_files, graph=graph, token_budget=900)
        if focus.text:
            tail_parts.append(f"### Focused Symbol Map\n{focus.text}")
        packed = pack_task_context(
            repo_root,
            targets=[(f, None) for f in target_files[:5]],
            graph=graph,
            token_budget=2_400,
        )
        if packed.rendered:
            tail_parts.append(f"### Target Symbol Slices\n{packed.rendered}")
        scoped_rules_txt = load_glob_scoped_rules(repo_root, target_files)
        if scoped_rules_txt:
            tail_parts.append(f"### Scoped Rules\n{scoped_rules_txt}")

    effective_brain_block = brain_context_block.strip()
    if not effective_brain_block:
        try:
            b_prof = load_brain_profile(brain)
            if b_prof.profile != "manual" and b_prof.passage_budget_tokens > 0:
                b_parts: list[str] = []
                b_roots = [brain.root]
                repo_b = repo_root / ".gladron_brain"
                if repo_b.is_dir() and repo_b.resolve() != brain.root.resolve():
                    b_roots.append(repo_b)
                p_ret = PassageRetriever(brain.root / PASSAGE_INDEX_DB, b_roots)
                p_ret.ensure_fresh_index()
                p_res = p_ret.retrieve(
                    user_prompt,
                    max_passages=b_prof.max_passages,
                    token_budget=b_prof.passage_budget_tokens,
                    auto_reindex_stale=True,
                    strip_fillers=True,
                    share="balanced",
                )
                if p_res.passages:
                    p_txt = "\n\n".join(
                        f"[{p.source_path} § {p.heading}]\n{p.text}" for p in p_res.passages
                    )
                    if p_res.unmatched_terms:
                        p_txt += f"\n\n[Unmatched query terms: {', '.join(p_res.unmatched_terms[:8])}]"
                    b_parts.append(f"### Relevant Brain Passages\n{p_txt}")
                try:
                    l_store = LessonStore(brain.root, repo_root)
                    inj_lessons = l_store.get_injectable_lessons(target_files=target_files)
                    if inj_lessons:
                        l_lines = [f"- [{ls.slug}] {ls.text}" for ls in inj_lessons[:6]]
                        b_parts.append("### Confirmed Brain Lessons\n" + "\n".join(l_lines))
                except Exception as l_exc:
                    logger.debug("TaskLoop LessonStore lookup skipped: %s", l_exc)
                effective_brain_block = "\n\n".join(b_parts).strip()
        except Exception as b_exc:
            logger.debug("TaskLoop Brain retrieval skipped: %s", b_exc)
    if effective_brain_block:
        tail_parts.append(effective_brain_block)

    verify_lines: list[str] = []
    for s in suites:
        for grp in (s.lint_cmds, s.type_cmds, s.test_cmds):
            verify_lines.extend(
                f"- [{s.subproject_root}] `{Path(cmd[0]).name} {' '.join(cmd[1:])}`"
                for cmd in grp[:1]
            )
    if verify_lines:
        tail_parts.append("### Independent Verification Gates\n" + "\n".join(verify_lines[:6]))

    exec_directive = (
        _STREAMLINED_EXECUTION_DIRECTIVE
        if streamlined
        else f"{_ANTI_EXPLORATION_DIRECTIVE} {_GLOBAL_ENGLISH_200_CHAR_RULE}"
    )
    tail_parts.append(f"### Execution Rules\n{exec_directive}")
    tail_msg = LLMMessage(role="user", content="\n\n".join(tail_parts))

    stable, next_comp = compile_cache_stable_prompt(
        zone_a_system=zone_a_text,
        history=history,
        current_tail=tail_msg,
        policy=compaction_policy,
        prior_state=compaction_state,
        strict_zone_a=False,
    )
    msgs = stable.to_messages()
    est_tokens = sum(estimate_tokens(m.content) for m in msgs)
    return msgs, zone_a_sha, stable.compaction_performed, next_comp, target_files, est_tokens


async def _git_dirty_files(repo_root: Path) -> set[str]:
    if not (repo_root / ".git").exists():
        return set()
    res = await safe_run_async(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        timeout_s=20.0,
        env_allowlist=_GIT_ENV_ALLOWLIST,
    )
    if res.returncode != 0:
        return set()
    files: set[str] = set()
    for raw in res.stdout.splitlines():
        if len(raw) >= 4:
            rel = raw[3:].strip().strip('"').replace("\\", "/")
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            if rel and not rel.startswith((".gladron/", ".gladron_brain/", "graphify-out/")):
                files.add(rel)
    return files


_NON_GIT_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".gladron",
        ".gladron_brain",
        "graphify-out",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
    }
)


def _snapshot_non_git_files(
    repo_root: Path,
    *,
    max_files: int = 2_000,
) -> dict[str, tuple[int, int]]:
    """Snapshot `(mtime_ns, size_bytes)` for workspaces without `.git` (capped for speed)."""
    snap: dict[str, tuple[int, int]] = {}
    if not repo_root.is_dir():
        return snap
    count = 0
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in _NON_GIT_SKIP_DIRS]
        cur_dir = Path(dirpath)
        for fname in filenames:
            fp = cur_dir / fname
            try:
                rel = fp.relative_to(repo_root).as_posix()
                st = fp.stat()
                snap[rel] = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
            count += 1
            if count >= max_files:
                return snap
    return snap


async def _snapshot_dirty_files(repo_root: Path) -> dict[str, tuple[int, int]]:
    """Snapshot `(mtime_ns, size_bytes)` for dirty/untracked files (or all files if non-git)."""
    if not (repo_root / ".git").exists():
        return await asyncio.to_thread(_snapshot_non_git_files, repo_root)
    dirty = await _git_dirty_files(repo_root)
    snap: dict[str, tuple[int, int]] = {}
    for rel in dirty:
        fp = repo_root / rel
        try:
            st = fp.stat()
            snap[rel] = (st.st_mtime_ns, st.st_size)
        except OSError:
            snap[rel] = (0, -1)
    return snap


async def _git_head_sha(repo_root: Path) -> str | None:
    """Return the current git HEAD commit SHA, or None when unborn or non-git."""
    if not (repo_root / ".git").exists():
        return None
    res = await safe_run_async(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=repo_root,
        timeout_s=15.0,
        env_allowlist=_GIT_ENV_ALLOWLIST,
    )
    if res.returncode != 0:
        return None
    sha = res.stdout.strip()
    return sha or None


async def _git_committed_files_since(repo_root: Path, base_sha: str | None) -> list[str]:
    """Return files changed in git commits created after `base_sha` up to current HEAD."""
    post_head = await _git_head_sha(repo_root)
    if not post_head or post_head == base_sha:
        return []
    if base_sha:
        argv = ["git", "diff", "--name-only", f"{base_sha}..{post_head}"]
    else:
        argv = ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", post_head]
    res = await safe_run_async(
        argv,
        cwd=repo_root,
        timeout_s=20.0,
        env_allowlist=_GIT_ENV_ALLOWLIST,
    )
    if res.returncode != 0:
        return []
    files: list[str] = []
    for line in res.stdout.splitlines():
        rel = line.strip().replace("\\", "/")
        if rel and not rel.startswith((".gladron/", ".gladron_brain/", "graphify-out/")):
            files.append(rel)
    return sorted(set(files))


async def _git_diff_text(
    repo_root: Path,
    paths: Sequence[str] | None = None,
    *,
    base_rev: str | None = None,
) -> str:
    if not (repo_root / ".git").exists():
        return ""
    ref = base_rev.strip() if base_rev and base_rev.strip() else "HEAD"
    argv = ["git", "diff", ref]
    if paths:
        clean_paths = [p.replace("\\", "/") for p in paths if p.strip()]
        if clean_paths:
            argv.extend(["--", *clean_paths])
    res = await safe_run_async(
        argv,
        cwd=repo_root,
        timeout_s=25.0,
        env_allowlist=_GIT_ENV_ALLOWLIST,
    )
    return res.stdout if res.returncode == 0 else ""


def _slice_diff_balanced(diff_text: str, max_chars: int) -> str:
    """Slice a multi-file unified diff fairly across ALL files so later files are never dropped."""
    if len(diff_text) <= max_chars:
        return diff_text
    raw_sections = re.split(r"(?m)^(?=diff --git )", diff_text)
    sections = [s for s in raw_sections if s.strip()]
    if len(sections) <= 1:
        return diff_text[:max_chars] + "\n... [diff truncated for token budget]"
    file_headers = [s.splitlines()[0] for s in sections]
    summary = "# Modified files in diff (truncated per file):\n" + "\n".join(
        f"# - {h}" for h in file_headers
    )
    remaining = max(500, max_chars - len(summary) - 64)
    per_file = max(300, remaining // len(sections))
    parts = [summary]
    for sec in sections:
        if len(sec) <= per_file:
            parts.append(sec.rstrip())
        else:
            parts.append(sec[:per_file].rstrip() + "\n... [file diff truncated]")
    return "\n".join(parts)


async def _git_diff_compact(
    repo_root: Path,
    paths: Sequence[str] | None = None,
    *,
    base_rev: str | None = None,
) -> str:
    """Return a compact `-U1` git diff excluding lockfiles/minified bundles, balanced across all files."""
    if not (repo_root / ".git").exists():
        return ""
    ref = base_rev.strip() if base_rev and base_rev.strip() else "HEAD"
    argv = ["git", "diff", "-U1", ref, "--"]
    if paths:
        clean_paths = [p.replace("\\", "/") for p in paths if p.strip()]
        if clean_paths:
            argv.extend(clean_paths)
    argv.extend(_COMPACT_DIFF_EXCLUDES)
    res = await safe_run_async(
        argv,
        cwd=repo_root,
        timeout_s=25.0,
        env_allowlist=_GIT_ENV_ALLOWLIST,
    )
    if res.returncode != 0:
        return ""
    text = res.stdout.strip()
    return _slice_diff_balanced(text, _T3_MAX_DIFF_CHARS)


def _count_diff_changed_lines(unified_diff: str) -> int:
    """Count added/removed content lines in a unified diff (excluding +++ / --- headers)."""
    count = 0
    for line in unified_diff.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith(("+", "-")):
            count += 1
    return count


def _should_run_t3_review(changed_files: Sequence[str], unified_diff: str) -> bool:
    """Skip T3 review for tiny 1-file non-security diffs (<=80 changed lines) when gates passed."""
    if len(changed_files) >= 2:
        return True
    if _count_diff_changed_lines(unified_diff) > _T3_SKIP_MAX_CHANGED_LINES:
        return True
    for raw in changed_files:
        norm = raw.replace("\\", "/").lower()
        if any(tok in norm for tok in _STAGE3_SENSITIVE_PATH_TOKENS):
            return True
    return False


def _match_targeted_tests(
    repo_root: Path,
    changed_files: Sequence[str],
    suite: DiscoveredVerifySuite,
) -> list[str]:
    sub_root = repo_root if suite.subproject_root == "." else (repo_root / suite.subproject_root)
    prefix = "" if suite.subproject_root == "." else f"{suite.subproject_root}/"
    targets: list[str] = []
    for rel in changed_files:
        if prefix and not rel.startswith(prefix):
            continue
        inner = rel[len(prefix) :] if prefix else rel
        p = Path(inner)
        if p.name.startswith("test_") or ".test." in p.name or p.name.endswith("_test.py"):
            if (sub_root / inner).is_file():
                targets.append(inner)
            continue
        stem = p.stem
        for candidate in (
            f"tests/test_{stem}.py",
            f"tests/{p.parent.name}/test_{stem}.py",
            f"{p.parent.as_posix()}/{stem}.test.ts",
            f"{p.parent.as_posix()}/{stem}.test.tsx",
        ):
            clean = candidate.lstrip("./")
            if (sub_root / clean).is_file() and clean not in targets:
                targets.append(clean)
    return targets[:6]


async def verify_workspace_changes(
    *,
    repo_root: Path,
    changed_files: Sequence[str],
    unified_diff: str,
    suites: Sequence[DiscoveredVerifySuite],
    protected_paths: Sequence[str] = (),
    boundary_rules: Sequence[BoundaryRule] = (),
    check_diff_coverage: bool = False,
) -> tuple[bool, list[GateCheckSummary], str, str, int, int, bool]:
    """Run independent Stage 0..3 verification over changed files and unified diff.

    Returns `(all_passed, gate_summaries, failing_gate, sliced_error, raw_tok, sliced_tok, anti_cheat_hit)`.
    """
    summaries: list[GateCheckSummary] = []
    raw_tok = 0
    sliced_tok = 0

    # Anti-cheat + reward-hacking + secret scan on diff
    anti_reasons: list[str] = []
    for rel in changed_files:
        for prot in protected_paths:
            prefix = prot.rstrip("/*")
            if prefix and (rel == prefix or rel.startswith(prefix + "/")):
                anti_reasons.append(f"Protected path modified: {rel}")
    if unified_diff:
        if _BARE_TYPE_IGNORE_RE.search(unified_diff):
            anti_reasons.append("Bare '# type: ignore' without error code/reason introduced")
        if _SKIP_TEST_RE.search(unified_diff):
            anti_reasons.append("Test skip/xfail decorator introduced")
        if _SECRET_LINE_RE.search(unified_diff):
            anti_reasons.append("Potential secret/credential pattern detected in diff")
        secret_scan = scan_diff_secrets(unified_diff, changed_files=changed_files)
        if secret_scan.blocked:
            anti_reasons.extend(
                f"[HARD SECRET:{sf.rule}] {sf.file}:{sf.line_number}: {sf.detail}"
                for sf in secret_scan.hard_findings
            )
        tamper_findings = detect_reward_hacking(unified_diff, changed_files)
        for finding in tamper_findings:
            reason = f"[{finding.code}] {finding.file}: {finding.detail}"
            if reason not in anti_reasons:
                anti_reasons.append(reason)
    if anti_reasons:
        msg = "; ".join(anti_reasons)
        summaries.append(GateCheckSummary(stage="anti_cheat", tool="policy", passed=False, error_excerpt=msg))
        return False, summaries, "anti_cheat", msg, estimate_tokens(msg), estimate_tokens(msg), True
    summaries.append(GateCheckSummary(stage="anti_cheat", tool="policy", passed=True))

    # Architecture boundary rules (0-token AST import check)
    if boundary_rules:
        t_b = time.monotonic()
        violations = await asyncio.to_thread(
            check_architecture_boundaries,
            repo_root,
            changed_files,
            boundary_rules,
        )
        b_ms = int((time.monotonic() - t_b) * 1000)
        if violations:
            b_msg = "; ".join(
                f"[{v.rule_name}] {v.file} imports forbidden {v.imported}: {v.detail}"
                for v in violations[:8]
            )
            summaries.append(
                GateCheckSummary(
                    stage="stage_1_boundaries",
                    tool="boundary_check",
                    passed=False,
                    duration_ms=b_ms,
                    error_excerpt=b_msg[:500],
                )
            )
            b_tok = estimate_tokens(b_msg)
            return False, summaries, "stage_1_boundaries", b_msg, b_tok, b_tok, False
        summaries.append(
            GateCheckSummary(
                stage="stage_1_boundaries",
                tool="boundary_check",
                passed=True,
                duration_ms=b_ms,
            )
        )

    # Stage 0: AST syntax and completeness check
    t0 = time.monotonic()
    s0 = await asyncio.to_thread(run_builtin_stage0, repo_root, list(changed_files))
    s0_ms = int((time.monotonic() - t0) * 1000)
    if not s0.passed:
        sliced = slice_verification_log(s0.raw_output, tool="mypy", max_tokens=700)
        raw_tok += sliced.raw_tokens
        sliced_tok += sliced.sliced_tokens
        summaries.append(
            GateCheckSummary(
                stage="stage_0_syntax_stubs",
                tool="ast_stubcheck",
                passed=False,
                duration_ms=s0_ms,
                error_excerpt=sliced.rendered[:500],
            )
        )
        return False, summaries, "stage_0_syntax_stubs", sliced.rendered, raw_tok, sliced_tok, False
    summaries.append(
        GateCheckSummary(stage="stage_0_syntax_stubs", tool="ast_stubcheck", passed=True, duration_ms=s0_ms)
    )

    # Stage 1 & 2: Subproject lint/type & targeted tests
    changed_set = set(changed_files)
    for suite in suites:
        prefix = "" if suite.subproject_root == "." else f"{suite.subproject_root}/"
        sub_changed = [
            f[len(prefix) :] if prefix else f
            for f in changed_set
            if not prefix or f.startswith(prefix)
        ]
        if not sub_changed:
            continue
        sub_cwd = repo_root if suite.subproject_root == "." else (repo_root / suite.subproject_root)
        if not sub_cwd.is_dir():
            continue

        # Stage 1: Lint & typecheck (scoped to changed python files when ruff/mypy)
        for cmd_group, stage_label in ((suite.lint_cmds, "stage_1_lint"), (suite.type_cmds, "stage_1_type")):
            for base_cmd in cmd_group[:1]:
                tool_name = Path(base_cmd[0]).stem.lower()
                argv = list(base_cmd)
                if tool_name in ("ruff", "mypy"):
                    py_files = [f for f in sub_changed if f.endswith(".py") and (sub_cwd / f).is_file()]
                    if not py_files:
                        continue
                    flags = [a for a in argv[1:] if a.startswith("-") or a == "check"]
                    argv = [argv[0], *flags, *py_files]
                t1 = time.monotonic()
                scrubbed_env = scrub_test_env({})
                stage1_timeout = 600.0 if tool_name == "cargo" else 90.0
                res = await safe_run_async(
                    argv,
                    cwd=sub_cwd,
                    timeout_s=stage1_timeout,
                    extra_env=scrubbed_env,
                )
                dur = int((time.monotonic() - t1) * 1000)
                if res.returncode != 0:
                    compressed = compress_command_output(
                        argv,
                        res.stdout,
                        res.stderr,
                        returncode=int(res.returncode or 1),
                        max_tokens=900,
                    )
                    hint: Literal["pytest", "mypy", "ruff", "tsc", "auto"] = (
                        "ruff"
                        if tool_name == "ruff"
                        else (
                            "mypy"
                            if tool_name == "mypy"
                            else ("tsc" if tool_name == "tsc" else "auto")
                        )
                    )
                    sliced = slice_verification_log(compressed.text, tool=hint, max_tokens=700)
                    raw_tok += max(compressed.raw_tokens, sliced.raw_tokens)
                    sliced_tok += sliced.sliced_tokens
                    summaries.append(
                        GateCheckSummary(
                            stage=stage_label,
                            tool=tool_name,
                            passed=False,
                            duration_ms=dur,
                            error_excerpt=sliced.rendered[:500],
                        )
                    )
                    return (
                        False,
                        summaries,
                        f"{stage_label}:{tool_name}",
                        sliced.rendered,
                        raw_tok,
                        sliced_tok,
                        False,
                    )
                summaries.append(
                    GateCheckSummary(
                        stage=stage_label,
                        tool=tool_name,
                        passed=True,
                        duration_ms=dur,
                    )
                )

        # Stage 2: Targeted tests
        for base_test in suite.test_cmds[:1]:
            tool_name = Path(base_test[0]).stem.lower()
            targeted = _match_targeted_tests(repo_root, list(changed_files), suite)
            argv = list(base_test)
            if tool_name == "pytest":
                if targeted:
                    argv = [argv[0], "--no-cov", "-q", *targeted]
                else:
                    continue
            elif tool_name == "vitest" and targeted:
                argv = [argv[0], "run", *targeted]
            elif not targeted and suite.subproject_root != "." and tool_name != "cargo":
                continue

            t2 = time.monotonic()
            scrubbed_test_env = scrub_test_env({})
            stage2_timeout = 600.0 if tool_name == "cargo" else 120.0
            res = await safe_run_async(
                argv,
                cwd=sub_cwd,
                timeout_s=stage2_timeout,
                extra_env=scrubbed_test_env,
            )
            dur = int((time.monotonic() - t2) * 1000)
            if res.returncode != 0:
                compressed = compress_command_output(
                    argv,
                    res.stdout,
                    res.stderr,
                    returncode=int(res.returncode or 1),
                    max_tokens=900,
                )
                sliced = slice_verification_log(
                    compressed.text,
                    tool="pytest" if tool_name == "pytest" else "auto",
                    max_tokens=700,
                )
                raw_tok += max(compressed.raw_tokens, sliced.raw_tokens)
                sliced_tok += sliced.sliced_tokens
                summaries.append(
                    GateCheckSummary(
                        stage="stage_2_tests",
                        tool=tool_name,
                        passed=False,
                        duration_ms=dur,
                        error_excerpt=sliced.rendered[:500],
                    )
                )
                return (
                    False,
                    summaries,
                    f"stage_2_tests:{tool_name}",
                    sliced.rendered,
                    raw_tok,
                    sliced_tok,
                    False,
                )
            summaries.append(
                GateCheckSummary(
                    stage="stage_2_tests",
                    tool=tool_name,
                    passed=True,
                    duration_ms=dur,
                )
            )
            if check_diff_coverage and tool_name == "pytest" and unified_diff:
                cov_t0 = time.monotonic()
                cov_res = await asyncio.to_thread(
                    check_diff_line_coverage,
                    sub_cwd,
                    unified_diff,
                    [argv[0], "-q", *targeted],
                )
                cov_ms = int((time.monotonic() - cov_t0) * 1000)
                summaries.append(
                    GateCheckSummary(
                        stage="stage_2_diff_coverage",
                        tool="diff_coverage",
                        passed=cov_res.passed,
                        duration_ms=cov_ms,
                        error_excerpt=None if cov_res.passed else cov_res.detail[:500],
                    )
                )
                if not cov_res.passed:
                    return (
                        False,
                        summaries,
                        "stage_2_diff_coverage",
                        cov_res.detail,
                        raw_tok,
                        sliced_tok,
                        False,
                    )

    return True, summaries, "", "", raw_tok, sliced_tok, False


class AutonomousTaskLoop:
    """Closed-loop Prompt -> Dispatch -> Independent Verify -> Auto-Retry -> Brain Update engine."""

    def __init__(
        self,
        *,
        router: TaskLoopRouter,
        brain_for: Callable[[str], BrainStore],
        session_factory: sessionmaker[Session],
        adapter_registry: AdapterRegistry | None = None,
        map_manager: MapManager | None = None,
        graph_for: Callable[[str], CodeGraph | None] | None = None,
        diff_reviewer: CrossModelDiffReviewer | None = None,
        harness_engine: HarnessEngine | None = None,
        protected_paths: Sequence[str] = (),
        max_attempts: int = 3,
        global_rules_path: Path | None = None,
        data_root: Path | None = None,
        security_gates_enabled_fn: Callable[[], bool] | None = None,
        semantic_search_fn: Callable[[Path, BrainStore, str], Awaitable[list[str]]] | None = None,
    ) -> None:
        self._router = router
        self._brain_for = brain_for
        self._session_factory = session_factory
        self._adapter_registry = adapter_registry
        self._map_manager = map_manager
        self._graph_for = graph_for
        self._diff_reviewer = diff_reviewer
        self._harness_engine = harness_engine
        self._protected_paths = tuple(protected_paths)
        self._max_attempts = max(1, min(max_attempts, 5))
        self._global_rules_path = global_rules_path
        self._data_root = data_root
        self._security_gates_enabled_fn = security_gates_enabled_fn
        self._semantic_search_fn = semantic_search_fn

    def _security_gates_enabled(self) -> bool:
        if self._security_gates_enabled_fn is None:
            return True
        return bool(self._security_gates_enabled_fn())

    async def _emit(self, cb: StageEventCallback | None, event: TaskStageEvent) -> None:
        if cb is None:
            return
        res = cb(event)
        if asyncio.iscoroutine(res):
            await res

    def _project_worker_config(
        self, project_id: str
    ) -> tuple[str | None, str | None, str, str | None, str | None, dict[str, object]]:
        with self._session_factory() as session:
            proj = session.get(models_core.Project, project_id)
            s_json: dict[str, object] = (
                dict(proj.settings_json) if proj and isinstance(proj.settings_json, dict) else {}
            )
        tool_id, model_id = extract_cli_worker_from_settings(s_json)
        llm_cfg = s_json.get("llm", {}) if isinstance(s_json, Mapping) else {}
        routes = llm_cfg.get("routes", {}) if isinstance(llm_cfg, Mapping) else {}
        chat_r = routes.get("chat", {}) if isinstance(routes, Mapping) else {}
        chat_prov = str(chat_r.get("provider", "")) if isinstance(chat_r, Mapping) else ""
        pref = s_json.get("model_preference", {}) if isinstance(s_json, Mapping) else {}
        small_model = (
            str(pref.get("small_task_model") or "").strip() or None
            if isinstance(pref, Mapping)
            else None
        )
        small_prov = (
            str(pref.get("small_task_provider") or "").strip() or None
            if isinstance(pref, Mapping)
            else None
        )
        has_tiers = (
            "use_global_models" in s_json
            or "model_tiers" in s_json
            or (self._data_root is not None and global_model_tiers_path(self._data_root).is_file())
        )
        if has_tiers:
            global_profile = load_global_model_tiers(self._data_root)
            _, _, tiers, _ = resolve_project_model_tiers(s_json, global_profile=global_profile)
            coder = tiers.tier2_coder
            if coder.provider in ("antigravity_cli", "codex_cli"):
                tool_id = "codex" if coder.provider == "codex_cli" else "antigravity"
                return tool_id, coder.model, coder.provider, small_prov, small_model, s_json
        return tool_id, model_id, chat_prov, small_prov, small_model, s_json

    async def _dispatch_external_cli(
        self,
        *,
        project_id: str,
        repo_root: Path,
        tool_id: str,
        model_id: str | None,
        prompt_text: str,
        attempt: int,
    ) -> str:
        if self._adapter_registry is None:
            raise GladronError("AdapterRegistry is not configured")
        adapters_map = getattr(self._adapter_registry, "_adapters", {})
        adapter = adapters_map.get(tool_id) if isinstance(adapters_map, Mapping) else None
        if adapter is None:
            raise GladronError(
                f"Configured CLI worker '{tool_id}' is not registered (automatic fallback disabled)."
            )
        task_id = uuid.uuid4().hex[:12]
        prompt_path = repo_root / ".gladron" / "tasks" / f"chat-{task_id}-att-{attempt}.md"
        handoff_path = repo_root / ".gladron" / "handoff" / f"chat-{task_id}.json"
        pkg = TaskPackage(
            task_id=task_id,
            project_id=project_id,
            module_id=f"chat-{task_id}",
            module_order=0,
            attempt=attempt,
            prompt_text=prompt_text,
            prompt_path=prompt_path,
            handoff_path=handoff_path,
            cwd=repo_root,
            branch="HEAD",
            timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
            context_sha256=sha256_hex(prompt_text)[:16],
            tool_id=tool_id,
            model=model_id,
        )
        # Never silently fall back to another CLI adapter; execute only the selected worker.
        handle = await adapter.dispatch(pkg)
        try:
            while True:
                poll_res = await adapter.poll(handle)
                if poll_res.state in (WorkerState.FINISHED, WorkerState.FAILED):
                    if poll_res.state == WorkerState.FAILED:
                        raise GladronError(f"CLI worker {adapter.name} failed: {poll_res.detail}")
                    return poll_res.output_tail or f"Completed via {adapter.name}."
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            await adapter.cancel(handle)
            raise

    async def execute(
        self,
        *,
        project_id: str,
        repo_root: Path,
        user_prompt: str,
        history: Sequence[HistoryTurn],
        compaction_state: CompactionState | None,
        compaction_policy: BatchCompactionPolicy,
        on_stage: StageEventCallback | None = None,
        chat_id: str = "",
        require_retry_approval: bool = True,
        allow_single_approved_retry: bool = False,
        prior_error_context: str | None = None,
        additional_guidance: str | None = None,
        allowed_scope: set[str] | None = None,
        boundary_rules: Sequence[BoundaryRule] = (),
        quota_status: Mapping[str, object] | None = None,
        stagnation_tracker: StagnationTracker | None = None,
        brain_context_block: str = "",
    ) -> TaskLoopResult:
        """Execute a closed-loop surgical prompt -> dispatch -> verify -> hard-stop/retry task."""
        loop_t0 = time.monotonic()
        brain = self._brain_for(project_id)
        task_id = f"chat_{uuid.uuid4().hex[:10]}"

        gates_enabled = self._security_gates_enabled()
        streamlined_two_stage = not gates_enabled

        (
            tool_id,
            cfg_model,
            chat_provider,
            _small_task_provider,
            small_task_model,
            project_settings,
        ) = self._project_worker_config(project_id)
        suites: list[DiscoveredVerifySuite] = (
            []
            if streamlined_two_stage
            else await asyncio.to_thread(_load_verify_suites, brain, repo_root)
        )

        # Zero-Token Pre-Flight Circuit Breaker (fail-fast BEFORE any model call)
        preflight = await asyncio.to_thread(
            run_preflight_check,
            repo_root=repo_root,
            project_id=project_id,
            project_settings=project_settings,
            brain=brain,
            global_rules_path=self._global_rules_path,
            router=self._router,
            suites=suites,
            configured_provider=chat_provider or None,
            configured_model=cfg_model,
            configured_tool_id=tool_id,
            require_repo_writable=True,
            quota_status=quota_status,
            session_factory=self._session_factory,
            task_loop=self,
        )
        if not preflight.ok:
            await self._emit(
                on_stage,
                TaskStageEvent(
                    stage="halted",
                    attempt=1,
                    max_attempts=self._max_attempts,
                    message=preflight.error_message or "[PRE-FLIGHT BLOCKED]",
                    detail={
                        "preflight_blocked": True,
                        "failed_subsystems": [c.subsystem for c in preflight.failed_critical],
                    },
                ),
            )
            raise PreflightBlockedError(preflight)

        brain.scaffold()

        await self._emit(
            on_stage,
            TaskStageEvent(
                stage="discovering",
                attempt=1,
                max_attempts=1 if streamlined_two_stage else self._max_attempts,
                message=(
                    "Discovering target files & RepoMap (0 tokens)..."
                    if streamlined_two_stage
                    else "Discovering target files, RepoMap & verification suites (0 tokens)..."
                ),
            ),
        )
        graph = await asyncio.to_thread(self._graph_for, project_id) if self._graph_for else None

        await self._emit(
            on_stage,
            TaskStageEvent(
                stage="compiling_prompt",
                attempt=1,
                max_attempts=self._max_attempts,
                message="Compiling surgical low-token prompt from Brain & CodeMap...",
            ),
        )
        (
            base_messages,
            zone_a_sha,
            compaction_performed,
            next_compaction,
            target_files,
            est_prompt_tokens,
        ) = await asyncio.to_thread(
            compile_surgical_task_prompt,
            repo_root=repo_root,
            brain=brain,
            user_prompt=user_prompt,
            history=history,
            compaction_state=compaction_state,
            compaction_policy=compaction_policy,
            graph=graph,
            suites=suites,
            global_rules_path=self._global_rules_path,
            streamlined=streamlined_two_stage,
            brain_context_block=brain_context_block,
        )
        if self._semantic_search_fn is not None:
            try:
                sem_hits = await asyncio.wait_for(
                    self._semantic_search_fn(repo_root, brain, user_prompt),
                    timeout=10.0,
                )
                for path in sem_hits:
                    if path not in target_files and (repo_root / path).is_file():
                        target_files.append(path)
                        if len(target_files) >= 10:
                            break
            except Exception as sem_exc:
                logger.debug("Optional semantic search skipped: %s", sem_exc)
        zone_a_tokens = sum(
            estimate_tokens(m.content) for m in base_messages if m.role == "system"
        )
        zone_c_tokens = estimate_tokens(base_messages[-1].content) if base_messages else 0

        is_direct_api = bool(
            chat_provider
            and chat_provider != "antigravity_cli"
            and not chat_provider.endswith("_cli")
            and (tool_id is None or tool_id == "")
        )

        # Direct-API-only projects route safely through HarnessEngine surgical patcher!
        if is_direct_api and self._harness_engine is not None:
            direct_prompt = user_prompt
            direct_t1_in = 0
            direct_t1_out = 0
            direct_t1_cache_r = 0
            direct_t1_cache_w = 0
            direct_t1_savings = 0.0
            if streamlined_two_stage and not _should_skip_prompt_architect_english(user_prompt):
                direct_repomap = (
                    brain.read_text(REPO_MAP_FILE).strip()[:_T1_MAX_REPOMAP_CHARS]
                    if brain.exists(REPO_MAP_FILE)
                    else ""
                )
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="compiling_prompt",
                        attempt=1,
                        max_attempts=1,
                        message="Stage 1 [Prompt Model] generating surgical prompt...",
                        detail={"cascade_stage": "T1", "active_tier": "tier1_architect"},
                    ),
                )
                t1_direct_msgs = _build_streamlined_prompt_architect_messages(
                    user_prompt, target_files, direct_repomap
                )
                t1_direct_resp = await self._router.complete(
                    project_id,
                    "diagnose",
                    t1_direct_msgs,
                    max_tokens=2_000,
                    timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
                    cwd=None,
                    execution_mode="plan",
                    conversation_id=None,
                    mode="update",
                    task_id=task_id,
                )
                direct_t1_in = t1_direct_resp.usage.tokens_in
                direct_t1_out = t1_direct_resp.usage.tokens_out
                direct_t1_cache_r = t1_direct_resp.usage.tokens_cache_read
                direct_t1_cache_w = t1_direct_resp.usage.tokens_cache_write
                direct_t1_savings = t1_direct_resp.cache_savings_usd
                if t1_direct_resp.text.strip():
                    direct_prompt = t1_direct_resp.text.strip()
            verify_cmds = (
                []
                if streamlined_two_stage
                else [
                    StageCommand(stage="stage_1_lint_type", tool="auto", argv=cmd, timeout_s=90.0)
                    for s in suites
                    for cmd in s.lint_cmds[:1]
                ]
            )
            harness_max_att = (
                1
                if (streamlined_two_stage or require_retry_approval or allow_single_approved_retry)
                else self._max_attempts
            )
            change = await self._harness_engine.execute_change(
                ChangeRequest(
                    project_id=project_id,
                    repo_root=repo_root,
                    prompt=direct_prompt,
                    mode="update",
                    task_id=task_id,
                    history=list(history),
                    compaction_state=compaction_state,
                    compaction_policy=compaction_policy,
                    target_files=target_files,
                    acceptance_criteria=_GLOBAL_ENGLISH_200_CHAR_RULE if streamlined_two_stage else "",
                    verify_commands=verify_cmds,
                    max_attempts=harness_max_att,
                ),
                graph=graph,
            )
            total_direct_in = change.tokens.tokens_in + direct_t1_in
            total_direct_out = change.tokens.tokens_out + direct_t1_out
            total_direct_cache_r = change.tokens.tokens_cache_read + direct_t1_cache_r
            total_direct_cache_w = change.tokens.tokens_cache_write + direct_t1_cache_w
            total_direct_savings = round(change.cache_savings_usd + direct_t1_savings, 10)
            direct_cost, direct_billing = _estimate_cost_usd(
                chat_provider,
                cfg_model or "configured",
                total_direct_in,
                total_direct_out,
                total_direct_cache_r,
            )
            direct_ticket: PendingRetryTicket | None = None
            direct_status: Literal[
                "verified_passed",
                "halted_max_attempts",
                "halted_awaiting_retry_approval",
            ] = "verified_passed"
            if not change.accepted:
                if require_retry_approval or allow_single_approved_retry:
                    direct_status = "halted_awaiting_retry_approval"
                    direct_ticket = PendingRetryTicket(
                        ticket_id=f"rt_{uuid.uuid4().hex[:12]}",
                        project_id=project_id,
                        chat_id=chat_id,
                        user_prompt=user_prompt,
                        failed_stage="harness_verify_loop",
                        error_code="VERIFICATION_FAILED",
                        error_output=get_redactor().redact(
                            change.halt_report or change.verification_summary
                        )[:4_000],
                        files_changed=list(change.files_touched),
                        attempt_number=max(1, change.attempts),
                        tokens_in_so_far=change.tokens.tokens_in,
                        tokens_out_so_far=change.tokens.tokens_out,
                        suggested_action="Review verification output and click Retry Once or Abort.",
                    )
                    await asyncio.to_thread(save_retry_ticket, brain, direct_ticket)
                else:
                    direct_status = "halted_max_attempts"

            await asyncio.to_thread(
                record_task_economics,
                brain,
                TaskEconomicsRecord(
                    task_id=task_id,
                    project_id=project_id,
                    status=direct_status,
                    worker_tool="direct_api_harness",
                    provider=chat_provider,
                    model=cfg_model or "configured",
                    model_tier="primary",
                    gear_used="gear1_direct",
                    zone_a_variant="minimal",
                    zone_a_tokens=zone_a_tokens,
                    zone_c_tokens=zone_c_tokens,
                    zone_a_sha256=change.zone_a_sha256 or zone_a_sha,
                    attempts=change.attempts,
                    tier0_autofix_saves=0,
                    tokens_in=change.tokens.tokens_in,
                    tokens_cache_read=change.tokens.tokens_cache_read,
                    tokens_cache_write=change.tokens.tokens_cache_write,
                    tokens_out=change.tokens.tokens_out,
                    cache_hit_ratio=change.cache_hit_ratio,
                    raw_log_tokens=change.raw_log_tokens,
                    sliced_log_tokens=change.sliced_log_tokens,
                    estimated_cost_usd=direct_cost,
                    duration_ms=int((time.monotonic() - loop_t0) * 1000),
                ),
            )
            return TaskLoopResult(
                status=direct_status,
                attempts=change.attempts,
                max_attempts=harness_max_att,
                files_changed=change.files_touched,
                unified_diff=change.unified_diff[:32_000],
                gate_results=[
                    GateCheckSummary(
                        stage="harness_verify_loop",
                        tool="verify_loop",
                        passed=change.accepted,
                        error_excerpt=None if change.accepted else change.verification_summary[:400],
                    )
                ],
                worker_tool="direct_api_harness",
                worker_model=cfg_model or "configured",
                runner_kind="Direct API",
                provider=chat_provider,
                gear_used="gear1_direct",
                tier0_autofix_saves=0,
                estimated_cost_usd=direct_cost,
                cost_billing_mode=direct_billing,
                prompt_tokens_estimated=est_prompt_tokens,
                total_tokens_in=total_direct_in,
                total_tokens_out=total_direct_out,
                total_tokens_cache_read=total_direct_cache_r,
                total_tokens_cache_write=total_direct_cache_w,
                cache_hit_ratio=change.cache_hit_ratio,
                cache_savings_usd=total_direct_savings,
                raw_log_tokens=change.raw_log_tokens,
                sliced_log_tokens=change.sliced_log_tokens,
                zone_a_sha256=change.zone_a_sha256,
                compaction_performed=change.compaction_performed,
                next_compaction_state=change.next_compaction_state,
                assistant_summary=(
                    _enforce_max_reply_chars(change.assistant_summary)
                    if streamlined_two_stage
                    else change.assistant_summary
                ),
                halt_reason=change.halt_report,
                retry_ticket=direct_ticket,
                brain_updated=False,
            )

        pre_snap = await _snapshot_dirty_files(repo_root)
        pre_head = await _git_head_sha(repo_root)
        tok_in = 0
        tok_out = 0
        tok_cache_r = 0
        tok_cache_w = 0
        savings_usd = 0.0
        raw_log_tok = 0
        sliced_log_tok = 0
        last_provider = chat_provider or "antigravity_cli"
        last_model = cfg_model or "unknown"
        last_model_tier: ModelTier = "primary"
        last_active_tier: TierKey = "tier2_coder"
        last_runner_kind = "CLI"
        tiers_used: list[str] = []
        used_fallback = False
        last_reply = ""
        last_diff = ""
        last_changed: list[str] = []
        last_gates: list[GateCheckSummary] = []
        last_fp = ""
        last_fail_gate = ""
        last_fail_slice = ""
        active_conversation_id: str | None = None
        last_fix_msg: LLMMessage | None = None

        has_4tier_cfg = bool(
            "use_global_models" in project_settings
            or "model_tiers" in project_settings
            or (self._data_root is not None and global_model_tiers_path(self._data_root).is_file())
        )
        effective_tiers: ModelTiersProfile | None = None
        if has_4tier_cfg:
            global_prof = load_global_model_tiers(self._data_root)
            _ug, _ov, effective_tiers, _inh = resolve_project_model_tiers(
                project_settings,
                global_profile=global_prof,
            )

        has_small_task_model = bool(
            (small_task_model and small_task_model.strip())
            or effective_tiers is not None
        )
        use_external_cli = bool(
            tool_id
            and tool_id not in ("antigravity", "agy_headless")
            and chat_provider != "codex_cli"
            and self._adapter_registry is not None
            and tool_id in getattr(self._adapter_registry, "_adapters", {})
        )
        effective_tool = (
            tool_id
            if use_external_cli and tool_id
            else (
                chat_provider
                if chat_provider and chat_provider.endswith("_cli")
                else "antigravity_cli"
            )
        )
        current_messages = list(base_messages)
        if prior_error_context or additional_guidance:
            resumed_parts = ["### APPROVED SINGLE RETRY CONTEXT"]
            if prior_error_context:
                redacted_prior = get_redactor().redact(prior_error_context)[:3_000]
                resumed_parts.append(f"Prior Error:\n```\n{redacted_prior}\n```")
            if additional_guidance and additional_guidance.strip():
                resumed_parts.append(f"User Guidance:\n{additional_guidance.strip()[:1_500]}")
            resumed_parts.append("Fix ONLY the failure above without weakening tests or scope.")
            current_messages.append(LLMMessage(role="user", content="\n\n".join(resumed_parts)))

        tier0_autofix_saves = 0
        need_context_count = 0
        stagnation = stagnation_tracker if stagnation_tracker is not None else StagnationTracker()
        prior_err_fp = (
            sha256_hex(prior_error_context.strip()[:400])[:16]
            if prior_error_context and prior_error_context.strip()
            else ""
        )
        effective_max_attempts = (
            1
            if (streamlined_two_stage or allow_single_approved_retry)
            else self._max_attempts
        )

        def _runner_kind(prov: str, ext_cli: bool) -> str:
            if ext_cli or prov in ("antigravity_cli", "antigravity") or prov.endswith("_cli"):
                return "CLI"
            return "Direct API"

        def _effective_gear(runner_kind: str, tier0_saves: int) -> tuple[GearKind, str]:
            if tier0_saves > 0:
                return "tier0_autofix", "tier0"
            if runner_kind == "Direct API":
                return "gear1_direct", "gear1_direct"
            return "gear2_cli", "gear2_cli"

        def _tier_badge_name(tier: TierKey) -> str:
            if tier == "tier1_architect":
                return "T1 Architect"
            if tier == "tier3_reviewer":
                return "T3 Reviewer"
            if tier == "tier4_fast":
                return "T4 Fast-Fix"
            return "T2 Coder"

        def _resolve_tier_slot(tier: TierKey) -> tuple[Purpose, str, str]:
            if effective_tiers is not None:
                slot = effective_tiers.slot_for(tier)
                if tier == "tier1_architect":
                    return "diagnose", slot.provider, slot.model
                if tier == "tier3_reviewer":
                    return "audit", slot.provider, slot.model
                if tier == "tier4_fast":
                    return "preflight", slot.provider, slot.model
                return "chat", slot.provider, slot.model
            base_prov = chat_provider or last_provider
            base_model = cfg_model or last_model
            if tier == "tier1_architect":
                return "diagnose", base_prov, base_model
            if tier == "tier3_reviewer":
                return "audit", base_prov, base_model
            if tier == "tier4_fast":
                if has_small_task_model and small_task_model:
                    return "preflight", _small_task_provider or base_prov, small_task_model
                return "chat", base_prov, base_model
            return "chat", base_prov, base_model

        _, _, _t1_default_model = _resolve_tier_slot("tier1_architect")
        _, _, _t2_default_model = _resolve_tier_slot("tier2_coder")
        _, _, _t3_default_model = _resolve_tier_slot("tier3_reviewer")
        _, _, _t4_default_model = _resolve_tier_slot("tier4_fast")
        stage_records: dict[Literal["T1", "T2", "T3", "T4"], StageTelemetry] = {
            "T1": StageTelemetry(stage="T1", model=_t1_default_model, action="skipped"),
            "T2": StageTelemetry(stage="T2", model=_t2_default_model, action="skipped"),
            "T3": StageTelemetry(stage="T3", model=_t3_default_model, action="skipped"),
            "T4": StageTelemetry(stage="T4", model=_t4_default_model, action="skipped"),
        }

        def _record_stage(
            stage_key: Literal["T1", "T2", "T3", "T4"],
            *,
            model: str,
            action: str,
            tokens_in: int = 0,
            tokens_out: int = 0,
            tokens_cache_read: int = 0,
            duration_ms: int = 0,
            files_changed_count: int = 0,
        ) -> None:
            prev = stage_records[stage_key]
            stage_records[stage_key] = StageTelemetry(
                stage=stage_key,
                model=model or prev.model,
                action=action,
                files_changed_count=files_changed_count,
                tokens_in=prev.tokens_in + max(0, tokens_in),
                tokens_out=prev.tokens_out + max(0, tokens_out),
                tokens_cache_read=prev.tokens_cache_read + max(0, tokens_cache_read),
                duration_ms=prev.duration_ms + max(0, duration_ms),
            )

        def _ordered_stage_telemetry() -> list[StageTelemetry]:
            return [
                stage_records["T1"],
                stage_records["T2"],
                stage_records["T3"],
                stage_records["T4"],
            ]

        def _stacked_summary(*, gates_passed: bool) -> str:
            return format_stacked_stage_summary(
                _ordered_stage_telemetry(),
                gates_passed=gates_passed,
            )

        zone_a_system_text = next(
            (m.content for m in base_messages if m.role == "system"),
            None,
        )
        repomap_excerpt = (
            brain.read_text(REPO_MAP_FILE).strip()[:_T1_MAX_REPOMAP_CHARS]
            if brain.exists(REPO_MAP_FILE)
            else ""
        )
        t1_completed = False

        for attempt in range(1, effective_max_attempts + 1):
            gear_decision = select_execution_gear(
                prompt=user_prompt,
                target_files=target_files,
                attempt=attempt,
                failed_gate=last_fail_gate or None,
                has_direct_api=(self._harness_engine is not None and not use_external_cli),
                user_forced_cli=use_external_cli,
                has_small_task_model=has_small_task_model,
            )
            cascade_plan = select_cascade_plan(
                prompt=user_prompt,
                target_files=target_files,
                attempt=attempt,
                failed_gate=last_fail_gate or None,
                has_prior_error=bool(prior_error_context),
            )
            last_model_tier = gear_decision.model_tier

            # Stage 1 — Prompt / Architect Model (0-token pass-through if already detailed English)
            if streamlined_two_stage and not t1_completed:
                t1_purpose, t1_provider, t1_model = _resolve_tier_slot("tier1_architect")
                if _should_skip_prompt_architect_english(user_prompt):
                    _record_stage(
                        "T1",
                        model=t1_model,
                        action="pass_through_local",
                        tokens_in=0,
                        tokens_out=0,
                        tokens_cache_read=0,
                        duration_ms=0,
                    )
                    t1_completed = True
                else:
                    if "tier1_architect" not in tiers_used:
                        tiers_used.append("tier1_architect")
                    await self._emit(
                        on_stage,
                        TaskStageEvent(
                            stage="compiling_prompt",
                            attempt=1,
                            max_attempts=1,
                            message=f"Stage 1 [Prompt Model: {t1_model}] generating surgical prompt...",
                            detail={
                                "cascade_stage": "T1",
                                "active_tier": "tier1_architect",
                                "active_provider": t1_provider,
                                "active_model": t1_model,
                                "selected_model": t1_model,
                                "runner_kind": _runner_kind(t1_provider, False),
                            },
                        ),
                    )
                    t1_msgs = _build_streamlined_prompt_architect_messages(
                        user_prompt, target_files, repomap_excerpt
                    )
                    t1_t0 = time.monotonic()
                    t1_resp = await self._router.complete(
                        project_id,
                        t1_purpose,
                        t1_msgs,
                        max_tokens=2_000,
                        timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
                        cwd=None,
                        execution_mode="plan",
                        conversation_id=None,
                        mode="update",
                        task_id=task_id,
                    )
                    t1_ms = int((time.monotonic() - t1_t0) * 1000)
                    tok_in += t1_resp.usage.tokens_in
                    tok_out += t1_resp.usage.tokens_out
                    tok_cache_r += t1_resp.usage.tokens_cache_read
                    tok_cache_w += t1_resp.usage.tokens_cache_write
                    savings_usd = round(savings_usd + t1_resp.cache_savings_usd, 10)
                    _record_stage(
                        "T1",
                        model=t1_resp.model or t1_model,
                        action="refined_plan",
                        tokens_in=t1_resp.usage.tokens_in,
                        tokens_out=t1_resp.usage.tokens_out,
                        tokens_cache_read=t1_resp.usage.tokens_cache_read,
                        duration_ms=t1_ms,
                    )
                    t1_completed = True
                    generated_prompt = t1_resp.text.strip()
                    if generated_prompt and current_messages:
                        tail_msg = current_messages[-1]
                        current_messages[-1] = LLMMessage(
                            role=tail_msg.role,
                            content=_replace_task_block_in_tail(tail_msg.content, generated_prompt),
                            cache_control=tail_msg.cache_control,
                        )
            elif (
                not streamlined_two_stage
                and cascade_plan.run_t1
                and not use_external_cli
                and not t1_completed
            ):
                t1_purpose, t1_provider, t1_model = _resolve_tier_slot("tier1_architect")
                if is_prompt_already_structured(user_prompt):
                    _record_stage(
                        "T1",
                        model=t1_model,
                        action="pass_through_local",
                        tokens_in=0,
                        tokens_out=0,
                        tokens_cache_read=0,
                        duration_ms=0,
                    )
                    t1_completed = True
                else:
                    if "tier1_architect" not in tiers_used:
                        tiers_used.append("tier1_architect")
                    await self._emit(
                        on_stage,
                        TaskStageEvent(
                            stage="compiling_prompt",
                            attempt=attempt,
                            max_attempts=effective_max_attempts,
                            message=f"Stage 1 [T1 Architect: {t1_model}] optimizing prompt (read-only)...",
                            detail={
                                "cascade_stage": "T1",
                                "active_tier": "tier1_architect",
                                "active_provider": t1_provider,
                                "active_model": t1_model,
                                "selected_model": t1_model,
                                "runner_kind": _runner_kind(t1_provider, False),
                            },
                        ),
                    )
                    t1_msgs = _build_t1_optimizer_messages(user_prompt, target_files, repomap_excerpt)
                    t1_t0 = time.monotonic()
                    t1_resp = await self._router.complete(
                        project_id,
                        t1_purpose,
                        t1_msgs,
                        max_tokens=_T1_MAX_TOKENS,
                        timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
                        cwd=None,
                        execution_mode="plan",
                        conversation_id=None,
                        mode="update",
                        task_id=task_id,
                    )
                    t1_ms = int((time.monotonic() - t1_t0) * 1000)
                    t1_action, t1_brief = parse_t1_output(t1_resp.text)
                    tok_in += t1_resp.usage.tokens_in
                    tok_out += t1_resp.usage.tokens_out
                    tok_cache_r += t1_resp.usage.tokens_cache_read
                    tok_cache_w += t1_resp.usage.tokens_cache_write
                    savings_usd = round(savings_usd + t1_resp.cache_savings_usd, 10)
                    _record_stage(
                        "T1",
                        model=t1_resp.model or t1_model,
                        action=t1_action,
                        tokens_in=t1_resp.usage.tokens_in,
                        tokens_out=t1_resp.usage.tokens_out,
                        tokens_cache_read=t1_resp.usage.tokens_cache_read,
                        duration_ms=t1_ms,
                    )
                    t1_completed = True
                    if t1_action == "refined_plan" and t1_brief and current_messages:
                        tail_msg = current_messages[-1]
                        current_messages[-1] = LLMMessage(
                            role=tail_msg.role,
                            content=f"{tail_msg.content}\n\n### T1 Architect Brief\n{t1_brief}",
                            cache_control=tail_msg.cache_control,
                        )

            # Stage 2 — T2 Standard Coder (streamlined 2-stage mode never downgrades to T4)
            stage2_tier: TierKey = "tier2_coder" if streamlined_two_stage else cascade_plan.coder_tier
            last_active_tier = stage2_tier
            if stage2_tier not in tiers_used:
                tiers_used.append(stage2_tier)
            selected_purpose, active_provider, selected_model_label = _resolve_tier_slot(stage2_tier)
            if streamlined_two_stage:
                selected_purpose = "chat"
                if chat_provider:
                    active_provider = chat_provider
                if cfg_model:
                    selected_model_label = cfg_model

            last_runner_kind = _runner_kind(active_provider, use_external_cli)
            tier_label = _tier_badge_name(last_active_tier)
            await self._emit(
                on_stage,
                TaskStageEvent(
                    stage="dispatching_worker" if attempt == 1 else "retrying_fix",
                    attempt=attempt,
                    max_attempts=self._max_attempts,
                    message=(
                        f"Dispatching [{tier_label}: {selected_model_label}] "
                        f"({est_prompt_tokens} tok, {len(target_files)} targets) to {effective_tool}..."
                        if attempt == 1
                        else (
                            f"Auto-retrying Attempt {attempt}/{self._max_attempts} "
                            f"[{tier_label}: {selected_model_label}] with sliced error feedback..."
                        )
                    ),
                    detail={
                        "cascade_stage": "T2",
                        "target_files": target_files,
                        "prompt_tokens": est_prompt_tokens,
                        "gear": gear_decision.gear,
                        "model_tier": gear_decision.model_tier,
                        "active_tier": last_active_tier,
                        "active_provider": active_provider,
                        "active_model": selected_model_label,
                        "runner_kind": last_runner_kind,
                        "selected_model": selected_model_label,
                        "reasoning_effort": gear_decision.reasoning_effort,
                        "max_turns": gear_decision.max_turns,
                        "warm_session": bool(attempt > 1 and active_conversation_id),
                    },
                ),
            )

            t2_t0 = time.monotonic()
            t2_in = 0
            t2_out = 0
            t2_cache_r = 0

            try:
                if use_external_cli and tool_id is not None:
                    sys_msgs = [m.content for m in current_messages if m.role == "system"]
                    non_sys = [m for m in current_messages if m.role != "system"]
                    if sys_msgs:
                        await asyncio.to_thread(
                            sync_native_cli_memory,
                            repo_root,
                            tool_id=tool_id,
                            zone_a_text="\n\n".join(sys_msgs),
                        )
                        flat_prompt = "\n\n".join(f"[{m.role.upper()}]\n{m.content}" for m in non_sys)
                    else:
                        flat_prompt = "\n\n".join(
                            f"[{m.role.upper()}]\n{m.content}" for m in current_messages
                        )
                    ext_model = (
                        cfg_model
                        if streamlined_two_stage
                        else (
                            small_task_model
                            if gear_decision.model_tier == "small_fast" and small_task_model
                            else cfg_model
                        )
                    )
                    last_model = ext_model or last_model
                    last_reply = await self._dispatch_external_cli(
                        project_id=project_id,
                        repo_root=repo_root,
                        tool_id=tool_id,
                        model_id=ext_model,
                        prompt_text=flat_prompt,
                        attempt=attempt,
                    )
                else:
                    use_warm_session = bool(attempt > 1 and active_conversation_id and last_fix_msg)
                    dispatch_messages = (
                        [last_fix_msg] if (use_warm_session and last_fix_msg) else current_messages
                    )
                    try:
                        resp = await self._router.complete(
                            project_id,
                            selected_purpose,
                            dispatch_messages,
                            max_tokens=4_000,
                            timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
                            cwd=repo_root,
                            execution_mode="accept-edits",
                            conversation_id=active_conversation_id if use_warm_session else None,
                            mode="update",
                            task_id=task_id,
                        )
                    except Exception as exc:
                        if use_warm_session and _is_expired_conversation_error(exc):
                            logger.info(
                                "Warm conversation_id %s rejected by CLI; retrying once with fresh session.",
                                active_conversation_id,
                            )
                            active_conversation_id = None
                            resp = await self._router.complete(
                                project_id,
                                selected_purpose,
                                current_messages,
                                max_tokens=4_000,
                                timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
                                cwd=repo_root,
                                execution_mode="accept-edits",
                                conversation_id=None,
                                mode="update",
                                task_id=task_id,
                            )
                        else:
                            raise
                    if resp.raw_id and resp.raw_id.strip():
                        active_conversation_id = resp.raw_id.strip()
                    last_reply = resp.text
                    last_provider = resp.provider
                    last_model = resp.model
                    last_runner_kind = _runner_kind(last_provider, False)
                    used_fallback = False
                    tok_in += resp.usage.tokens_in
                    tok_out += resp.usage.tokens_out
                    tok_cache_r += resp.usage.tokens_cache_read
                    tok_cache_w += resp.usage.tokens_cache_write
                    t2_in = resp.usage.tokens_in
                    t2_out = resp.usage.tokens_out
                    t2_cache_r = resp.usage.tokens_cache_read
                    savings_usd = round(savings_usd + resp.cache_savings_usd, 10)
            except asyncio.CancelledError:
                raise
            except Exception as worker_exc:
                if not require_retry_approval and not allow_single_approved_retry:
                    raise
                err_code = str(getattr(worker_exc, "code", "") or type(worker_exc).__name__)
                err_text = get_redactor().redact(str(worker_exc))[:4_000]
                worker_ticket = PendingRetryTicket(
                    ticket_id=f"rt_{uuid.uuid4().hex[:12]}",
                    project_id=project_id,
                    chat_id=chat_id,
                    user_prompt=user_prompt,
                    failed_stage="worker_dispatch",
                    error_code=err_code,
                    error_output=err_text,
                    files_changed=list(last_changed),
                    attempt_number=attempt,
                    tokens_in_so_far=tok_in,
                    tokens_out_so_far=tok_out,
                    suggested_action="Inspect worker/CLI error and click Retry Once or Abort.",
                )
                await asyncio.to_thread(save_retry_ticket, brain, worker_ticket)
                econ_gear, res_gear = _effective_gear(last_runner_kind, tier0_autofix_saves)
                est_cost, bill_mode = _estimate_cost_usd(
                    last_provider, last_model, tok_in, tok_out, tok_cache_r
                )
                total_in_all = tok_in + tok_cache_r + tok_cache_w
                cache_ratio = (tok_cache_r / total_in_all) if total_in_all > 0 else 0.0
                await asyncio.to_thread(
                    record_task_economics,
                    brain,
                    TaskEconomicsRecord(
                        task_id=task_id,
                        project_id=project_id,
                        status="halted_awaiting_retry_approval",
                        worker_tool=effective_tool,
                        provider=last_provider,
                        model=last_model,
                        model_tier=last_model_tier,
                        gear_used=econ_gear,
                        zone_a_variant="minimal",
                        zone_a_tokens=zone_a_tokens,
                        zone_c_tokens=zone_c_tokens,
                        zone_a_sha256=zone_a_sha,
                        attempts=attempt,
                        tier0_autofix_saves=tier0_autofix_saves,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=raw_log_tok,
                        sliced_log_tokens=sliced_log_tok,
                        estimated_cost_usd=est_cost,
                        duration_ms=int((time.monotonic() - loop_t0) * 1000),
                    ),
                )
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="halted",
                        attempt=attempt,
                        max_attempts=effective_max_attempts,
                        message=f"Halted awaiting retry approval ({err_code}). 0 extra tokens spent.",
                        detail={"ticket_id": worker_ticket.ticket_id, "error_code": err_code},
                    ),
                )
                return TaskLoopResult(
                    status="halted_awaiting_retry_approval",
                    attempts=attempt,
                    max_attempts=effective_max_attempts,
                    files_changed=last_changed,
                    unified_diff=last_diff[:32_000],
                    gate_results=[
                        GateCheckSummary(
                            stage="worker_dispatch",
                            tool=effective_tool,
                            passed=False,
                            error_excerpt=err_text[:500],
                        )
                    ],
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    model_tier=last_model_tier,
                    active_tier=last_active_tier,
                    tiers_used=list(tiers_used),
                    stage_telemetry=_ordered_stage_telemetry(),
                    runner_kind=last_runner_kind,
                    provider=last_provider,
                    used_fallback=used_fallback,
                    gear_used=res_gear,
                    tier0_autofix_saves=tier0_autofix_saves,
                    need_context_count=need_context_count,
                    estimated_cost_usd=est_cost,
                    cost_billing_mode=bill_mode,
                    prompt_tokens_estimated=est_prompt_tokens,
                    total_tokens_in=tok_in,
                    total_tokens_out=tok_out,
                    total_tokens_cache_read=tok_cache_r,
                    total_tokens_cache_write=tok_cache_w,
                    cache_hit_ratio=cache_ratio,
                    cache_savings_usd=savings_usd,
                    raw_log_tokens=raw_log_tok,
                    sliced_log_tokens=sliced_log_tok,
                    zone_a_sha256=zone_a_sha,
                    compaction_performed=compaction_performed,
                    next_compaction_state=next_compaction,
                    assistant_summary=last_reply,
                    halt_reason=f"Worker error ({err_code}): {err_text[:1200]}",
                    retry_ticket=worker_ticket,
                    brain_updated=False,
                )

            # Parse worker NEED_CONTEXT / REQUEST_SCOPE signals
            need_ctx_target = parse_need_context_request(last_reply)
            scope_reqs = parse_scope_requests(last_reply)
            if need_ctx_target or scope_reqs:
                if need_ctx_target:
                    need_context_count += 1
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="verifying",
                        attempt=attempt,
                        max_attempts=effective_max_attempts,
                        message="Worker emitted context/scope request signal.",
                        detail={
                            "need_context": need_ctx_target,
                            "scope_requests": scope_reqs,
                        },
                    ),
                )

            if not streamlined_two_stage:
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="verifying",
                        attempt=attempt,
                        max_attempts=self._max_attempts,
                        message="Independently verifying git diff, syntax/stubs, lint, and targeted tests...",
                    ),
                )

            post_snap = await _snapshot_dirty_files(repo_root)
            modified_or_added = [
                path for path, sig in post_snap.items() if pre_snap.get(path) != sig
            ]
            deleted_files = [path for path in pre_snap if path not in post_snap]
            structural_change = bool(
                (set(post_snap) - set(pre_snap)) or deleted_files
            )
            uncommitted_changed = sorted(set(modified_or_added) | set(deleted_files))
            committed_changed = await _git_committed_files_since(repo_root, pre_head)
            reverted_out_of_scope: list[str] = []
            if allowed_scope and uncommitted_changed:
                uncommitted_changed, reverted_out_of_scope = await enforce_diff_scope_allowlist(
                    repo_root,
                    uncommitted_changed,
                    allowed_scope,
                )
            last_changed = sorted(set(uncommitted_changed) | set(committed_changed))
            diff_base = pre_head if committed_changed else None
            last_diff = (
                await _git_diff_text(repo_root, paths=last_changed, base_rev=diff_base)
                if last_changed
                else ""
            )
            t2_ms = int((time.monotonic() - t2_t0) * 1000)
            _record_stage(
                "T2",
                model=last_model,
                action="implemented",
                files_changed_count=len(last_changed),
                tokens_in=t2_in,
                tokens_out=t2_out,
                tokens_cache_read=t2_cache_r,
                duration_ms=t2_ms,
            )

            if streamlined_two_stage:
                brain_updated = False
                if last_changed:
                    repomap_missing = (
                        not brain.exists(REPO_MAP_FILE)
                        or not brain.read_text(REPO_MAP_FILE).strip()
                    )
                    brain_updated = await self._update_brain_after_pass(
                        project_id=project_id,
                        repo_root=repo_root,
                        brain=brain,
                        user_prompt=user_prompt,
                        changed_files=last_changed,
                        attempts=1,
                        prev_fp="",
                        prev_gate="",
                        prev_err="",
                        refresh_repomap=(repomap_missing or structural_change),
                    )
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="completed",
                        attempt=1,
                        max_attempts=1,
                        message="Completed (Prompt Model -> Coding Model).",
                    ),
                )
                total_in_all = tok_in + tok_cache_r + tok_cache_w
                cache_ratio = (tok_cache_r / total_in_all) if total_in_all > 0 else 0.0
                econ_gear, res_gear = _effective_gear(last_runner_kind, 0)
                est_cost, bill_mode = _estimate_cost_usd(
                    last_provider, last_model, tok_in, tok_out, tok_cache_r
                )
                await asyncio.to_thread(
                    record_task_economics,
                    brain,
                    TaskEconomicsRecord(
                        task_id=task_id,
                        project_id=project_id,
                        status="verified_passed",
                        worker_tool=effective_tool,
                        provider=last_provider,
                        model=last_model,
                        model_tier="primary",
                        gear_used=econ_gear,
                        zone_a_variant="minimal",
                        zone_a_tokens=zone_a_tokens,
                        zone_c_tokens=zone_c_tokens,
                        zone_a_sha256=zone_a_sha,
                        attempts=1,
                        tier0_autofix_saves=0,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=0,
                        sliced_log_tokens=0,
                        estimated_cost_usd=est_cost,
                        duration_ms=int((time.monotonic() - loop_t0) * 1000),
                    ),
                )
                return TaskLoopResult(
                    status="verified_passed",
                    attempts=1,
                    max_attempts=1,
                    files_changed=last_changed,
                    unified_diff=last_diff[:32_000],
                    gate_results=[],
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    model_tier="primary",
                    active_tier="tier2_coder",
                    tiers_used=list(tiers_used),
                    stage_telemetry=_ordered_stage_telemetry(),
                    runner_kind=last_runner_kind,
                    provider=last_provider,
                    used_fallback=used_fallback,
                    gear_used=res_gear,
                    tier0_autofix_saves=0,
                    need_context_count=need_context_count,
                    estimated_cost_usd=est_cost,
                    cost_billing_mode=bill_mode,
                    prompt_tokens_estimated=est_prompt_tokens,
                    total_tokens_in=tok_in,
                    total_tokens_out=tok_out,
                    total_tokens_cache_read=tok_cache_r,
                    total_tokens_cache_write=tok_cache_w,
                    cache_hit_ratio=cache_ratio,
                    cache_savings_usd=savings_usd,
                    raw_log_tokens=0,
                    sliced_log_tokens=0,
                    zone_a_sha256=zone_a_sha,
                    compaction_performed=compaction_performed,
                    next_compaction_state=next_compaction,
                    assistant_summary=_enforce_max_reply_chars(
                        last_reply.strip() or _stacked_summary(gates_passed=True)
                    ),
                    brain_updated=brain_updated,
                )

            if not last_changed and not reverted_out_of_scope:
                # Worker answered without editing files — treat as completed Q&A/reply
                total_in_all = tok_in + tok_cache_r + tok_cache_w
                cache_ratio = (tok_cache_r / total_in_all) if total_in_all > 0 else 0.0
                econ_gear, res_gear = _effective_gear(last_runner_kind, tier0_autofix_saves)
                est_cost, bill_mode = _estimate_cost_usd(
                    last_provider, last_model, tok_in, tok_out, tok_cache_r
                )
                await asyncio.to_thread(
                    record_task_economics,
                    brain,
                    TaskEconomicsRecord(
                        task_id=task_id,
                        project_id=project_id,
                        status="verified_passed",
                        worker_tool=effective_tool,
                        provider=last_provider,
                        model=last_model,
                        model_tier=last_model_tier,
                        gear_used=econ_gear,
                        zone_a_variant="minimal",
                        zone_a_tokens=zone_a_tokens,
                        zone_c_tokens=zone_c_tokens,
                        zone_a_sha256=zone_a_sha,
                        attempts=attempt,
                        tier0_autofix_saves=tier0_autofix_saves,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=raw_log_tok,
                        sliced_log_tokens=sliced_log_tok,
                        estimated_cost_usd=est_cost,
                        duration_ms=int((time.monotonic() - loop_t0) * 1000),
                    ),
                )
                return TaskLoopResult(
                    status="verified_passed",
                    attempts=attempt,
                    max_attempts=effective_max_attempts,
                    files_changed=[],
                    unified_diff="",
                    gate_results=[GateCheckSummary(stage="diff_check", tool="git", passed=True)],
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    model_tier=last_model_tier,
                    active_tier=last_active_tier,
                    tiers_used=list(tiers_used),
                    stage_telemetry=_ordered_stage_telemetry(),
                    runner_kind=last_runner_kind,
                    provider=last_provider,
                    used_fallback=used_fallback,
                    gear_used=res_gear,
                    tier0_autofix_saves=tier0_autofix_saves,
                    need_context_count=need_context_count,
                    estimated_cost_usd=est_cost,
                    cost_billing_mode=bill_mode,
                    prompt_tokens_estimated=est_prompt_tokens,
                    total_tokens_in=tok_in,
                    total_tokens_out=tok_out,
                    total_tokens_cache_read=tok_cache_r,
                    total_tokens_cache_write=tok_cache_w,
                    cache_hit_ratio=(tok_cache_r / total_in_all) if total_in_all > 0 else 0.0,
                    cache_savings_usd=savings_usd,
                    zone_a_sha256=zone_a_sha,
                    compaction_performed=compaction_performed,
                    next_compaction_state=next_compaction,
                    assistant_summary=last_reply,
                    brain_updated=False,
                )

            if reverted_out_of_scope:
                scope_msg = f"Out-of-scope edits reverted: {', '.join(reverted_out_of_scope)}"
                ok = False
                gate_results = [
                    GateCheckSummary(
                        stage="scope_allowlist",
                        tool="scope_guard",
                        passed=False,
                        error_excerpt=scope_msg[:500],
                    )
                ]
                fail_gate = "scope_allowlist"
                fail_slice = scope_msg
                r_tok = estimate_tokens(scope_msg)
                s_tok = r_tok
                anti_hit = True
            else:
                ok, gate_results, fail_gate, fail_slice, r_tok, s_tok, anti_hit = (
                    await verify_workspace_changes(
                        repo_root=repo_root,
                        changed_files=last_changed,
                        unified_diff=last_diff,
                        suites=suites,
                        protected_paths=self._protected_paths,
                        boundary_rules=boundary_rules,
                    )
                )
                # V3.22: 0-token deterministic graduated linter rules enforcement
                if ok and last_changed:
                    grad_violations = await asyncio.to_thread(
                        evaluate_graduated_rules, brain, repo_root, last_changed
                    )
                    if grad_violations:
                        grad_msg = "\n".join(grad_violations[:10])
                        ok = False
                        fail_gate = "stage_1_lint:graduated_rules"
                        fail_slice = grad_msg
                        gate_results.append(
                            GateCheckSummary(
                                stage="stage_1_lint",
                                tool="graduated_rules",
                                passed=False,
                                error_excerpt=grad_msg[:500],
                            )
                        )
            if not ok and not anti_hit and fail_gate.startswith("stage_1_lint"):
                tier0 = await run_tier0_autofix(repo_root, last_changed, suites)
                if tier0.applied:
                    last_diff = await _git_diff_text(
                        repo_root, paths=last_changed, base_rev=diff_base
                    )
                    ok, gate_results, fail_gate, fail_slice, r2, s2, anti_hit = (
                        await verify_workspace_changes(
                            repo_root=repo_root,
                            changed_files=last_changed,
                            unified_diff=last_diff,
                            suites=suites,
                            protected_paths=self._protected_paths,
                            boundary_rules=boundary_rules,
                        )
                    )
                    r_tok += r2
                    s_tok += s2
                    if ok:
                        tier0_autofix_saves += 1
            last_gates = gate_results
            raw_log_tok += r_tok
            sliced_log_tok += s_tok

            async def _run_t4_localized_fix(
                failure_kind: str,
                error_or_bullets: str,
                *,
                attempt_num: int = attempt,
                base_diff_ref: str | None = diff_base,
            ) -> tuple[bool, list[GateCheckSummary], str, str, int, int, bool]:
                nonlocal tok_in, tok_out, tok_cache_r, tok_cache_w, savings_usd
                nonlocal last_changed, last_diff, last_provider, last_model
                nonlocal last_active_tier, last_runner_kind
                t4_purpose, t4_provider, t4_model = _resolve_tier_slot("tier4_fast")
                if "tier4_fast" not in tiers_used:
                    tiers_used.append("tier4_fast")
                last_active_tier = "tier4_fast"
                last_runner_kind = _runner_kind(t4_provider, False)
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="retrying_fix",
                        attempt=attempt_num,
                        max_attempts=effective_max_attempts,
                        message=f"Stage 4 [T4 Fast-Fix: {t4_model}] applying localized fix...",
                        detail={
                            "cascade_stage": "T4",
                            "active_tier": "tier4_fast",
                            "active_provider": t4_provider,
                            "active_model": t4_model,
                            "selected_model": t4_model,
                            "runner_kind": last_runner_kind,
                            "failure_kind": failure_kind,
                        },
                    ),
                )
                t4_msgs = _build_t4_localized_fix_messages(
                    zone_a_system_text,
                    target_files=last_changed or target_files,
                    failure_kind=failure_kind,
                    error_or_bullets=get_redactor().redact(error_or_bullets),
                )
                t4_t0 = time.monotonic()
                t4_resp = await self._router.complete(
                    project_id,
                    t4_purpose,
                    t4_msgs,
                    max_tokens=_T4_MAX_TOKENS,
                    timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
                    cwd=repo_root,
                    execution_mode="accept-edits",
                    conversation_id=None,
                    mode="update",
                    task_id=task_id,
                )
                t4_ms = int((time.monotonic() - t4_t0) * 1000)
                tok_in += t4_resp.usage.tokens_in
                tok_out += t4_resp.usage.tokens_out
                tok_cache_r += t4_resp.usage.tokens_cache_read
                tok_cache_w += t4_resp.usage.tokens_cache_write
                savings_usd = round(savings_usd + t4_resp.cache_savings_usd, 10)
                last_provider = t4_resp.provider or t4_provider
                last_model = t4_resp.model or t4_model
                _record_stage(
                    "T4",
                    model=last_model,
                    action="fixed",
                    tokens_in=t4_resp.usage.tokens_in,
                    tokens_out=t4_resp.usage.tokens_out,
                    tokens_cache_read=t4_resp.usage.tokens_cache_read,
                    duration_ms=t4_ms,
                )
                fix_snap = await _snapshot_dirty_files(repo_root)
                fix_uncommitted = sorted(
                    path for path, sig in fix_snap.items() if pre_snap.get(path) != sig
                )
                fix_committed = await _git_committed_files_since(repo_root, pre_head)
                if allowed_scope and fix_uncommitted:
                    fix_uncommitted, _ = await enforce_diff_scope_allowlist(
                        repo_root,
                        fix_uncommitted,
                        allowed_scope,
                    )
                fix_changed = sorted(set(fix_uncommitted) | set(fix_committed))
                fix_diff_base = pre_head if fix_committed else base_diff_ref
                if fix_changed:
                    last_changed = fix_changed
                last_diff = (
                    await _git_diff_text(
                        repo_root, paths=last_changed, base_rev=fix_diff_base
                    )
                    if last_changed
                    else ""
                )
                return await verify_workspace_changes(
                    repo_root=repo_root,
                    changed_files=last_changed,
                    unified_diff=last_diff,
                    suites=suites,
                    protected_paths=self._protected_paths,
                    boundary_rules=boundary_rules,
                )

            # Stage 4 (pre-review localized gate fix): lint/type/syntax failures after T2
            if (
                not ok
                and not anti_hit
                and not use_external_cli
                and stage2_tier != "tier4_fast"
                and fail_gate.startswith(("stage_0_syntax_stubs", "stage_1_lint", "stage_1_type"))
            ):
                ok, gate_results, fail_gate, fail_slice, r3, s3, anti_hit = (
                    await _run_t4_localized_fix(fail_gate, fail_slice)
                )
                last_gates = gate_results
                raw_log_tok += r3
                sliced_log_tok += s3

            # Stage 3 — T3 Reviewer & Diff Audit (read-only plan mode, isolated cwd, compact diff)
            if (
                ok
                and cascade_plan.run_t3
                and not use_external_cli
                and bool(last_diff.strip())
                and _should_run_t3_review(last_changed, last_diff)
            ):
                t3_purpose, t3_provider, t3_model = _resolve_tier_slot("tier3_reviewer")
                if "tier3_reviewer" not in tiers_used:
                    tiers_used.append("tier3_reviewer")
                t3_runner = _runner_kind(t3_provider, False)
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="verifying",
                        attempt=attempt,
                        max_attempts=effective_max_attempts,
                        message=f"Stage 3 [T3 Reviewer: {t3_model}] auditing bounded git diff...",
                        detail={
                            "cascade_stage": "T3",
                            "active_tier": "tier3_reviewer",
                            "active_provider": t3_provider,
                            "active_model": t3_model,
                            "runner_kind": t3_runner,
                            "model_tier": "primary",
                            "selected_model": t3_model,
                        },
                    ),
                )
                post_t4_committed = await _git_committed_files_since(repo_root, pre_head)
                t3_base = pre_head if (committed_changed or post_t4_committed) else None
                compact_diff = await _git_diff_compact(
                    repo_root, paths=last_changed, base_rev=t3_base
                )
                t3_diff = compact_diff if compact_diff.strip() else last_diff
                t3_msgs = _build_t3_review_messages(user_prompt, t3_diff, last_gates)
                t3_t0 = time.monotonic()
                t3_resp = await self._router.complete(
                    project_id,
                    t3_purpose,
                    t3_msgs,
                    max_tokens=_T3_MAX_TOKENS,
                    timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
                    cwd=None,
                    execution_mode="plan",
                    conversation_id=None,
                    mode="update",
                    task_id=task_id,
                )
                t3_ms = int((time.monotonic() - t3_t0) * 1000)
                t3_action, t3_bullets = parse_t3_verdict(t3_resp.text)
                t3_used_model = t3_resp.model or t3_model
                tok_in += t3_resp.usage.tokens_in
                tok_out += t3_resp.usage.tokens_out
                tok_cache_r += t3_resp.usage.tokens_cache_read
                tok_cache_w += t3_resp.usage.tokens_cache_write
                savings_usd = round(savings_usd + t3_resp.cache_savings_usd, 10)
                _record_stage(
                    "T3",
                    model=t3_used_model,
                    action=t3_action,
                    tokens_in=t3_resp.usage.tokens_in,
                    tokens_out=t3_resp.usage.tokens_out,
                    tokens_cache_read=t3_resp.usage.tokens_cache_read,
                    duration_ms=t3_ms,
                )
                last_gates.append(
                    GateCheckSummary(
                        stage="stage_3_review",
                        tool=f"review:{t3_used_model}",
                        passed=(t3_action == "approve"),
                        duration_ms=t3_ms,
                        error_excerpt=(
                            None
                            if t3_action == "approve"
                            else "; ".join(t3_bullets)[:400]
                        ),
                    )
                )
                if t3_action == "revise":
                    review_slice = (
                        "\n".join(f"- {b}" for b in t3_bullets)
                        if t3_bullets
                        else "- Reviewer requested revision."
                    )
                    if is_architectural_revision(t3_bullets, last_changed):
                        ok = False
                        fail_gate = "stage_3_review"
                        fail_slice = review_slice
                    else:
                        # Stage 4 — T4 Fast Fixer for localized T3 REVISE bullets
                        ok, gate_results, fail_gate, fail_slice, r4, s4, anti_hit = (
                            await _run_t4_localized_fix("stage_3_review", review_slice)
                        )
                        last_gates = gate_results
                        raw_log_tok += r4
                        sliced_log_tok += s4

            if ok:
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="updating_brain",
                        attempt=attempt,
                        max_attempts=self._max_attempts,
                        message="Verification passed! Refreshing CodeMap, RepoMap, and Brain memory...",
                    ),
                )
                brain_updated = await self._update_brain_after_pass(
                    project_id=project_id,
                    repo_root=repo_root,
                    brain=brain,
                    user_prompt=user_prompt,
                    changed_files=last_changed,
                    attempts=attempt,
                    prev_fp=last_fp,
                    prev_gate=last_fail_gate,
                    prev_err=last_fail_slice,
                )
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="completed",
                        attempt=attempt,
                        max_attempts=self._max_attempts,
                        message=f"Verified & completed in {attempt}/{self._max_attempts} attempt(s).",
                    ),
                )
                total_in_all = tok_in + tok_cache_r + tok_cache_w
                cache_ratio = (tok_cache_r / total_in_all) if total_in_all > 0 else 0.0
                econ_gear, res_gear = _effective_gear(last_runner_kind, tier0_autofix_saves)
                est_cost, bill_mode = _estimate_cost_usd(
                    last_provider, last_model, tok_in, tok_out, tok_cache_r
                )
                await asyncio.to_thread(
                    record_task_economics,
                    brain,
                    TaskEconomicsRecord(
                        task_id=task_id,
                        project_id=project_id,
                        status="verified_passed",
                        worker_tool=effective_tool,
                        provider=last_provider,
                        model=last_model,
                        model_tier=last_model_tier,
                        gear_used=econ_gear,
                        zone_a_variant="minimal",
                        zone_a_tokens=zone_a_tokens,
                        zone_c_tokens=zone_c_tokens,
                        zone_a_sha256=zone_a_sha,
                        attempts=attempt,
                        tier0_autofix_saves=tier0_autofix_saves,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=raw_log_tok,
                        sliced_log_tokens=sliced_log_tok,
                        estimated_cost_usd=est_cost,
                        duration_ms=int((time.monotonic() - loop_t0) * 1000),
                    ),
                )
                return TaskLoopResult(
                    status="verified_passed",
                    attempts=attempt,
                    max_attempts=effective_max_attempts,
                    files_changed=last_changed,
                    unified_diff=last_diff[:32_000],
                    gate_results=last_gates,
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    model_tier=last_model_tier,
                    active_tier=last_active_tier,
                    tiers_used=list(tiers_used),
                    stage_telemetry=_ordered_stage_telemetry(),
                    runner_kind=last_runner_kind,
                    provider=last_provider,
                    used_fallback=used_fallback,
                    gear_used=res_gear,
                    tier0_autofix_saves=tier0_autofix_saves,
                    need_context_count=need_context_count,
                    estimated_cost_usd=est_cost,
                    cost_billing_mode=bill_mode,
                    prompt_tokens_estimated=est_prompt_tokens,
                    total_tokens_in=tok_in,
                    total_tokens_out=tok_out,
                    total_tokens_cache_read=tok_cache_r,
                    total_tokens_cache_write=tok_cache_w,
                    cache_hit_ratio=(tok_cache_r / total_in_all) if total_in_all > 0 else 0.0,
                    cache_savings_usd=savings_usd,
                    raw_log_tokens=raw_log_tok,
                    sliced_log_tokens=sliced_log_tok,
                    zone_a_sha256=zone_a_sha,
                    compaction_performed=compaction_performed,
                    next_compaction_state=next_compaction,
                    assistant_summary=_stacked_summary(gates_passed=True),
                    brain_updated=brain_updated,
                )

            # Failure handling: StagnationTracker + Permanent Hard-Stop Retry Approval (default)
            fp = sha256_hex(f"{fail_gate}|{fail_slice[:400]}")[:16]
            diff_sha = sha256_hex(last_diff)[:16]
            failed_gate_count = sum(1 for g in last_gates if not g.passed)
            stag_report = stagnation.record(
                diff_sha=diff_sha,
                failure_fingerprint=fp,
                failing_test_count=failed_gate_count,
                tokens_spent=tok_in + tok_out,
            )
            repeated_failure = bool(
                stag_report.stagnated
                or (prior_err_fp and sha256_hex(fail_slice.strip()[:400])[:16] == prior_err_fp)
                or (fp == last_fp)
            )

            if require_retry_approval or allow_single_approved_retry:
                redacted_err = get_redactor().redact(fail_slice)[:4_000]
                suggested = (
                    "Repeated identical failure detected — consider editing prompt or running Deep Scan"
                    if repeated_failure
                    else "Review the verification error and click Retry Once or Abort."
                )
                ticket = PendingRetryTicket(
                    ticket_id=f"rt_{uuid.uuid4().hex[:12]}",
                    project_id=project_id,
                    chat_id=chat_id,
                    user_prompt=user_prompt,
                    failed_stage=fail_gate or "verification",
                    error_code="ANTI_CHEAT_VIOLATION" if anti_hit else "VERIFICATION_FAILED",
                    error_output=redacted_err,
                    files_changed=list(last_changed),
                    attempt_number=attempt,
                    tokens_in_so_far=tok_in,
                    tokens_out_so_far=tok_out,
                    suggested_action=suggested,
                )
                await asyncio.to_thread(save_retry_ticket, brain, ticket)
                econ_gear, res_gear = _effective_gear(last_runner_kind, tier0_autofix_saves)
                est_cost, bill_mode = _estimate_cost_usd(
                    last_provider, last_model, tok_in, tok_out, tok_cache_r
                )
                total_in_all = tok_in + tok_cache_r + tok_cache_w
                cache_ratio = (tok_cache_r / total_in_all) if total_in_all > 0 else 0.0
                await asyncio.to_thread(
                    record_task_economics,
                    brain,
                    TaskEconomicsRecord(
                        task_id=task_id,
                        project_id=project_id,
                        status="halted_awaiting_retry_approval",
                        worker_tool=effective_tool,
                        provider=last_provider,
                        model=last_model,
                        model_tier=last_model_tier,
                        gear_used=econ_gear,
                        zone_a_variant="minimal",
                        zone_a_tokens=zone_a_tokens,
                        zone_c_tokens=zone_c_tokens,
                        zone_a_sha256=zone_a_sha,
                        attempts=attempt,
                        tier0_autofix_saves=tier0_autofix_saves,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=raw_log_tok,
                        sliced_log_tokens=sliced_log_tok,
                        estimated_cost_usd=est_cost,
                        duration_ms=int((time.monotonic() - loop_t0) * 1000),
                    ),
                )
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="halted",
                        attempt=attempt,
                        max_attempts=effective_max_attempts,
                        message=(
                            f"Halted awaiting retry approval after failure in {fail_gate} "
                            "(0 extra tokens spent)."
                        ),
                        detail={
                            "ticket_id": ticket.ticket_id,
                            "failed_stage": ticket.failed_stage,
                            "repeated_failure": repeated_failure,
                        },
                    ),
                )
                halt_prefix = (
                    "Repeated identical failure detected — consider editing prompt or running Deep Scan.\n"
                    if repeated_failure
                    else ""
                )
                return TaskLoopResult(
                    status="halted_awaiting_retry_approval",
                    attempts=attempt,
                    max_attempts=effective_max_attempts,
                    files_changed=last_changed,
                    unified_diff=last_diff[:32_000],
                    gate_results=last_gates,
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    model_tier=last_model_tier,
                    active_tier=last_active_tier,
                    tiers_used=list(tiers_used),
                    stage_telemetry=_ordered_stage_telemetry(),
                    runner_kind=last_runner_kind,
                    provider=last_provider,
                    used_fallback=used_fallback,
                    gear_used=res_gear,
                    tier0_autofix_saves=tier0_autofix_saves,
                    need_context_count=need_context_count,
                    estimated_cost_usd=est_cost,
                    cost_billing_mode=bill_mode,
                    prompt_tokens_estimated=est_prompt_tokens,
                    total_tokens_in=tok_in,
                    total_tokens_out=tok_out,
                    total_tokens_cache_read=tok_cache_r,
                    total_tokens_cache_write=tok_cache_w,
                    cache_hit_ratio=cache_ratio,
                    cache_savings_usd=savings_usd,
                    raw_log_tokens=raw_log_tok,
                    sliced_log_tokens=sliced_log_tok,
                    zone_a_sha256=zone_a_sha,
                    compaction_performed=compaction_performed,
                    next_compaction_state=next_compaction,
                    assistant_summary=_stacked_summary(gates_passed=False),
                    halt_reason=f"{halt_prefix}Failed in {fail_gate}:\n{redacted_err[:1200]}",
                    retry_ticket=ticket,
                    brain_updated=False,
                )

            if fp == last_fp or stag_report.stagnated:
                status_final: Literal["halted_anti_cheat", "halted_stagnation"] = (
                    "halted_anti_cheat" if anti_hit else "halted_stagnation"
                )
                await self._emit(
                    on_stage,
                    TaskStageEvent(
                        stage="halted",
                        attempt=attempt,
                        max_attempts=self._max_attempts,
                        message=f"Halted ({status_final}) on repeated failure in {fail_gate}.",
                    ),
                )
                total_in_all = tok_in + tok_cache_r + tok_cache_w
                cache_ratio = (tok_cache_r / total_in_all) if total_in_all > 0 else 0.0
                econ_gear, res_gear = _effective_gear(last_runner_kind, tier0_autofix_saves)
                est_cost, bill_mode = _estimate_cost_usd(
                    last_provider, last_model, tok_in, tok_out, tok_cache_r
                )
                await asyncio.to_thread(
                    record_task_economics,
                    brain,
                    TaskEconomicsRecord(
                        task_id=task_id,
                        project_id=project_id,
                        status=status_final,
                        worker_tool=effective_tool,
                        provider=last_provider,
                        model=last_model,
                        model_tier=last_model_tier,
                        gear_used=econ_gear,
                        zone_a_variant="minimal",
                        zone_a_tokens=zone_a_tokens,
                        zone_c_tokens=zone_c_tokens,
                        zone_a_sha256=zone_a_sha,
                        attempts=attempt,
                        tier0_autofix_saves=tier0_autofix_saves,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=raw_log_tok,
                        sliced_log_tokens=sliced_log_tok,
                        estimated_cost_usd=est_cost,
                        duration_ms=int((time.monotonic() - loop_t0) * 1000),
                    ),
                )
                return TaskLoopResult(
                    status=status_final,
                    attempts=attempt,
                    max_attempts=effective_max_attempts,
                    files_changed=last_changed,
                    unified_diff=last_diff[:32_000],
                    gate_results=last_gates,
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    model_tier=last_model_tier,
                    active_tier=last_active_tier,
                    tiers_used=list(tiers_used),
                    stage_telemetry=_ordered_stage_telemetry(),
                    runner_kind=last_runner_kind,
                    provider=last_provider,
                    used_fallback=used_fallback,
                    gear_used=res_gear,
                    tier0_autofix_saves=tier0_autofix_saves,
                    need_context_count=need_context_count,
                    estimated_cost_usd=est_cost,
                    cost_billing_mode=bill_mode,
                    prompt_tokens_estimated=est_prompt_tokens,
                    total_tokens_in=tok_in,
                    total_tokens_out=tok_out,
                    total_tokens_cache_read=tok_cache_r,
                    total_tokens_cache_write=tok_cache_w,
                    cache_hit_ratio=(tok_cache_r / total_in_all) if total_in_all > 0 else 0.0,
                    cache_savings_usd=savings_usd,
                    raw_log_tokens=raw_log_tok,
                    sliced_log_tokens=sliced_log_tok,
                    zone_a_sha256=zone_a_sha,
                    compaction_performed=compaction_performed,
                    next_compaction_state=next_compaction,
                    assistant_summary=_stacked_summary(gates_passed=False),
                    halt_reason=f"Repeated failure in {fail_gate}:\n{fail_slice[:1200]}",
                    brain_updated=False,
                )

            last_fp = fp
            last_fail_gate = fail_gate
            last_fail_slice = fail_slice
            redacted_slice = get_redactor().redact(fail_slice)[:3_000]
            fix_user_msg = LLMMessage(
                role="user",
                content=(
                    f"### SURGICAL FIX REQUIRED (Attempt {attempt + 1} of {self._max_attempts})\n"
                    f"Failed gate: `{fail_gate}`\n"
                    f"Files touched: {', '.join(f'`{f}`' for f in last_changed)}\n\n"
                    f"### Sliced Verification Error\n```\n{redacted_slice}\n```\n\n"
                    "FIX ONLY the verification failure above. Do NOT revert working changes, "
                    "do NOT skip/weaken tests, do NOT explore unrelated files, and never run `git push`."
                ),
            )
            last_fix_msg = fix_user_msg
            current_messages = [*base_messages[:-1], fix_user_msg]

        await self._emit(
            on_stage,
            TaskStageEvent(
                stage="halted",
                attempt=self._max_attempts,
                max_attempts=self._max_attempts,
                message=f"Halted after {self._max_attempts} attempts; last failure in {last_fail_gate}.",
            ),
        )
        total_in_all = tok_in + tok_cache_r + tok_cache_w
        cache_ratio = (tok_cache_r / total_in_all) if total_in_all > 0 else 0.0
        econ_gear, res_gear = _effective_gear(last_runner_kind, tier0_autofix_saves)
        est_cost, bill_mode = _estimate_cost_usd(
            last_provider, last_model, tok_in, tok_out, tok_cache_r
        )
        await asyncio.to_thread(
            record_task_economics,
            brain,
            TaskEconomicsRecord(
                task_id=task_id,
                project_id=project_id,
                status="halted_max_attempts",
                worker_tool=effective_tool,
                provider=last_provider,
                model=last_model,
                model_tier=last_model_tier,
                gear_used=econ_gear,
                zone_a_variant="minimal",
                zone_a_tokens=zone_a_tokens,
                zone_c_tokens=zone_c_tokens,
                zone_a_sha256=zone_a_sha,
                attempts=effective_max_attempts,
                tier0_autofix_saves=tier0_autofix_saves,
                tokens_in=tok_in,
                tokens_cache_read=tok_cache_r,
                tokens_cache_write=tok_cache_w,
                tokens_out=tok_out,
                cache_hit_ratio=cache_ratio,
                raw_log_tokens=raw_log_tok,
                sliced_log_tokens=sliced_log_tok,
                estimated_cost_usd=est_cost,
                duration_ms=int((time.monotonic() - loop_t0) * 1000),
            ),
        )
        return TaskLoopResult(
            status="halted_max_attempts",
            attempts=effective_max_attempts,
            max_attempts=effective_max_attempts,
            files_changed=last_changed,
            unified_diff=last_diff[:32_000],
            gate_results=last_gates,
            worker_tool=effective_tool,
            worker_model=last_model,
            model_tier=last_model_tier,
            active_tier=last_active_tier,
            tiers_used=list(tiers_used),
            stage_telemetry=_ordered_stage_telemetry(),
            runner_kind=last_runner_kind,
            provider=last_provider,
            used_fallback=used_fallback,
            gear_used=res_gear,
            tier0_autofix_saves=tier0_autofix_saves,
            need_context_count=need_context_count,
            estimated_cost_usd=est_cost,
            cost_billing_mode=bill_mode,
            prompt_tokens_estimated=est_prompt_tokens,
            total_tokens_in=tok_in,
            total_tokens_out=tok_out,
            total_tokens_cache_read=tok_cache_r,
            total_tokens_cache_write=tok_cache_w,
            cache_hit_ratio=cache_ratio,
            cache_savings_usd=savings_usd,
            raw_log_tokens=raw_log_tok,
            sliced_log_tokens=sliced_log_tok,
            zone_a_sha256=zone_a_sha,
            compaction_performed=compaction_performed,
            next_compaction_state=next_compaction,
            assistant_summary=_stacked_summary(gates_passed=False),
            halt_reason=f"Max attempts reached; last failure in {last_fail_gate}:\n{last_fail_slice[:1200]}",
            brain_updated=False,
        )

    async def _update_brain_after_pass(
        self,
        *,
        project_id: str,
        repo_root: Path,
        brain: BrainStore,
        user_prompt: str,
        changed_files: Sequence[str],
        attempts: int,
        prev_fp: str,
        prev_gate: str,
        prev_err: str,
        refresh_repomap: bool = True,
    ) -> bool:
        try:
            # Refresh PageRank RepoMap only when structurally needed (preserves Zone A prompt cache)
            need_repomap = (
                refresh_repomap
                or not brain.exists(REPO_MAP_FILE)
                or not brain.read_text(REPO_MAP_FILE).strip()
            )
            if need_repomap:
                graph = await asyncio.to_thread(self._graph_for, project_id) if self._graph_for else None
                rm = await asyncio.to_thread(
                    build_repo_map,
                    repo_root,
                    graph=graph,
                    token_budget=DEFAULT_GLOBAL_MAP_BUDGET,
                )
                if rm.text:
                    await asyncio.to_thread(brain.write_text, REPO_MAP_FILE, rm.text)
                    repo_brain = BrainStore(repo_root / ".gladron_brain")
                    if repo_brain.root.is_dir():
                        await asyncio.to_thread(repo_brain.write_text, REPO_MAP_FILE, rm.text)

            # Refresh trusted CodeMap + publish worker map if git HEAD exists
            if self._map_manager is not None and (repo_root / ".git").exists():
                head_res = await safe_run_async(
                    ["git", "rev-parse", "--verify", "HEAD"],
                    cwd=repo_root,
                    timeout_s=10.0,
                    env_allowlist=_GIT_ENV_ALLOWLIST,
                )
                sha = head_res.stdout.strip() if head_res.returncode == 0 else ""
                if sha:
                    mr = await self._map_manager.ensure_fresh(
                        project_id, repo=repo_root, checkout=repo_root, base_head=sha
                    )
                    if mr.ok and mr.out_dir is not None:
                        await asyncio.to_thread(publish_worker_map, mr.out_dir, repo_root)

            # V3.22: Idempotent multi-session checkpoint (replaces raw append, logs session_writes.jsonl)
            summary_title = " ".join(user_prompt.splitlines()[0].split())[:90]
            chk_summary = (
                f"Verified ({attempts} att): {summary_title} "
                f"({len(changed_files)} files: {', '.join(changed_files[:4])})"
            )
            await asyncio.to_thread(
                run_session_checkpoint,
                brain=brain,
                session_id=f"task-{project_id[:8]}",
                summary=chk_summary,
                owner="task_loop",
            )

            # Self-learn lesson if task required auto-fix retry (both Lessons.md + AST-anchored LessonStore)
            if attempts >= 2 and prev_gate and prev_err:
                await asyncio.to_thread(
                    record_verified_lesson,
                    brain,
                    failure_fingerprint=prev_fp,
                    gate=prev_gate,
                    error_summary=prev_err[:140],
                    fix_summary=f"Fixed in {', '.join(changed_files[:3])}",
                    repo_root=repo_root,
                )
                try:
                    anchors: list[AstAnchor] = []
                    for rel_f in changed_files[:3]:
                        if not rel_f.endswith(".py"):
                            continue
                        fp_abs = repo_root / rel_f
                        if not fp_abs.is_file():
                            continue
                        try:
                            import ast as _ast

                            tree = _ast.parse(fp_abs.read_text(encoding="utf-8-sig", errors="replace"))
                            for node in tree.body:
                                if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
                                    sym_sha = compute_symbol_sha256(fp_abs, node.name)
                                    if sym_sha:
                                        anchors.append(
                                            AstAnchor(
                                                file_rel=rel_f,
                                                symbol_name=node.name,
                                                symbol_sha256=sym_sha,
                                            )
                                        )
                                        break
                        except (OSError, SyntaxError):
                            continue
                    lstore = LessonStore(brain.root, repo_root)
                    slug = f"{prev_gate}-{prev_fp[:8]}" if prev_fp else f"{prev_gate}-fix"
                    await asyncio.to_thread(
                        lstore.stage_candidate,
                        slug=slug,
                        text=(
                            f"[{prev_gate}] Avoid `{prev_err[:100]}` -> "
                            f"Fixed in {', '.join(changed_files[:3])}"
                        ),
                        session_id=f"task-{project_id[:8]}",
                        scope_globs=list(changed_files[:3]),
                        ast_anchors=anchors,
                    )
                except (SecretInLessonError, Exception) as ls_exc:
                    logger.debug("Post-pass LessonStore staging skipped: %s", ls_exc)

            await asyncio.to_thread(decay_stale_rules, brain)
            try:
                b_prof = await asyncio.to_thread(load_brain_profile, brain)
                if b_prof.dead_weight_demotion:
                    lstore_dw = LessonStore(brain.root, repo_root)
                    await asyncio.to_thread(lstore_dw.demote_dead_weight)
            except Exception as dw_exc:
                logger.debug("Dead-weight demotion skipped: %s", dw_exc)
            await asyncio.to_thread(prune_brain_files, brain)
            try:
                p_roots = [brain.root]
                repo_b = repo_root / ".gladron_brain"
                if repo_b.is_dir() and repo_b.resolve() != brain.root.resolve():
                    p_roots.append(repo_b)
                await asyncio.to_thread(
                    PassageRetriever(brain.root / PASSAGE_INDEX_DB, p_roots).ensure_fresh_index
                )
            except Exception as pr_exc:
                logger.debug("Post-pass PassageRetriever refresh skipped: %s", pr_exc)
            return True
        except Exception as exc:
            logger.debug("Post-pass Brain update partially skipped for %s: %s", project_id, exc)
            return False
