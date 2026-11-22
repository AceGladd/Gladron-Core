"""Unified Prompt-Centric Task Loop (V6-P3): Compile -> Dispatch -> Verify -> Auto-Retry -> Brain."""

from __future__ import annotations

import asyncio
import json
import logging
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
from app.core.dual_gear import select_execution_gear
from app.core.errors import GladronError
from app.core.ids import sha256_hex, to_iso_z
from app.core.redactor import get_redactor
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run_async
from app.core.task_economics import (
    TaskEconomicsRecord,
    ZoneAVariant,
    record_task_economics,
)
from app.core.tier0_autofix import run_tier0_autofix
from app.core.types import FrozenModel
from app.db import models_core
from app.harness.diff_reviewer import CrossModelDiffReviewer, ReviewCandidateModel
from app.harness.engine import ChangeRequest, HarnessEngine
from app.harness.verify_loop import StageCommand, run_builtin_stage0
from app.llm.providers.antigravity_cli import DEFAULT_AGY_AGENT_TIMEOUT_S
from app.llm.types import CompletionResponse, LLMMessage, Purpose
from app.memory.brain_hygiene import LESSONS_FILE, prune_brain_files, record_verified_lesson
from app.memory.brain_store import BrainStore
from app.memory.context_builder import (
    BatchCompactionPolicy,
    CompactionState,
    HistoryTurn,
    assert_no_volatile_tokens,
    compile_cache_stable_prompt,
    compile_zone_a,
    estimate_tokens,
)
from app.memory.native_memory_sync import sync_native_cli_memory
from app.pipeline.log_slicer import slice_verification_log
from app.workers.base import TaskPackage, WorkerState, extract_cli_worker_from_settings
from app.workers.registry import AdapterRegistry

logger = logging.getLogger(__name__)

__all__ = [
    "AutonomousTaskLoop",
    "GateCheckSummary",
    "TaskLoopResult",
    "TaskStageEvent",
    "compile_surgical_task_prompt",
    "verify_workspace_changes",
]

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
    "production-ready changes with zero stubs/TODOs, never weaken or skip tests, never run "
    "`git push`, and briefly summarize what you changed."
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


class TaskLoopResult(FrozenModel):
    """Final verified result and token economy metrics of one closed-loop chat task."""

    status: Literal[
        "verified_passed",
        "halted_max_attempts",
        "halted_stagnation",
        "halted_no_changes",
        "halted_anti_cheat",
        "ask_answered",
    ]
    attempts: int = Field(ge=0)
    max_attempts: int = Field(ge=1)
    files_changed: list[str] = Field(default_factory=list)
    unified_diff: str = ""
    gate_results: list[GateCheckSummary] = Field(default_factory=list)
    worker_tool: str = "antigravity_cli"
    worker_model: str = "unknown"
    provider: str = "antigravity_cli"
    used_fallback: bool = False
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
    brain_updated: bool = False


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
                if isinstance(raw, list):
                    return [DiscoveredVerifySuite.model_validate(item) for item in raw]
            except Exception as exc:
                logger.debug("Skipping invalid verify suites file %s: %s", candidate, exc)
                continue
    return discover_project_suites(repo_root)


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
) -> tuple[list[LLMMessage], str, bool, CompactionState, list[str], int]:
    """Compile a 3-zone cache-stable, surgical Worker Task Prompt."""
    zone_a_sections: dict[str, str] = {}
    if zone_a_variant != "none":
        if brain.exists("Core.md"):
            core_txt = brain.read_text("Core.md").strip()
            if core_txt:
                zone_a_sections["INVARIANTS"] = core_txt
        if brain.exists("Rules.md"):
            rules_txt = brain.read_text("Rules.md").strip()
            if rules_txt:
                zone_a_sections["ACTIVE_RULES"] = rules_txt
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

    verify_lines: list[str] = []
    for s in suites:
        for grp in (s.lint_cmds, s.type_cmds, s.test_cmds):
            verify_lines.extend(
                f"- [{s.subproject_root}] `{Path(cmd[0]).name} {' '.join(cmd[1:])}`"
                for cmd in grp[:1]
            )
    if verify_lines:
        tail_parts.append("### Independent Verification Gates\n" + "\n".join(verify_lines[:6]))

    tail_parts.append(f"### Execution Rules\n{_ANTI_EXPLORATION_DIRECTIVE}")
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


