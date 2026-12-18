"""Worker adapter registry coordinating probing, selection, and fault-tolerant dispatch."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

from app.core.enums import FailureClass
from app.core.errors import ConfigError, ExecError, GladronError
from app.core.types import ProbeResult
from app.workers.base import DispatchHandle, TaskPackage, WorkerAdapter


class AdapterRegistry:
    """Registry coordinating worker adapter selection, probing, and fault-tolerant dispatch."""

    def __init__(
        self,
        adapters: Mapping[str, WorkerAdapter],
        *,
        priority: Sequence[str],
        aliases: Mapping[str, str] | None = None,
    ) -> None:
        self._adapters: dict[str, WorkerAdapter] = dict(adapters)
        for name in priority:
            if name not in self._adapters:
                raise ConfigError(f"Unknown adapter name in priority: {name}")
        self._priority: tuple[str, ...] = tuple(priority)
        self._aliases: dict[str, str] = dict(aliases or {})
        self.attempts_log: list[str] = []

    def register(self, adapter: WorkerAdapter, *, prioritize: bool = False) -> None:
        """Register or replace a worker adapter dynamically at runtime."""
        self._adapters[adapter.name] = adapter
        if adapter.name not in self._priority:
            if prioritize:
                self._priority = (adapter.name, *self._priority)
            else:
                self._priority = (*self._priority, adapter.name)

    def unregister(self, name: str) -> bool:
        """Remove a worker adapter and purge it from the priority ordering."""
        existed = name in self._adapters
        self._adapters.pop(name, None)
        self._priority = tuple(item for item in self._priority if item != name)
        return existed

    async def probe_all(self) -> dict[str, ProbeResult]:
        """Probe all registered adapters, converting exceptions to failed ProbeResults."""
        results: dict[str, ProbeResult] = {}
        for name, adapter in self._adapters.items():
            try:
                res = adapter.probe()
                if inspect.isawaitable(res):
                    probe_res = await res
                else:
                    probe_res = res
            except Exception as err:
                probe_res = ProbeResult(
                    name=name,
                    ok=False,
                    detail=err.__class__.__name__,
                )
            results[name] = probe_res
        return results

    def _candidate_order(self, preferred: str | None) -> list[str]:
        candidates: list[str] = []
        if preferred and preferred.strip():
            pref = preferred.strip()
            resolved = self._aliases.get(pref, pref)
            if resolved in self._adapters:
                candidates.append(resolved)
        for name in self._priority:
            if name not in candidates:
                candidates.append(name)
        return candidates

    async def select(
        self,
        *,
        exclude: Collection[str] = (),
        preferred: str | None = None,
    ) -> WorkerAdapter:
        """Select preferred or highest priority adapter that is not excluded and passes probe."""
        probe_details: dict[str, object] = {}
        for name in self._candidate_order(preferred):
            if name in exclude:
                continue
            adapter = self._adapters[name]
            try:
                res = adapter.probe()
                if inspect.isawaitable(res):
                    probe_res = await res
                else:
                    probe_res = res
            except Exception as err:
                probe_res = ProbeResult(
                    name=name,
                    ok=False,
                    detail=err.__class__.__name__,
                )
            probe_details[name] = probe_res.model_dump()
            if probe_res.ok:
                return adapter

        raise ExecError(
            "no worker adapter available",
            details={"probes": probe_details},
        )

    async def dispatch_with_fallback(
        self,
        task: TaskPackage,
        *,
        max_infra_retries: int = 3,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> tuple[WorkerAdapter, DispatchHandle]:
        """Dispatch task with exponential backoff on infra failures and fallback to next adapter."""
        excluded: set[str] = set()

        while True:
            adapter = await self.select(exclude=excluded, preferred=task.tool_id)
            attempt = 0
            while True:
                attempt_num = attempt + 1
                self.attempts_log.append(
                    f"{adapter.name}: dispatch attempt {attempt_num}"
                )
                try:
                    handle = await adapter.dispatch(task)
                    self.attempts_log.append(f"{adapter.name}: dispatch succeeded")
                    return adapter, handle
                except Exception as exc:
                    # Check for QUOTA
                    is_quota = False
                    if isinstance(exc, GladronError):
                        fc = exc.details.get("failure_class")
                        if fc in ("QUOTA", FailureClass.QUOTA):
                            is_quota = True
                    if not is_quota:
                        exc_msg = str(exc).lower()
                        if "quota" in exc_msg or "429" in exc_msg:
                            is_quota = True

                    if is_quota:
                        self.attempts_log.append(
                            f"{adapter.name}: QUOTA failure: {exc}"
                        )
                        raise ExecError(
                            str(exc),
                            details={"failure_class": "QUOTA"},
                        ) from exc

                    self.attempts_log.append(
                        f"{adapter.name}: attempt {attempt_num} failed: {exc}"
                    )

                    if attempt < max_infra_retries:
                        backoff = float(2**attempt)
                        self.attempts_log.append(
                            f"{adapter.name}: backoff sleep {backoff}s before retry"
                        )
                        await sleep(backoff)
                        attempt += 1
                    else:
                        self.attempts_log.append(
                            f"{adapter.name}: retries exhausted, excluding and falling back"
                        )
                        excluded.add(adapter.name)
                        break
