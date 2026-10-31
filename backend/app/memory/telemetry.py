"""Telemetry store for strategy outcomes, prompt templates, and ladder level statistics.

The TelemetryStore has NO method that changes templates, prompts, rules or the ladder
and never creates proposals.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import to_iso_z
from app.db import models_ext
from app.db.session import session_scope
from app.memory.brain_store import BrainStore

logger = logging.getLogger(__name__)

MIN_SAMPLE_FOR_COMPARISON: Final[int] = 10

__all__ = [
    "MIN_SAMPLE_FOR_COMPARISON",
    "LadderStats",
    "TelemetryStore",
    "TemplateComparison",
    "TemplateStats",
]


@dataclass(frozen=True, slots=True)
class TemplateStats:
    """Aggregated outcome metrics for a prompt template version."""

    template_version: str
    modules: int
    passed_modules: int
    mean_attempts_to_pass: float | None
    mean_tokens: float


@dataclass(frozen=True, slots=True)
class LadderStats:
    """Pass-rate statistics for an attempt escalation ladder level."""

    ladder_level: int
    attempts: int
    passes: int
    pass_rate: float


@dataclass(frozen=True, slots=True)
class TemplateComparison:
    """Statistical comparison between two prompt template versions."""

    a: str
    b: str
    modules_a: int
    modules_b: int
    mean_attempts_a: float
    mean_attempts_b: float
    difference: float


class TelemetryStore:
    """Strategy telemetry store recording attempts, outcomes, and template benchmarks.

    The class has NO method that changes templates, prompts, rules or the ladder and never creates proposals.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        brain_for: Callable[[str], BrainStore],
    ) -> None:
        self._session_factory = session_factory
        self._brain_for = brain_for

    def record_attempt(
        self,
        project_id: str,
        module_id: str,
        attempt_number: int,
        *,
        template_version: str,
        ladder_level: int,
        sections: Mapping[str, int],
        adapter: str | None,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> str:
        """Record or update a strategy outcome attempt row and log JSONL line to brain."""
        if not (1 <= attempt_number <= 100):
            msg = f"attempt_number must be between 1 and 100, got {attempt_number}"
            raise ValidationFailure(msg)
        if not (1 <= ladder_level <= 5):
            msg = f"ladder_level must be between 1 and 5, got {ladder_level}"
            raise ValidationFailure(msg)
        if tokens_in < 0 or tokens_out < 0:
            msg = f"tokens_in and tokens_out must be non-negative, got in={tokens_in}, out={tokens_out}"
            raise ValidationFailure(msg)
        for sec_name, count in sections.items():
            if count < 0:
                msg = f"section token count must be non-negative, got '{sec_name}': {count}"
                raise ValidationFailure(msg)

        sorted_sections = {k: sections[k] for k in sorted(sections.keys())}
        total_tokens = sum(sorted_sections.values())
        context_json: dict[str, object] = {
            "sections": sorted_sections,
            "total_tokens": total_tokens,
        }

        with session_scope(self._session_factory) as session:
            existing = (
                session.query(models_ext.StrategyOutcome)
                .filter(
                    models_ext.StrategyOutcome.project_id == project_id,
                    models_ext.StrategyOutcome.module_id == module_id,
                    models_ext.StrategyOutcome.attempt_number == attempt_number,
                )
                .one_or_none()
            )
            if existing is not None:
                existing.template_version = template_version
                existing.ladder_level = ladder_level
                existing.context_json = context_json
                existing.adapter = adapter
                existing.tokens_in = tokens_in
                existing.tokens_out = tokens_out
                row_id = existing.id
            else:
                row = models_ext.StrategyOutcome(
                    project_id=project_id,
                    module_id=module_id,
                    attempt_number=attempt_number,
                    template_version=template_version,
                    ladder_level=ladder_level,
                    context_json=context_json,
                    adapter=adapter,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                )
                session.add(row)
                session.flush()
                row_id = row.id

        log_payload = {
            "adapter": adapter,
            "attempt_number": attempt_number,
            "context_json": context_json,
            "id": row_id,
            "ladder_level": ladder_level,
            "module_id": module_id,
            "project_id": project_id,
            "template_version": template_version,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
        }
        jsonl_line = json.dumps(log_payload, sort_keys=True) + "\n"
        brain = self._brain_for(project_id)
        brain.append_text("telemetry/outcomes.jsonl", jsonl_line)
        return row_id

    def mark_attempt(
        self,
        project_id: str,
        module_id: str,
        attempt_number: int,
        *,
        passed: bool,
    ) -> None:
        """Mark an individual attempt's pass status."""
        with session_scope(self._session_factory) as session:
            row = (
                session.query(models_ext.StrategyOutcome)
                .filter(
                    models_ext.StrategyOutcome.project_id == project_id,
                    models_ext.StrategyOutcome.module_id == module_id,
                    models_ext.StrategyOutcome.attempt_number == attempt_number,
                )
                .one_or_none()
            )
            if row is None:
                msg = (
                    f"StrategyOutcome not found for project {project_id}, "
                    f"module {module_id}, attempt {attempt_number}"
                )
                raise NotFoundError(msg)
            row.passed = passed

    def finalize(
        self,
        project_id: str,
        module_id: str,
        *,
        passed: bool,
        attempts_to_pass: int | None,
    ) -> int:
        """Finalize all attempts for a module after build or resolution completion."""
        if passed and (attempts_to_pass is None or attempts_to_pass < 1):
            msg = "attempts_to_pass must be an integer >= 1 when passed is True"
            raise ValidationFailure(msg)

        with session_scope(self._session_factory) as session:
            rows = (
                session.query(models_ext.StrategyOutcome)
                .filter(
                    models_ext.StrategyOutcome.project_id == project_id,
                    models_ext.StrategyOutcome.module_id == module_id,
                )
                .all()
            )
            if not rows:
                return 0

            if passed:
                max_attempt = max(r.attempt_number for r in rows)
                for r in rows:
                    r.passed = r.attempt_number == max_attempt
                    r.attempts_to_pass = attempts_to_pass
                return len(rows)

            updated = 0
            for r in rows:
                if r.passed is None:
                    r.passed = False
                    updated += 1
            return updated

    def by_template(self, project_id: str) -> list[TemplateStats]:
        """Aggregate attempt counts, pass metrics, and token usage by template version."""
        with session_scope(self._session_factory) as session:
            rows = (
                session.query(models_ext.StrategyOutcome)
                .filter(models_ext.StrategyOutcome.project_id == project_id)
                .all()
            )

        grouped: dict[str, list[models_ext.StrategyOutcome]] = {}
        for r in rows:
            grouped.setdefault(r.template_version, []).append(r)

        results: list[TemplateStats] = []
        for version in sorted(grouped.keys()):
            v_rows = grouped[version]
            distinct_modules = {r.module_id for r in v_rows if r.module_id is not None}
            modules_count = len(distinct_modules)

            passed_module_ids = {
                r.module_id
                for r in v_rows
                if r.module_id is not None and r.passed is True
            }
            passed_modules_count = len(passed_module_ids)

            if passed_modules_count == 0:
                mean_attempts: float | None = None
            else:
                attempts_by_module: dict[str, int] = {}
                for r in v_rows:
                    if (
                        r.module_id is not None
                        and r.module_id in passed_module_ids
                        and r.attempts_to_pass is not None
                    ):
                        attempts_by_module[r.module_id] = r.attempts_to_pass
                if attempts_by_module:
                    mean_attempts = sum(attempts_by_module.values()) / len(attempts_by_module)
                else:
                    mean_attempts = None

            if not v_rows:
                mean_tokens = 0.0
            else:
                total_tokens = sum(r.tokens_in + r.tokens_out for r in v_rows)
                mean_tokens = float(total_tokens / len(v_rows))

            results.append(
                TemplateStats(
                    template_version=version,
                    modules=modules_count,
                    passed_modules=passed_modules_count,
                    mean_attempts_to_pass=mean_attempts,
                    mean_tokens=mean_tokens,
                )
            )
        return results

    def by_ladder_level(self, project_id: str) -> list[LadderStats]:
        """Compute pass rates for escalation ladder levels present in data."""
        with session_scope(self._session_factory) as session:
            rows = (
                session.query(models_ext.StrategyOutcome)
                .filter(models_ext.StrategyOutcome.project_id == project_id)
                .all()
            )

        grouped_ladder: dict[int, list[models_ext.StrategyOutcome]] = {}
        for r in rows:
            if 1 <= r.ladder_level <= 5:
                grouped_ladder.setdefault(r.ladder_level, []).append(r)

        results: list[LadderStats] = []
        for level in sorted(grouped_ladder.keys()):
            l_rows = grouped_ladder[level]
            attempts = len(l_rows)
            passes = sum(1 for r in l_rows if r.passed is True)
            pass_rate = round(passes / attempts, 4) if attempts > 0 else 0.0
            results.append(
                LadderStats(
                    ladder_level=level,
                    attempts=attempts,
                    passes=passes,
                    pass_rate=pass_rate,
                )
            )
        return results

    def compare_templates(
        self,
        project_id: str,
        a: str,
        b: str,
    ) -> TemplateComparison | None:
        """Compare mean attempts to pass between two prompt templates with minimum sample sizes."""
        stats_list = self.by_template(project_id)
        stats_by_ver = {s.template_version: s for s in stats_list}
        stats_a = stats_by_ver.get(a)
        stats_b = stats_by_ver.get(b)

        if stats_a is None or stats_b is None:
            return None
        if (
            stats_a.passed_modules < MIN_SAMPLE_FOR_COMPARISON
            or stats_b.passed_modules < MIN_SAMPLE_FOR_COMPARISON
        ):
            return None
        if stats_a.mean_attempts_to_pass is None or stats_b.mean_attempts_to_pass is None:
            return None

        diff = stats_b.mean_attempts_to_pass - stats_a.mean_attempts_to_pass
        return TemplateComparison(
            a=a,
            b=b,
            modules_a=stats_a.modules,
            modules_b=stats_b.modules,
            mean_attempts_a=stats_a.mean_attempts_to_pass,
            mean_attempts_b=stats_b.mean_attempts_to_pass,
            difference=diff,
        )

    def export_rows(
        self,
        project_id: str,
        *,
        limit: int = 1000,
    ) -> list[dict[str, object]]:
        """Export raw telemetry rows ordered newest first, clamped to [1, 5000]."""
        clamped_limit = max(1, min(5000, limit))
        with session_scope(self._session_factory) as session:
            rows = (
                session.query(models_ext.StrategyOutcome)
                .filter(models_ext.StrategyOutcome.project_id == project_id)
                .order_by(
                    models_ext.StrategyOutcome.created_at.desc(),
                    models_ext.StrategyOutcome.id.desc(),
                )
                .limit(clamped_limit)
                .all()
            )
            return [
                {
                    "id": r.id,
                    "project_id": r.project_id,
                    "module_id": r.module_id,
                    "attempt_number": r.attempt_number,
                    "template_version": r.template_version,
                    "ladder_level": r.ladder_level,
                    "context_json": r.context_json,
                    "adapter": r.adapter,
                    "tokens_in": r.tokens_in,
                    "tokens_out": r.tokens_out,
                    "attempts_to_pass": r.attempts_to_pass,
                    "passed": r.passed,
                    "created_at": to_iso_z(r.created_at),
                    "updated_at": to_iso_z(r.updated_at),
                }
                for r in rows
            ]