async def _snapshot_dirty_files(repo_root: Path) -> dict[str, tuple[int, int]]:
    """Snapshot `(mtime_ns, size_bytes)` for every dirty/untracked file in the repo."""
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


async def _git_diff_text(repo_root: Path, paths: Sequence[str] | None = None) -> str:
    if not (repo_root / ".git").exists():
        return ""
    argv = ["git", "diff", "HEAD"]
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
) -> tuple[bool, list[GateCheckSummary], str, str, int, int, bool]:
    """Run independent Stage 0..3 verification over changed files and unified diff.

    Returns `(all_passed, gate_summaries, failing_gate, sliced_error, raw_tok, sliced_tok, anti_cheat_hit)`.
    """
    summaries: list[GateCheckSummary] = []
    raw_tok = 0
    sliced_tok = 0

    # Anti-cheat + secret scan on diff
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
    if anti_reasons:
        msg = "; ".join(anti_reasons)
        summaries.append(GateCheckSummary(stage="anti_cheat", tool="policy", passed=False, error_excerpt=msg))
        return False, summaries, "anti_cheat", msg, estimate_tokens(msg), estimate_tokens(msg), True
    summaries.append(GateCheckSummary(stage="anti_cheat", tool="policy", passed=True))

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
                res = await safe_run_async(argv, cwd=sub_cwd, timeout_s=90.0)
                dur = int((time.monotonic() - t1) * 1000)
                if res.returncode != 0:
                    combined = "\n".join(p for p in (res.stdout, res.stderr) if p).strip()
                    hint: Literal["pytest", "mypy", "ruff", "tsc", "auto"] = (
                        "ruff"
                        if tool_name == "ruff"
                        else (
                            "mypy"
                            if tool_name == "mypy"
                            else ("tsc" if tool_name == "tsc" else "auto")
                        )
                    )
                    sliced = slice_verification_log(combined, tool=hint, max_tokens=700)
                    raw_tok += sliced.raw_tokens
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
            elif not targeted and suite.subproject_root != ".":
                continue

            t2 = time.monotonic()
            res = await safe_run_async(argv, cwd=sub_cwd, timeout_s=120.0)
            dur = int((time.monotonic() - t2) * 1000)
            if res.returncode != 0:
                combined = "\n".join(p for p in (res.stdout, res.stderr) if p).strip()
                sliced = slice_verification_log(
                    combined,
                    tool="pytest" if tool_name == "pytest" else "auto",
                    max_tokens=700,
                )
                raw_tok += sliced.raw_tokens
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

    async def _emit(self, cb: StageEventCallback | None, event: TaskStageEvent) -> None:
        if cb is None:
            return
        res = cb(event)
        if asyncio.iscoroutine(res):
            await res

    def _project_worker_config(self, project_id: str) -> tuple[str | None, str | None, str]:
        with self._session_factory() as session:
            proj = session.get(models_core.Project, project_id)
            s_json = proj.settings_json if proj and isinstance(proj.settings_json, dict) else {}
        tool_id, model_id = extract_cli_worker_from_settings(s_json)
        llm_cfg = s_json.get("llm", {}) if isinstance(s_json, Mapping) else {}
        routes = llm_cfg.get("routes", {}) if isinstance(llm_cfg, Mapping) else {}
        chat_r = routes.get("chat", {}) if isinstance(routes, Mapping) else {}
        chat_prov = str(chat_r.get("provider", "")) if isinstance(chat_r, Mapping) else ""
        return tool_id, model_id, chat_prov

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
        adapter, handle = await self._adapter_registry.dispatch_with_fallback(pkg, max_infra_retries=1)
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
    ) -> TaskLoopResult:
        """Execute a closed-loop surgical prompt -> dispatch -> verify -> auto-retry task."""
        brain = self._brain_for(project_id)
        brain.scaffold()
        task_id = f"chat_{uuid.uuid4().hex[:10]}"

        await self._emit(
            on_stage,
            TaskStageEvent(
                stage="discovering",
                attempt=1,
                max_attempts=self._max_attempts,
                message="Discovering target files, RepoMap & verification suites (0 tokens)...",
            ),
        )
        graph = await asyncio.to_thread(self._graph_for, project_id) if self._graph_for else None
        suites = await asyncio.to_thread(_load_verify_suites, brain, repo_root)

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
        )

        tool_id, cfg_model, chat_provider = self._project_worker_config(project_id)
        is_direct_api = bool(
            chat_provider
            and chat_provider != "antigravity_cli"
            and not chat_provider.endswith("_cli")
            and (tool_id is None or tool_id == "")
        )

        # Direct-API-only projects route safely through HarnessEngine surgical patcher!
        if is_direct_api and self._harness_engine is not None:
            verify_cmds = [
                StageCommand(stage="stage_1_lint_type", tool="auto", argv=cmd, timeout_s=90.0)
                for s in suites
                for cmd in s.lint_cmds[:1]
            ]
            change = await self._harness_engine.execute_change(
                ChangeRequest(
                    project_id=project_id,
                    repo_root=repo_root,
                    prompt=user_prompt,
                    mode="update",
                    task_id=task_id,
                    history=list(history),
                    compaction_state=compaction_state,
                    compaction_policy=compaction_policy,
                    target_files=target_files,
                    verify_commands=verify_cmds,
                    max_attempts=self._max_attempts,
                ),
                graph=graph,
            )
            return TaskLoopResult(
                status="verified_passed" if change.accepted else "halted_max_attempts",
                attempts=change.attempts,
                max_attempts=self._max_attempts,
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
                provider=chat_provider,
                prompt_tokens_estimated=est_prompt_tokens,
                total_tokens_in=change.tokens.tokens_in,
                total_tokens_out=change.tokens.tokens_out,
                total_tokens_cache_read=change.tokens.tokens_cache_read,
                total_tokens_cache_write=change.tokens.tokens_cache_write,
                cache_hit_ratio=change.cache_hit_ratio,
                cache_savings_usd=change.cache_savings_usd,
                raw_log_tokens=change.raw_log_tokens,
                sliced_log_tokens=change.sliced_log_tokens,
                zone_a_sha256=change.zone_a_sha256,
                compaction_performed=change.compaction_performed,
                next_compaction_state=change.next_compaction_state,
                assistant_summary=change.assistant_summary,
                halt_reason=change.halt_report,
                brain_updated=False,
            )

        pre_snap = await _snapshot_dirty_files(repo_root)
        tok_in = 0
        tok_out = 0
        tok_cache_r = 0
        tok_cache_w = 0
        savings_usd = 0.0
        raw_log_tok = 0
        sliced_log_tok = 0
        last_provider = chat_provider or "antigravity_cli"
        last_model = cfg_model or "unknown"
        used_fallback = False
        last_reply = ""
        last_diff = ""
        last_changed: list[str] = []
        last_gates: list[GateCheckSummary] = []
        last_fp = ""
        last_fail_gate = ""
        last_fail_slice = ""

        use_external_cli = bool(
            tool_id
            and tool_id not in ("antigravity", "agy_headless")
            and self._adapter_registry is not None
            and tool_id in getattr(self._adapter_registry, "_adapters", {})
        )
        effective_tool = tool_id if use_external_cli and tool_id else "antigravity_cli"
        current_messages = list(base_messages)

        for attempt in range(1, self._max_attempts + 1):
            gear_decision = select_execution_gear(
                prompt=user_prompt,
                target_files=target_files,
                attempt=attempt,
                failed_gate=last_fail_gate or None,
                has_direct_api=(self._harness_engine is not None and not use_external_cli),
                user_forced_cli=use_external_cli,
            )
            await self._emit(
                on_stage,
                TaskStageEvent(
                    stage="dispatching_worker" if attempt == 1 else "retrying_fix",
                    attempt=attempt,
                    max_attempts=self._max_attempts,
                    message=(
                        f"Dispatching surgical prompt ({est_prompt_tokens} tok, {len(target_files)} targets) "
                        f"to {effective_tool}..."
                        if attempt == 1
                        else (
                            f"Auto-retrying Attempt {attempt}/{self._max_attempts} "
                            "with sliced error feedback..."
                        )
                    ),
                    detail={
                        "target_files": target_files,
                        "prompt_tokens": est_prompt_tokens,
                        "gear": gear_decision.gear,
                        "reasoning_effort": gear_decision.reasoning_effort,
                        "max_turns": gear_decision.max_turns,
                    },
                ),
            )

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
                last_reply = await self._dispatch_external_cli(
                    project_id=project_id,
                    repo_root=repo_root,
                    tool_id=tool_id,
                    model_id=cfg_model,
                    prompt_text=flat_prompt,
                    attempt=attempt,
                )
            else:
                resp = await self._router.complete(
                    project_id,
                    "chat",
                    current_messages,
                    max_tokens=4_000,
                    timeout_s=DEFAULT_AGY_AGENT_TIMEOUT_S,
                    cwd=repo_root,
                    execution_mode="accept-edits",
                    mode="update",
                    task_id=task_id,
                )
                last_reply = resp.text
                last_provider = resp.provider
                last_model = resp.model
                used_fallback = used_fallback or resp.used_fallback
                tok_in += resp.usage.tokens_in
                tok_out += resp.usage.tokens_out
                tok_cache_r += resp.usage.tokens_cache_read
                tok_cache_w += resp.usage.tokens_cache_write
                savings_usd = round(savings_usd + resp.cache_savings_usd, 10)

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
            last_changed = sorted(
                path for path, sig in post_snap.items() if pre_snap.get(path) != sig
            )
            last_diff = await _git_diff_text(repo_root, paths=last_changed) if last_changed else ""

            if not last_changed:
                # Worker answered without editing files — treat as completed Q&A/reply
                total_in_all = tok_in + tok_cache_r + tok_cache_w
                cache_ratio = (tok_cache_r / total_in_all) if total_in_all > 0 else 0.0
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
                        gear_used="gear2_cli",
                        zone_a_variant="minimal",
                        zone_a_sha256=zone_a_sha,
                        attempts=attempt,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=raw_log_tok,
                        sliced_log_tokens=sliced_log_tok,
                    ),
                )
                return TaskLoopResult(
                    status="verified_passed",
                    attempts=attempt,
                    max_attempts=self._max_attempts,
                    files_changed=[],
                    unified_diff="",
                    gate_results=[GateCheckSummary(stage="diff_check", tool="git", passed=True)],
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    provider=last_provider,
                    used_fallback=used_fallback,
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

            ok, gate_results, fail_gate, fail_slice, r_tok, s_tok, anti_hit = (
                await verify_workspace_changes(
                    repo_root=repo_root,
                    changed_files=last_changed,
                    unified_diff=last_diff,
                    suites=suites,
                    protected_paths=self._protected_paths,
                )
            )
            if not ok and not anti_hit and fail_gate.startswith("stage_1_lint"):
                tier0 = await run_tier0_autofix(repo_root, last_changed, suites)
                if tier0.applied:
                    last_diff = await _git_diff_text(repo_root, paths=last_changed)
                    ok, gate_results, fail_gate, fail_slice, r2, s2, anti_hit = (
                        await verify_workspace_changes(
                            repo_root=repo_root,
                            changed_files=last_changed,
                            unified_diff=last_diff,
                            suites=suites,
                            protected_paths=self._protected_paths,
                        )
                    )
                    r_tok += r2
                    s_tok += s2
            last_gates = gate_results
            raw_log_tok += r_tok
            sliced_log_tok += s_tok

            if ok and self._diff_reviewer is not None and last_diff.strip():
                # Stage 3 optional cross-model review for risky diffs
                try:
                    verdict = await self._diff_reviewer.review_diff(
                        task_criteria=user_prompt,
                        unified_diff=last_diff,
                        affected_signatures=[],
                        author_provider=last_provider,
                        author_model=last_model,
                        available_models=[
                            ReviewCandidateModel(provider=last_provider, model=last_model)
                        ],
                        require_grounded_citations=True,
                    )
                    if not verdict.skipped:
                        last_gates.append(
                            GateCheckSummary(
                                stage="stage_3_review",
                                tool=f"review:{verdict.reviewer_model}",
                                passed=verdict.approved,
                                error_excerpt=(
                                    None
                                    if verdict.approved
                                    else "; ".join(i.message for i in verdict.blocking_issues)[:400]
                                ),
                            )
                        )
                        if not verdict.approved:
                            ok = False
                            fail_gate = "stage_3_review"
                            fail_slice = "\n".join(
                                f"- [{i.severity}] {i.file or '<diff>'}: {i.message}"
                                for i in verdict.blocking_issues
                            )
                except Exception as rev_exc:
                    logger.debug("Optional cross-model diff review skipped: %s", rev_exc)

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
                        gear_used="gear2_cli",
                        zone_a_variant="minimal",
                        zone_a_sha256=zone_a_sha,
                        attempts=attempt,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=raw_log_tok,
                        sliced_log_tokens=sliced_log_tok,
                    ),
                )
                return TaskLoopResult(
                    status="verified_passed",
                    attempts=attempt,
                    max_attempts=self._max_attempts,
                    files_changed=last_changed,
                    unified_diff=last_diff[:32_000],
                    gate_results=last_gates,
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    provider=last_provider,
                    used_fallback=used_fallback,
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
                    assistant_summary=last_reply,
                    brain_updated=brain_updated,
                )

            # Failure handling: stagnation breaker or build surgical fix prompt
            fp = sha256_hex(f"{fail_gate}|{fail_slice[:400]}")[:16]
            if fp == last_fp:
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
                        gear_used="gear2_cli",
                        zone_a_variant="minimal",
                        zone_a_sha256=zone_a_sha,
                        attempts=attempt,
                        tokens_in=tok_in,
                        tokens_cache_read=tok_cache_r,
                        tokens_cache_write=tok_cache_w,
                        tokens_out=tok_out,
                        cache_hit_ratio=cache_ratio,
                        raw_log_tokens=raw_log_tok,
                        sliced_log_tokens=sliced_log_tok,
                    ),
                )
                return TaskLoopResult(
                    status=status_final,
                    attempts=attempt,
                    max_attempts=self._max_attempts,
                    files_changed=last_changed,
                    unified_diff=last_diff[:32_000],
                    gate_results=last_gates,
                    worker_tool=effective_tool,
                    worker_model=last_model,
                    provider=last_provider,
                    used_fallback=used_fallback,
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
                    assistant_summary=last_reply,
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
        return TaskLoopResult(
            status="halted_max_attempts",
            attempts=self._max_attempts,
            max_attempts=self._max_attempts,
            files_changed=last_changed,
            unified_diff=last_diff[:32_000],
            gate_results=last_gates,
            worker_tool=effective_tool,
            worker_model=last_model,
            provider=last_provider,
            used_fallback=used_fallback,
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
            assistant_summary=last_reply,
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
    ) -> bool:
        try:
            # Refresh PageRank RepoMap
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

            # Append session summary to Last-Session.md & Journal.md
            stamp = to_iso_z(datetime.now(UTC))
            summary_title = " ".join(user_prompt.splitlines()[0].split())[:90]
            entry = (
                f"- [{stamp}] Verified ({attempts} att): {summary_title} "
                f"({len(changed_files)} files: {', '.join(changed_files[:4])})\n"
            )
            prev_last = (
                brain.read_text("Last-Session.md")
                if brain.exists("Last-Session.md")
                else "# Last Session\n"
            )
            await asyncio.to_thread(
                brain.write_text, "Last-Session.md", prev_last.rstrip() + "\n" + entry
            )

            # Self-learn lesson if task required auto-fix retry
            if attempts >= 2 and prev_gate and prev_err:
                await asyncio.to_thread(
                    record_verified_lesson,
                    brain,
                    failure_fingerprint=prev_fp,
                    gate=prev_gate,
                    error_summary=prev_err[:140],
                    fix_summary=f"Fixed in {', '.join(changed_files[:3])}",
                )
            await asyncio.to_thread(prune_brain_files, brain)
            return True
        except Exception as exc:
            logger.debug("Post-pass Brain update partially skipped for %s: %s", project_id, exc)
            return False
