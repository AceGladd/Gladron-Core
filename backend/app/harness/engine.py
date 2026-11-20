"""Unified V5 Harness Engine shared across UPDATE, BUILD, and MCP modes."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, Literal, Protocol

from pydantic import Field

from app.benchmark.schema import TokenBreakdown
from app.codemap.context_packer import DEFAULT_CONTEXT_PACK_BUDGET, pack_task_context
from app.codemap.provider import CodeGraph
from app.codemap.repomap import (
    DEFAULT_FOCUS_MAP_BUDGET,
    DEFAULT_GLOBAL_MAP_BUDGET,
    build_focus_repo_map,
    build_repo_map,
)
from app.codemap.symbol_tools import search_text
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run_async
from app.core.types import FrozenModel
from app.harness.diff_reviewer import (
    CrossModelDiffReviewer,
    DiffReviewPolicy,
    ReviewCandidateModel,
    ReviewVerdict,
)
from app.harness.verify_loop import (
    DiffProviderFn,
    PatchAttemptOutput,
    PatchAttemptRequest,
    StageCommand,
    StageRunnerFn,
    VerifyLoop,
    VerifyLoopConfig,
)
from app.llm.router import resolve_tier
from app.llm.types import CompletionResponse, LLMMessage, Purpose
from app.memory.context_builder import (
    BatchCompactionPolicy,
    CompactionState,
    HistoryTurn,
    compile_cache_stable_prompt,
    compile_zone_a,
)
from app.patcher.adaptive import PatchStrategyPolicy, select_patch_mode

HarnessMode = Literal["update", "build", "mcp"]

_TRIAGE_FILE_THRESHOLD: Final[int] = 25
_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b")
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

_PATCH_FORMAT_INSTRUCTIONS: Final[str] = (
    "Emit ONLY structured patch blocks using this exact format:\n"
    '<<<FILE path="relative/path.py" mode="search_replace">>>\n'
    "<<<SEARCH>>>\n"
    "...exact existing lines...\n"
    "<<<REPLACE>>>\n"
    "...replacement lines...\n"
    "<<<END_PATCH>>>\n"
    'For new/small files use mode="full" with full file content between <<<FILE ...>>> and <<<END_PATCH>>>.'
)

_GIT_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    *DEFAULT_ENV_ALLOWLIST,
    "HOME",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)


class HarnessRouter(Protocol):
    """Structural subset of LLMRouter consumed by HarnessEngine."""

    async def complete(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int = 1000,
        temperature: float = 0.2,
        mode: str = "update",
        task_id: str | None = None,
    ) -> CompletionResponse:
        """Execute a routed LLM completion with cost ledger recording."""
        ...


CostEstimatorFn = Callable[[str, str, TokenBreakdown], float]


class ChangeRequest(FrozenModel):
    """Input contract for HarnessEngine.execute_change across all entry points."""

    project_id: str = Field(min_length=1)
    repo_root: Path
    prompt: str = Field(min_length=1)
    mode: HarnessMode = "update"
    task_id: str | None = None
    commit_sha: str | None = None
    zone_a_sections: dict[str, str] = Field(default_factory=dict)
    history: list[HistoryTurn] = Field(default_factory=list)
    compaction_state: CompactionState | None = None
    compaction_policy: BatchCompactionPolicy = Field(default_factory=BatchCompactionPolicy)
    target_files: list[str] = Field(default_factory=list)
    target_symbols: list[tuple[str, str | None]] = Field(default_factory=list)
    acceptance_criteria: str = ""
    verify_commands: list[StageCommand] = Field(default_factory=list)
    max_attempts: int = Field(default=3, ge=1, le=10)
    max_tokens: int = Field(default=4_000, ge=256, le=32_000)
    repo_map_budget: int = Field(default=DEFAULT_GLOBAL_MAP_BUDGET, ge=200)
    focus_map_budget: int = Field(default=DEFAULT_FOCUS_MAP_BUDGET, ge=200)
    context_pack_budget: int = Field(default=DEFAULT_CONTEXT_PACK_BUDGET, ge=200)
    review_policy: DiffReviewPolicy | None = None
    review_models: list[ReviewCandidateModel] = Field(default_factory=list)


class ChangeResult(FrozenModel):
    """Structured verified output and CPAC telemetry returned by HarnessEngine."""

    accepted: bool
    mode: HarnessMode
    unified_diff: str = ""
    files_touched: list[str] = Field(default_factory=list)
    verification_summary: str
    review_verdict: ReviewVerdict | None = None
    attempts: int = Field(default=0, ge=0)
    patch_apply_failures: int = Field(default=0, ge=0)
    raw_log_tokens: int = Field(default=0, ge=0)
    sliced_log_tokens: int = Field(default=0, ge=0)
    tokens: TokenBreakdown = Field(default_factory=TokenBreakdown)
    net_cost_usd: float = Field(default=0.0, ge=0.0)
    cache_hit_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    cache_savings_usd: float = 0.0
    zone_a_sha256: str = ""
    compaction_performed: bool = False
    next_compaction_state: CompactionState = Field(default_factory=CompactionState)
    triage_used: bool = False
    halt_report: str | None = None
    assistant_summary: str = ""


def _extract_query_terms(prompt: str) -> list[str]:
    seen: set[str] = set()
    terms: list[str] = []
    for match in _IDENT_RE.finditer(prompt):
        tok = match.group(0)
        low = tok.lower()
        if low in _STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        terms.append(tok)
    return terms[:6]


def _extract_affected_signatures(repo_root: Path, files: Sequence[str]) -> list[str]:
    signatures: list[str] = []
    for rel in sorted(set(files)):
        full = repo_root / rel
        if not full.is_file() or full.suffix.lower() != ".py":
            continue
        try:
            tree = ast.parse(full.read_text(encoding="utf-8", errors="replace"), filename=rel)
        except (OSError, SyntaxError):
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
                signatures.append(f"{rel}: def {node.name}({ast.unparse(node.args)}){ret}")
            elif isinstance(node, ast.ClassDef):
                signatures.append(f"{rel}: class {node.name}")
    return signatures[:30]


async def _git_unified_diff(repo_root: Path) -> str:
    res = await safe_run_async(
        ["git", "diff", "HEAD"],
        cwd=repo_root,
        timeout_s=30.0,
        env_allowlist=_GIT_ENV_ALLOWLIST,
    )
    return res.stdout if res.returncode == 0 else ""


def _build_strategy_hints(
    repo_root: Path,
    target_files: Sequence[str],
    policy: PatchStrategyPolicy,
) -> str:
    hints: list[str] = []
    for rel in sorted(set(target_files)):
        full = repo_root / rel
        existing = full.read_text(encoding="utf-8", errors="replace") if full.is_file() else None
        recommended = select_patch_mode(existing_content=existing, policy=policy)
        hints.append(f"- {rel}: recommended mode={recommended}")
    return "\n".join(hints)


class HarnessEngine:
    """Shared Edit -> Verify -> Slice -> Cross-Model Review engine for UPDATE, BUILD, and MCP."""

    def __init__(
        self,
        *,
        router: HarnessRouter,
        patch_policy: PatchStrategyPolicy | None = None,
        diff_reviewer: CrossModelDiffReviewer | None = None,
        cost_estimator: CostEstimatorFn | None = None,
    ) -> None:
        self._router = router
        self._patch_policy: PatchStrategyPolicy = (
            patch_policy if patch_policy is not None else PatchStrategyPolicy()
        )
        self._diff_reviewer = diff_reviewer
        self._cost_estimator = cost_estimator

    async def _triage_candidates(
        self,
        req: ChangeRequest,
        candidate_files: Sequence[str],
        token_acc: list[int],
    ) -> list[str]:
        """Use Tier-1 cheap model to shortlist 3-8 files when Tier-0 finds >25 candidates."""
        _ = resolve_tier("triage")
        listing = "\n".join(f"- {path}" for path in candidate_files[:80])
        msgs = [
            LLMMessage(
                role="system",
                content=(
                    "Select 3 to 8 most relevant file paths for the user's task. "
                    "Return one relative file path per line and nothing else."
                ),
            ),
            LLMMessage(
                role="user",
                content=f"Task: {req.prompt}\n\nCandidate files:\n{listing}",
            ),
        ]
        resp = await self._router.complete(
            req.project_id,
            "preflight",
            msgs,
            max_tokens=250,
            temperature=0.0,
            mode=req.mode,
            task_id=req.task_id,
        )
        token_acc[0] += resp.usage.tokens_in
        token_acc[1] += resp.usage.tokens_cache_read
        token_acc[2] += resp.usage.tokens_cache_write
        token_acc[3] += resp.usage.tokens_out

        valid = set(candidate_files)
        shortlisted: list[str] = []
        for raw_line in resp.text.splitlines():
            cleaned = raw_line.strip().lstrip("-* ").strip("`")
            if cleaned in valid and cleaned not in shortlisted:
                shortlisted.append(cleaned)
            if len(shortlisted) >= 8:
                break
        return shortlisted if shortlisted else list(candidate_files[:6])

    async def execute_change(
        self,
        req: ChangeRequest,
        *,
        graph: CodeGraph | None = None,
        stage_runner: StageRunnerFn | None = None,
        diff_provider: DiffProviderFn | None = None,
    ) -> ChangeResult:
        """Execute a verified change through the unified 6-step V5 harness pipeline."""
        repo_root = req.repo_root.resolve()
        # Accumulators: [tokens_in, cache_read, cache_write, tokens_out]
        tok_acc = [0, 0, 0, 0]
        savings_acc = 0.0
        net_cost_acc = 0.0
        triage_used = False

        # Step 1 — 0-Token Global RepoMap + Triage + Anti-Over-Pruning Context Pack
        global_map = build_repo_map(
            repo_root,
            graph=graph,
            commit_sha=req.commit_sha,
            token_budget=req.repo_map_budget,
        )
        zone_a_map = dict(req.zone_a_sections)
        if global_map.text and "REPO_MAP" not in zone_a_map:
            zone_a_map["REPO_MAP"] = global_map.text
        zone_a_system, zone_a_sha = compile_zone_a(zone_a_map, strict=False)

        resolved_targets: list[tuple[str, str | None]] = list(req.target_symbols)
        if not resolved_targets and req.target_files:
            resolved_targets = [(f, None) for f in req.target_files]

        if not resolved_targets:
            discovered_files: list[str] = []
            seen_disc: set[str] = set()
            for term in _extract_query_terms(req.prompt):
                hits = search_text(repo_root, term, max_hits=30)
                for m in hits.matches:
                    if m.file not in seen_disc:
                        seen_disc.add(m.file)
                        discovered_files.append(m.file)
            if len(discovered_files) > _TRIAGE_FILE_THRESHOLD:
                triage_used = True
                discovered_files = await self._triage_candidates(req, discovered_files, tok_acc)
            resolved_targets = [(f, None) for f in discovered_files[:6]]

        packed_context = ""
        existing_targets = [
            (f, sym) for f, sym in resolved_targets if (repo_root / f).is_file()
        ]
        if existing_targets:
            pack_report = pack_task_context(
                repo_root,
                targets=existing_targets,
                graph=graph,
                token_budget=req.context_pack_budget,
            )
            packed_context = pack_report.rendered

        focus_files = [f for f, _ in resolved_targets]
        focus_map_text = ""
        if focus_files:
            focus_map = build_focus_repo_map(
                repo_root,
                focus_files=focus_files,
                graph=graph,
                commit_sha=req.commit_sha,
                token_budget=req.focus_map_budget,
            )
            if focus_map.text and focus_map.map_sha256 != global_map.map_sha256:
                focus_map_text = focus_map.text

        strategy_hints = _build_strategy_hints(repo_root, focus_files, self._patch_policy)

        # Zone B: append-only history for UPDATE mode; EMPTY clean slate for BUILD mode
        effective_history: list[HistoryTurn] = [] if req.mode == "build" else list(req.history)
        effective_compaction = None if req.mode == "build" else req.compaction_state

        compaction_performed = False
        next_compaction_state = effective_compaction or CompactionState()
        last_assistant_text = ""

        engine_self = self

        class _EnginePatchProducer:
            async def produce_patch(self, attempt_req: PatchAttemptRequest) -> PatchAttemptOutput:
                nonlocal compaction_performed, next_compaction_state
                nonlocal savings_acc, net_cost_acc, last_assistant_text

                tail_parts: list[str] = [f"### Task\n{req.prompt.strip()}"]
                if req.acceptance_criteria.strip():
                    tail_parts.append(f"### Acceptance Criteria\n{req.acceptance_criteria.strip()}")
                if focus_map_text:
                    tail_parts.append(f"### Focused RepoMap\n{focus_map_text}")
                if packed_context:
                    tail_parts.append(f"### Target Context Slices\n{packed_context}")
                if strategy_hints:
                    tail_parts.append(f"### Patch Strategy\n{strategy_hints}")
                tail_parts.append(f"### Patch Format\n{_PATCH_FORMAT_INSTRUCTIONS}")

                if attempt_req.previous_patch_error:
                    tail_parts.append(
                        f"### Previous Patch Error (Fix Surgically)\n{attempt_req.previous_patch_error}"
                    )
                elif attempt_req.previous_error_slice:
                    tail_parts.append(
                        f"### Verification Failure Slice (Attempt {attempt_req.attempt - 1})\n"
                        f"{attempt_req.previous_error_slice}"
                    )

                tail_msg = LLMMessage(role="user", content="\n\n".join(tail_parts))
                stable_prompt, updated_state = compile_cache_stable_prompt(
                    zone_a_system=zone_a_system,
                    history=effective_history,
                    current_tail=tail_msg,
                    policy=req.compaction_policy,
                    prior_state=effective_compaction,
                    strict_zone_a=False,
                )
                if attempt_req.attempt == 1:
                    compaction_performed = stable_prompt.compaction_performed
                    next_compaction_state = updated_state

                resp = await engine_self._router.complete(
                    req.project_id,
                    "chat",
                    stable_prompt.to_messages(),
                    max_tokens=req.max_tokens,
                    temperature=0.0,
                    mode=req.mode,
                    task_id=req.task_id,
                )
                tok_acc[0] += resp.usage.tokens_in
                tok_acc[1] += resp.usage.tokens_cache_read
                tok_acc[2] += resp.usage.tokens_cache_write
                tok_acc[3] += resp.usage.tokens_out
                savings_acc = round(savings_acc + resp.cache_savings_usd, 10)
                if engine_self._cost_estimator is not None:
                    call_tb = TokenBreakdown(
                        tokens_in=resp.usage.tokens_in,
                        tokens_cache_read=resp.usage.tokens_cache_read,
                        tokens_cache_write=resp.usage.tokens_cache_write,
                        tokens_out=resp.usage.tokens_out,
                    )
                    net_cost_acc = round(
                        net_cost_acc + engine_self._cost_estimator(resp.provider, resp.model, call_tb),
                        10,
                    )
                last_assistant_text = resp.text
                return PatchAttemptOutput(
                    patch_text=resp.text,
                    author_provider=resp.provider,
                    author_model=resp.model,
                )

        active_diff_provider = diff_provider if diff_provider is not None else _git_unified_diff
        loop = VerifyLoop(
            repo_root=repo_root,
            commands=req.verify_commands,
            config=VerifyLoopConfig(max_attempts=req.max_attempts),
            stage_runner=stage_runner,
            diff_reviewer=self._diff_reviewer,
            review_models=req.review_models,
            review_policy=req.review_policy,
            diff_provider=active_diff_provider,
        )

        affected_sigs = _extract_affected_signatures(repo_root, focus_files)
        verify_report = await loop.run(
            _EnginePatchProducer(),
            task_criteria=req.acceptance_criteria or req.prompt,
            affected_signatures=affected_sigs,
        )

        unified_diff = await active_diff_provider(repo_root)
        tokens = TokenBreakdown(
            tokens_in=tok_acc[0],
            tokens_cache_read=tok_acc[1],
            tokens_cache_write=tok_acc[2],
            tokens_out=tok_acc[3],
        )

        halt_report: str | None = None
        if not verify_report.passed:
            slice_tail = (
                f"\n{verify_report.last_sliced_log.rendered}"
                if verify_report.last_sliced_log and verify_report.last_sliced_log.rendered
                else ""
            )
            halt_report = f"{verify_report.summary}{slice_tail}".strip()

        summary_line = (
            f"Applied verified changes to {', '.join(verify_report.changed_files)} "
            f"in {verify_report.attempts} attempt(s)."
            if verify_report.passed
            else verify_report.summary
        )
        _ = last_assistant_text

        return ChangeResult(
            accepted=verify_report.passed,
            mode=req.mode,
            unified_diff=unified_diff,
            files_touched=verify_report.changed_files,
            verification_summary=verify_report.summary,
            review_verdict=verify_report.review_verdict,
            attempts=verify_report.attempts,
            patch_apply_failures=verify_report.patch_apply_failures,
            raw_log_tokens=verify_report.raw_log_tokens,
            sliced_log_tokens=verify_report.sliced_log_tokens,
            tokens=tokens,
            net_cost_usd=net_cost_acc,
            cache_hit_ratio=tokens.cache_hit_ratio,
            cache_savings_usd=savings_acc,
            zone_a_sha256=zone_a_sha,
            compaction_performed=compaction_performed,
            next_compaction_state=next_compaction_state,
            triage_used=triage_used,
            halt_report=halt_report,
            assistant_summary=summary_line,
        )
