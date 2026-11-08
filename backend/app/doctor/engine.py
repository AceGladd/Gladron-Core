"""Doctor diagnostic engine, data structures, and report formatters (M12.1)."""

from __future__ import annotations

import json
import logging
import platform
import shutil
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import DataDirs, Settings
from app.core.errors import ConfigError, ExecError, ValidationFailure
from app.core.ids import to_iso_z, utcnow
from app.core.redactor import get_redactor
from app.core.safe_exec import safe_run

logger = logging.getLogger(__name__)


class CheckStatus(StrEnum):
    """Execution status outcome of a diagnostic check."""

    OK = "OK"
    WARN = "WARN"
    FAIL = "FAIL"


@dataclass(frozen=True, slots=True)
class FixAction:
    """Remediation action associated with a failed or warning check."""

    description: str
    command: str
    reversible: bool
    apply: Callable[[], str] | None


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Outcome of running an individual diagnostic check."""

    id: str
    title: str
    group: str
    status: CheckStatus
    cause: str
    fix: FixAction | None = None
    data: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        redactor = get_redactor()
        redacted_cause = redactor.redact(self.cause)
        collapsed_cause = " ".join(redacted_cause.split())[:200]
        object.__setattr__(self, "cause", collapsed_cause)

        redacted_data: dict[str, object] = {}
        for k, v in self.data.items():
            safe_key = str(redactor.redact(k) if isinstance(k, str) else k)
            redacted_data[safe_key] = redactor.redact_obj(v)
        object.__setattr__(self, "data", redacted_data)


@dataclass(frozen=True, slots=True)
class ToolOutput:
    """Subprocess execution output returned by a ToolRunner."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool


ToolRunner = Callable[[Sequence[str], float], ToolOutput]


def default_tool_runner(args: Sequence[str], timeout_s: float) -> ToolOutput:
    """Execute an external command bounded by output limit and timeout."""
    if not args:
        return ToolOutput(127, "", "not found", False)
    if not shutil.which(args[0]) and not Path(args[0]).is_file():
        return ToolOutput(127, "", "not found", False)
    try:
        res = safe_run(
            args,
            cwd=Path.cwd(),
            timeout_s=timeout_s,
            max_output_bytes=200_000,
        )
        return ToolOutput(
            returncode=res.returncode if res.returncode is not None else -1,
            stdout=res.stdout,
            stderr=res.stderr,
            timed_out=res.timed_out,
        )
    except ExecError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return ToolOutput(127, "", "not found", False)
        return ToolOutput(1, "", str(exc), False)
    except FileNotFoundError:
        return ToolOutput(127, "", "not found", False)


@dataclass(frozen=True, slots=True)
class DoctorContext:
    """Execution context and dependency bag passed to diagnostic checks."""

    settings: Settings
    dirs: DataDirs
    repo_root: Path
    tech_lock_path: Path
    session_factory: sessionmaker[Session] | None
    project_ids: Callable[[], Sequence[str]]
    run_tool: ToolRunner = default_tool_runner
    provider_ping: Callable[[str], bool | None] | None = None
    clock: Callable[[], datetime] = utcnow
    platform_version: Callable[[], str] = platform.version


class Check(Protocol):
    """Protocol for diagnostic checks."""

    id: str
    title: str
    group: str
    quick: bool

    def run(self, ctx: DoctorContext) -> CheckResult: ...


class FunctionCheck:
    """Adapts a standalone function into a Check."""

    def __init__(
        self,
        *,
        id: str,
        title: str,
        group: str,
        quick: bool,
        fn: Callable[[DoctorContext], CheckResult],
    ) -> None:
        self.id = id
        self.title = title
        self.group = group
        self.quick = quick
        self._fn = fn

    def run(self, ctx: DoctorContext) -> CheckResult:
        return self._fn(ctx)


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """Aggregated report of all executed diagnostic checks."""

    results: tuple[CheckResult, ...]
    started_at: datetime
    finished_at: datetime

    @property
    def overall(self) -> CheckStatus:
        if any(r.status == CheckStatus.FAIL for r in self.results):
            return CheckStatus.FAIL
        if any(r.status == CheckStatus.WARN for r in self.results):
            return CheckStatus.WARN
        return CheckStatus.OK

    @property
    def counts(self) -> dict[str, int]:
        c = {"ok": 0, "warn": 0, "fail": 0}
        for r in self.results:
            key = r.status.value.lower()
            c[key] = c.get(key, 0) + 1
        return c

    def to_json(self) -> str:
        """Serialize report to canonical indented JSON with LF line endings."""
        payload: dict[str, object] = {
            "counts": self.counts,
            "finished_at": to_iso_z(self.finished_at),
            "overall": self.overall.value,
            "results": [
                {
                    "cause": r.cause,
                    "data": dict(r.data),
                    "fix": {
                        "command": r.fix.command,
                        "description": r.fix.description,
                        "reversible": r.fix.reversible,
                    }
                    if r.fix is not None
                    else None,
                    "group": r.group,
                    "id": r.id,
                    "status": r.status.value,
                    "title": r.title,
                }
                for r in self.results
            ],
            "started_at": to_iso_z(self.started_at),
        }
        return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    def to_table(self) -> str:
        """Format report into an ASCII aligned table with group/id sorted rows."""
        sorted_results = sorted(self.results, key=lambda r: (r.group, r.id))
        headers = ("STATUS", "CHECK", "CAUSE", "FIX")
        rows = [
            (
                r.status.value,
                r.id,
                r.cause,
                r.fix.command if r.fix is not None else "",
            )
            for r in sorted_results
        ]
        col_widths = [len(h) for h in headers]
        for row in rows:
            for idx, cell in enumerate(row):
                col_widths[idx] = max(col_widths[idx], len(cell))

        lines: list[str] = [
            "  ".join(headers[i].ljust(col_widths[i]) for i in range(len(headers))).rstrip(),
            "  ".join("-" * col_widths[i] for i in range(len(headers))),
        ]
        lines.extend(
            "  ".join(row[i].ljust(col_widths[i]) for i in range(len(headers))).rstrip() for row in rows
        )

        c = self.counts
        lines.append(f"Overall: {self.overall.value} ({c['ok']} ok, {c['warn']} warn, {c['fail']} fail)")
        return "\n".join(lines) + "\n"


