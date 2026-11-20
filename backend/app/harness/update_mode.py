"""Entry Point A — UPDATE Mode controller (Ask + verified staged Update + Apply/Rollback)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import stat
import tempfile
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from pydantic import Field

from app.benchmark.schema import TokenBreakdown
from app.codemap.context_packer import pack_task_context
from app.codemap.provider import CodeGraph
from app.codemap.repomap import build_repo_map
from app.core.errors import NotFoundError, ValidationFailure
from app.core.paths import resolve_within
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run, safe_run_async
from app.core.types import FrozenModel
from app.harness.diff_reviewer import DiffReviewPolicy, ReviewCandidateModel
from app.harness.engine import ChangeRequest, ChangeResult, HarnessEngine
from app.harness.verify_loop import DiffProviderFn, StageCommand, StageRunnerFn
from app.llm.types import LLMMessage
from app.memory.context_builder import (
    BatchCompactionPolicy,
    CompactionState,
    HistoryTurn,
    compile_cache_stable_prompt,
    compile_zone_a,
)

UpdateSubIntent = Literal["ask", "update"]

_EDIT_INTENT_VERBS: Final[tuple[str, ...]] = (
    "fix ",
    "edit ",
    "update ",
    "implement ",
    "refactor ",
    "add ",
    "remove ",
    "delete ",
    "rename ",
    "patch ",
    "change ",
    "create ",
)

_GIT_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    *DEFAULT_ENV_ALLOWLIST,
    "HOME",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)


class AskResponse(FrozenModel):
    """Read-only UPDATE/ask response using Zone A + Zone B + 0-token symbol slices."""

    answer: str
    zone_a_sha256: str
    tokens: TokenBreakdown
    cache_hit_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    cache_savings_usd: float = 0.0
    compaction_performed: bool = False
    next_compaction_state: CompactionState = Field(default_factory=CompactionState)


class StagedChange(FrozenModel):
    """Verified staged worktree change awaiting explicit human Apply or Rollback."""

    stage_id: str
    project_id: str
    chat_id: str | None = None
    repo_root: str
    worktree_path: str | None = None
    staging_root: str | None = None
    base_commit: str
    unified_diff: str
    files_touched: list[str] = Field(default_factory=list)
    status: Literal["staged", "applied", "rolled_back"] = "staged"
    created_at_utc: str
    result: ChangeResult


class UpdateSessionState(FrozenModel):
    """Append-only conversation history and batch compaction state for one UPDATE session."""

    history: list[HistoryTurn] = Field(default_factory=list)
    compaction_state: CompactionState = Field(default_factory=CompactionState)


def detect_update_intent(
    prompt: str,
    requested: Literal["auto", "ask", "update"] = "auto",
) -> UpdateSubIntent:
    """Resolve user sub-intent cleanly, defaulting to safe read-only 'ask' when ambiguous."""
    if requested in ("ask", "update"):
        return requested
    lowered = prompt.strip().lower()
    if lowered.endswith("?") or lowered.startswith(("why ", "how ", "what ", "where ", "explain ")):
        return "ask"
    if any(lowered.startswith(verb) for verb in _EDIT_INTENT_VERBS):
        return "update"
    return "ask"


def _make_tree_writable(root: Path) -> None:
    with contextlib.suppress(OSError):
        root.chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    for current, dirs, files in os.walk(root):
        base = Path(current)
        for d in dirs:
            with contextlib.suppress(OSError):
                (base / d).chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        for f in files:
            with contextlib.suppress(OSError):
                (base / f).chmod(stat.S_IWRITE | stat.S_IREAD)


def _cleanup_worktree(repo_root: Path, worktree_path: Path | None, staging_root: Path | None) -> None:
    if worktree_path is not None:
        for attempt in range(4):
            res = safe_run(
                ["git", "worktree", "remove", "--force", str(worktree_path)],
                cwd=repo_root,
                timeout_s=30.0,
                env_allowlist=_GIT_ENV_ALLOWLIST,
            )
            if res.returncode == 0 or not worktree_path.exists():
                break
            _make_tree_writable(worktree_path)
            if attempt < 3:
                time.sleep(0.1 * (attempt + 1))
        with contextlib.suppress(Exception):
            safe_run(
                ["git", "worktree", "prune"],
                cwd=repo_root,
                timeout_s=30.0,
                env_allowlist=_GIT_ENV_ALLOWLIST,
            )
    if staging_root is not None and staging_root.exists():
        for attempt in range(4):
            try:
                shutil.rmtree(staging_root)
                break
            except OSError:
                _make_tree_writable(staging_root)
                if attempt < 3:
                    time.sleep(0.1 * (attempt + 1))


def _resolve_root_sync(path: Path) -> Path:
    return path.resolve()


def _prepare_ask_context_sync(
    repo_root: Path,
    zone_a_sections: dict[str, str] | None,
    target_symbols: Sequence[tuple[str, str | None]],
    commit_sha: str | None,
    graph: CodeGraph | None,
) -> tuple[str, str, str]:
    resolved_root = repo_root.resolve()
    rmap = build_repo_map(resolved_root, graph=graph, commit_sha=commit_sha, token_budget=2_000)
    z_sections = dict(zone_a_sections or {})
    if rmap.text and "REPO_MAP" not in z_sections:
        z_sections["REPO_MAP"] = rmap.text
    zone_a_text, zone_a_sha = compile_zone_a(z_sections, strict=False)
    packed = ""
    if target_symbols:
        existing = [(f, s) for f, s in target_symbols if (resolved_root / f).is_file()]
        if existing:
            packed = pack_task_context(resolved_root, targets=existing, graph=graph).rendered
    return zone_a_text, zone_a_sha, packed


def _apply_staged_files_sync(staged: StagedChange) -> None:
    repo_root = Path(staged.repo_root).resolve()
    wt_path = Path(staged.worktree_path).resolve() if staged.worktree_path else None
    st_root = Path(staged.staging_root).resolve() if staged.staging_root else None
    if wt_path is None or not wt_path.is_dir():
        raise ValidationFailure(f"Staging worktree missing for {staged.stage_id!r}")
    try:
        for rel in staged.files_touched:
            src = resolve_within(rel, [wt_path])
            dst = resolve_within(rel, [repo_root])
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(src.read_bytes())
            elif dst.is_file():
                dst.unlink()
    finally:
        _cleanup_worktree(repo_root, wt_path, st_root)


def _rollback_staged_files_sync(staged: StagedChange) -> None:
    repo_root = Path(staged.repo_root).resolve()
    wt_path = Path(staged.worktree_path).resolve() if staged.worktree_path else None
    st_root = Path(staged.staging_root).resolve() if staged.staging_root else None
    _cleanup_worktree(repo_root, wt_path, st_root)


class UpdateModeController:
    """Thin UPDATE-mode entry point backed by the single shared HarnessEngine."""

    def __init__(
        self,
        engine: HarnessEngine,
        *,
        compaction_policy: BatchCompactionPolicy | None = None,
    ) -> None:
        self._engine = engine
        self._policy: BatchCompactionPolicy = (
            compaction_policy if compaction_policy is not None else BatchCompactionPolicy()
        )
        self._sessions: dict[tuple[str, str], UpdateSessionState] = {}
        self._staged: dict[str, StagedChange] = {}

    def get_session_state(self, project_id: str, session_key: str) -> UpdateSessionState:
        """Return append-only history & compaction state for (project_id, session_key)."""
        return self._sessions.get((project_id, session_key), UpdateSessionState())

    def get_staged(self, stage_id: str) -> StagedChange:
        """Retrieve a staged change by ID or raise NotFoundError."""
        staged = self._staged.get(stage_id)
        if staged is None:
            raise NotFoundError(f"Staged change not found: {stage_id!r}")
        return staged

    async def run_ask(
        self,
        *,
        project_id: str,
        session_key: str,
        repo_root: Path,
        prompt: str,
        zone_a_sections: dict[str, str] | None = None,
        target_symbols: Sequence[tuple[str, str | None]] = (),
        commit_sha: str | None = None,
        graph: CodeGraph | None = None,
    ) -> AskResponse:
        """Execute read-only Q&A with Zone A RepoMap + append-only Zone B + 0-token symbol excerpts."""
        zone_a_text, zone_a_sha, packed = await asyncio.to_thread(
            _prepare_ask_context_sync,
            repo_root,
            zone_a_sections,
            target_symbols,
            commit_sha,
            graph,
        )

        tail_text = f"{prompt.strip()}\n\n### Symbol Context\n{packed}" if packed else prompt.strip()
        session_state = self.get_session_state(project_id, session_key)
        stable, next_comp = compile_cache_stable_prompt(
            zone_a_system=zone_a_text,
            history=session_state.history,
            current_tail=LLMMessage(role="user", content=tail_text),
            policy=self._policy,
            prior_state=session_state.compaction_state,
            strict_zone_a=False,
        )

        resp = await self._engine._router.complete(
            project_id,
            "chat",
            stable.to_messages(),
            max_tokens=2_000,
            temperature=0.1,
            mode="ask",
        )
        tb = TokenBreakdown(
            tokens_in=resp.usage.tokens_in,
            tokens_cache_read=resp.usage.tokens_cache_read,
            tokens_cache_write=resp.usage.tokens_cache_write,
            tokens_out=resp.usage.tokens_out,
        )
        updated_history = [
            *session_state.history,
            HistoryTurn(role="user", content=prompt.strip(), message_id=f"u-{uuid.uuid4().hex[:8]}"),
            HistoryTurn(role="assistant", content=resp.text.strip(), message_id=f"a-{uuid.uuid4().hex[:8]}"),
        ]
        self._sessions[(project_id, session_key)] = UpdateSessionState(
            history=updated_history,
            compaction_state=next_comp,
        )
        return AskResponse(
            answer=resp.text,
            zone_a_sha256=zone_a_sha,
            tokens=tb,
            cache_hit_ratio=tb.cache_hit_ratio,
            cache_savings_usd=resp.cache_savings_usd,
            compaction_performed=stable.compaction_performed,
            next_compaction_state=next_comp,
        )

    async def run_update(
        self,
        *,
        project_id: str,
        session_key: str,
        repo_root: Path,
        prompt: str,
        zone_a_sections: dict[str, str] | None = None,
        target_files: Sequence[str] = (),
        target_symbols: Sequence[tuple[str, str | None]] = (),
        acceptance_criteria: str = "",
        verify_commands: Sequence[StageCommand] = (),
        max_attempts: int = 3,
        task_id: str | None = None,
        stage_in_worktree: bool = False,
        review_policy: DiffReviewPolicy | None = None,
        review_models: Sequence[ReviewCandidateModel] = (),
        graph: CodeGraph | None = None,
        stage_runner: StageRunnerFn | None = None,
        diff_provider: DiffProviderFn | None = None,
    ) -> tuple[ChangeResult, StagedChange | None]:
        """Run a verified UPDATE turn through HarnessEngine, optionally staged in an isolated worktree."""
        resolved_root = await asyncio.to_thread(_resolve_root_sync, repo_root)
        head_res = await safe_run_async(
            ["git", "rev-parse", "HEAD"],
            cwd=resolved_root,
            timeout_s=15.0,
            env_allowlist=_GIT_ENV_ALLOWLIST,
        )
        base_commit = head_res.stdout.strip() if head_res.returncode == 0 else "HEAD"

        exec_root = resolved_root
        staging_root: Path | None = None
        worktree_path: Path | None = None

        if stage_in_worktree:
            staging_root = Path(tempfile.mkdtemp(prefix="gladron_stage_"))
            worktree_path = staging_root / "wt"
            add_res = await safe_run_async(
                ["git", "worktree", "add", "--detach", str(worktree_path), base_commit],
                cwd=resolved_root,
                timeout_s=30.0,
                env_allowlist=_GIT_ENV_ALLOWLIST,
            )
            if add_res.returncode != 0:
                await asyncio.to_thread(_cleanup_worktree, resolved_root, None, staging_root)
                raise ValidationFailure(
                    f"Unable to create staging worktree for update: {add_res.stderr or add_res.stdout}"
                )
            exec_root = worktree_path

        session_state = self.get_session_state(project_id, session_key)
        req = ChangeRequest(
            project_id=project_id,
            repo_root=exec_root,
            prompt=prompt,
            mode="update",
            task_id=task_id,
            commit_sha=base_commit,
            zone_a_sections=dict(zone_a_sections or {}),
            history=list(session_state.history),
            compaction_state=session_state.compaction_state,
            compaction_policy=self._policy,
            target_files=list(target_files),
            target_symbols=list(target_symbols),
            acceptance_criteria=acceptance_criteria,
            verify_commands=list(verify_commands),
            max_attempts=max_attempts,
            review_policy=review_policy,
            review_models=list(review_models),
        )

        result = await self._engine.execute_change(
            req,
            graph=graph,
            stage_runner=stage_runner,
            diff_provider=diff_provider,
        )

        # Keep Zone B append-only across turns with updated compaction state
        updated_history = [
            *session_state.history,
            HistoryTurn(role="user", content=prompt.strip(), message_id=f"u-{uuid.uuid4().hex[:8]}"),
            HistoryTurn(
                role="assistant",
                content=result.assistant_summary or result.verification_summary,
                message_id=f"a-{uuid.uuid4().hex[:8]}",
            ),
        ]
        self._sessions[(project_id, session_key)] = UpdateSessionState(
            history=updated_history,
            compaction_state=result.next_compaction_state,
        )

        if not stage_in_worktree:
            return result, None

        if not result.accepted:
            await asyncio.to_thread(_cleanup_worktree, resolved_root, worktree_path, staging_root)
            return result, None

        stage_id = f"stg_{uuid.uuid4().hex[:12]}"
        staged = StagedChange(
            stage_id=stage_id,
            project_id=project_id,
            chat_id=session_key,
            repo_root=str(resolved_root),
            worktree_path=str(worktree_path),
            staging_root=str(staging_root),
            base_commit=base_commit,
            unified_diff=result.unified_diff,
            files_touched=list(result.files_touched),
            status="staged",
            created_at_utc=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            result=result,
        )
        self._staged[stage_id] = staged
        return result, staged

    async def apply_staged(self, stage_id: str) -> StagedChange:
        """Apply a staged verified change into the target repository and clean up its worktree."""
        staged = self.get_staged(stage_id)
        if staged.status != "staged":
            raise ValidationFailure(f"Staged change {stage_id!r} is already {staged.status}")

        await asyncio.to_thread(_apply_staged_files_sync, staged)

        updated = staged.model_copy(
            update={"status": "applied", "worktree_path": None, "staging_root": None}
        )
        self._staged[stage_id] = updated
        return updated

    async def rollback_staged(self, stage_id: str) -> StagedChange:
        """Discard a staged verified change and delete its staging worktree cleanly."""
        staged = self.get_staged(stage_id)
        if staged.status != "staged":
            raise ValidationFailure(f"Staged change {stage_id!r} is already {staged.status}")

        await asyncio.to_thread(_rollback_staged_files_sync, staged)

        updated = staged.model_copy(
            update={"status": "rolled_back", "worktree_path": None, "staging_root": None}
        )
        self._staged[stage_id] = updated
        return updated
