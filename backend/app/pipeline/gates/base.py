"""Base gate interfaces, context definitions, and sandboxed runner factories."""

from __future__ import annotations

import asyncio
import concurrent.futures
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Protocol, TypeVar

from app.codemap.provider import CodeGraph
from app.core.config import PolicyConfig, Settings
from app.core.enums import GateId
from app.core.errors import SecurityError
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, ExecResult, safe_run
from app.core.types import Finding
from app.git.repo import GitRepo
from app.llm.contract_tests import ContractTestSet
from app.llm.plan import ModuleView, module_view_from
from app.pipeline.report import GateOutcome
from app.pipeline.stack import StackInfo
from app.techintel.tech_lock import TechLock

__all__ = [
    "Gate",
    "GateContext",
    "ModuleView",
    "Runner",
    "make_runner",
    "module_view_from",
    "run_coro_sync",
    "timed",
]

T = TypeVar("T")

Runner = Callable[..., ExecResult]

DISALLOWED_ENV_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^.*_API_KEY$", re.IGNORECASE),
    re.compile(r"^API_KEY$", re.IGNORECASE),
    re.compile(r"^.*_TOKEN$", re.IGNORECASE),
    re.compile(r"^TOKEN$", re.IGNORECASE),
    re.compile(r"^.*_SECRET$", re.IGNORECASE),
    re.compile(r"^SECRET$", re.IGNORECASE),
    re.compile(r"^GLADRON.*$", re.IGNORECASE),
)


def _validate_extra_env(extra_env: Mapping[str, str] | None) -> None:
    if not extra_env:
        return
    for k in extra_env:
        for pat in DISALLOWED_ENV_PATTERNS:
            if pat.match(k):
                raise SecurityError(
                    f"Disallowed secret-like environment variable in runner: {k}"
                )


async def _wrap_coro(c: Awaitable[T]) -> T:
    return await c


def run_coro_sync(coro: Awaitable[T]) -> T:
    """Run an async coroutine synchronously, dispatching to a worker thread if inside a running loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is None:
        return asyncio.run(_wrap_coro(coro))

    def _worker() -> T:
        return asyncio.run(_wrap_coro(coro))

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future: concurrent.futures.Future[T] = pool.submit(_worker)
        return future.result()


@dataclass(frozen=True, slots=True)
class GateContext:
    """Immutable execution context provided to all verification gates."""

    project_id: str
    module: ModuleView
    attempt: int
    worktree: Path
    base_ref: str
    head_sha: str
    settings: Settings
    policy: PolicyConfig
    frozen_files: Mapping[str, str]
    contract_tests: ContractTestSet | None
    graph: CodeGraph | None
    file_to_module: Mapping[str, str]
    allowed_dependencies: frozenset[str]
    tech_lock: TechLock | None
    stack: StackInfo
    run: Runner
    progress: Callable[[str], None]
    git: GitRepo
    now: Callable[[], datetime]


class Gate(Protocol):
    """Protocol satisfied by all modular verification pipeline gates."""

    id: GateId
    required: bool

    def run(self, ctx: GateContext) -> GateOutcome:
        ...


def make_runner(
    *, cwd: Path, timeout_s: float, extra_env: Mapping[str, str] | None = None
) -> Runner:
    """Create a sandboxed process runner constrained to DEFAULT_ENV_ALLOWLIST and output caps."""
    _validate_extra_env(extra_env)
    default_cwd = cwd
    default_timeout = timeout_s
    default_extra = dict(extra_env) if extra_env is not None else {}

    def run(
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        _validate_extra_env(extra_env)
        target_cwd = cwd if cwd is not None else default_cwd
        target_timeout = timeout_s if timeout_s is not None else default_timeout
        merged_extra = {**default_extra, **(dict(extra_env) if extra_env is not None else {})}
        return safe_run(
            args,
            cwd=target_cwd,
            timeout_s=target_timeout,
            env_allowlist=DEFAULT_ENV_ALLOWLIST,
            extra_env=merged_extra,
            max_output_bytes=2_000_000,
        )

    return run


def timed(gate: GateId, fn: Callable[[], list[Finding]], *, output: str = "") -> GateOutcome:
    """Execute a finding producer function and wrap the result in a timed GateOutcome."""
    start = time.perf_counter()
    findings = fn()
    duration_ms = max(0, int((time.perf_counter() - start) * 1000))
    return GateOutcome.from_findings(
        gate=gate,
        findings=findings,
        duration_ms=duration_ms,
        output_excerpt=output,
    )