class DoctorEngine:
    """Manages check registration, thread-bounded execution, and reporting."""

    def __init__(self, checks: Sequence[Check]) -> None:
        seen_ids: set[str] = set()
        for c in checks:
            if c.id in seen_ids:
                raise ConfigError(f"Duplicate check id: {c.id}")
            seen_ids.add(c.id)
        self._checks = tuple(checks)

    def run(
        self,
        ctx: DoctorContext,
        *,
        quick: bool = False,
        only: Collection[str] | None = None,
        timeout_s_per_check: float = 30.0,
    ) -> DoctorReport:
        """Run filtered diagnostic checks within bounded daemon threads."""
        if only is not None:
            known_ids = {c.id for c in self._checks}
            unknown = set(only) - known_ids
            if unknown:
                raise ValidationFailure(f"Unknown check ids in 'only': {sorted(unknown)}")
            selected = [c for c in self._checks if c.id in only]
        else:
            selected = list(self._checks)

        if quick:
            selected = [c for c in selected if c.quick]

        started_at = ctx.clock()
        results: list[CheckResult] = []

        for check in selected:
            result: CheckResult | None = None
            crash_exc_name: str | None = None

            def worker(target_check: Check = check) -> None:
                nonlocal result, crash_exc_name
                try:
                    result = target_check.run(ctx)
                except Exception as exc:  # a diagnostic must survive any broken check
                    crash_exc_name = type(exc).__name__
                    logger.warning("Check %s crashed: %s", target_check.id, crash_exc_name)

            t = threading.Thread(target=worker, daemon=True)
            t.start()
            t.join(timeout=timeout_s_per_check)

            if t.is_alive():
                timeout_str = (
                    f"{int(timeout_s_per_check)}s"
                    if timeout_s_per_check.is_integer()
                    else f"{timeout_s_per_check}s"
                )
                results.append(
                    CheckResult(
                        id=check.id,
                        title=check.title,
                        group=check.group,
                        status=CheckStatus.FAIL,
                        cause=f"check timed out after {timeout_str}",
                    )
                )
            elif crash_exc_name is not None:
                results.append(
                    CheckResult(
                        id=check.id,
                        title=check.title,
                        group=check.group,
                        status=CheckStatus.FAIL,
                        cause=f"check crashed: {crash_exc_name}",
                    )
                )
            elif result is not None:
                results.append(result)
            else:
                results.append(
                    CheckResult(
                        id=check.id,
                        title=check.title,
                        group=check.group,
                        status=CheckStatus.FAIL,
                        cause="check produced no result",
                    )
                )

        finished_at = ctx.clock()
        return DoctorReport(
            results=tuple(results),
            started_at=started_at,
            finished_at=finished_at,
        )


@dataclass(frozen=True, slots=True)
class FixOutcome:
    """Outcome of attempting a FixAction."""

    check_id: str
    applied: bool
    message: str


def apply_fixes(
    report: DoctorReport,
    *,
    confirm: Callable[[CheckResult], bool],
) -> list[FixOutcome]:
    """Execute confirmed reversible remediation actions for failed or warning checks."""
    outcomes: list[FixOutcome] = []
    for res in report.results:
        if res.status not in (CheckStatus.WARN, CheckStatus.FAIL):
            continue
        if res.fix is None or res.fix.apply is None:
            continue
        if not res.fix.reversible:
            continue

        if not confirm(res):
            outcomes.append(FixOutcome(check_id=res.id, applied=False, message="declined"))
            continue

        try:
            outcome_msg = res.fix.apply()
            outcomes.append(FixOutcome(check_id=res.id, applied=True, message=outcome_msg))
        except Exception as exc:
            outcomes.append(FixOutcome(check_id=res.id, applied=False, message=type(exc).__name__))

    return outcomes
