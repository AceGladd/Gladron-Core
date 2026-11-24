"""Offline 0-LLM Brain Retrieval Self-Test with negative controls and regression diffing (V8-P2)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.ids import to_iso_z
from app.core.types import FrozenModel
from app.memory.brain_store import BrainStore
from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever

__all__ = [
    "SELFTEST_LAST_FILE",
    "BrainSelfTestCase",
    "BrainSelfTestOutcome",
    "BrainSelfTestReport",
    "run_brain_selftest",
]

SELFTEST_LAST_FILE: Final[str] = "selftest-last.json"


class BrainSelfTestCase(FrozenModel):
    """Single golden positive or negative-control abstention retrieval test case."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    query: str
    expect_hit: bool = True
    expected_substring: str = ""
    is_negative_control: bool = False


class BrainSelfTestOutcome(FrozenModel):
    """Execution verdict of one Brain retrieval self-test case."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    passed: bool
    hit_count: int = Field(default=0, ge=0)
    skipped_reason: str | None = None
    truncation_loss: bool = False
    detail: str = ""


class BrainSelfTestReport(FrozenModel):
    """Aggregate retrieval self-test report with regression & negative-control tracking."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    ts_utc: str = Field(default_factory=lambda: to_iso_z(datetime.now(UTC)))
    total_cases: int = Field(default=0, ge=0)
    passed_cases: int = Field(default=0, ge=0)
    controls_missed: int = Field(default=0, ge=0)
    truncation_losses: int = Field(default=0, ge=0)
    regressed: list[str] = Field(default_factory=list)
    outcomes: list[BrainSelfTestOutcome] = Field(default_factory=list)


def _default_cases(brain: BrainStore | None = None) -> list[BrainSelfTestCase]:
    cases: list[BrainSelfTestCase] = [
        BrainSelfTestCase(
            case_id="neg_ack_tr",
            query="tamam",
            expect_hit=False,
            is_negative_control=True,
        ),
        BrainSelfTestCase(
            case_id="neg_ack_en",
            query="ok thanks",
            expect_hit=False,
            is_negative_control=True,
        ),
        BrainSelfTestCase(
            case_id="neg_unrelated",
            query="zxqvbnm_nonexistent_quantum_banana_99481",
            expect_hit=False,
            is_negative_control=True,
        ),
    ]
    if brain is not None:
        from app.memory.passage_retriever import is_private_or_untrusted_note, tokenize_bilingual

        for fname in ("Core.md", "Rules.md", "PROJECT_ANALYSIS.md", "DECISIONS.md"):
            fpath = brain.root / fname
            if not fpath.is_file():
                continue
            try:
                raw = fpath.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            if is_private_or_untrusted_note(raw):
                continue
            toks = [t for t in dict.fromkeys(tokenize_bilingual(raw)) if len(t) >= 5]
            if len(toks) >= 2:
                cases.append(
                    BrainSelfTestCase(
                        case_id=f"pos_{fpath.stem.lower()}",
                        query=" ".join(toks[:3]),
                        expect_hit=True,
                        expected_substring="",
                    )
                )
                if len(cases) >= 5:
                    break
    return cases


def _load_previous_passed_ids(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return set()
        outcomes = raw.get("outcomes", [])
        if not isinstance(outcomes, list):
            return set()
        return {
            str(item["case_id"])
            for item in outcomes
            if isinstance(item, dict) and item.get("passed") is True and "case_id" in item
        }
    except (OSError, json.JSONDecodeError, ValueError):
        return set()


def run_brain_selftest(
    *,
    brain: BrainStore,
    repo_root: Path,
    cases: Sequence[BrainSelfTestCase] | None = None,
    token_budget: int = 1_200,
    persist_baseline: bool = True,
) -> BrainSelfTestReport:
    """Run deterministic offline retrieval self-test and compare against `selftest-last.json`."""
    roots = [brain.root]
    repo_brain = repo_root / ".gladron_brain"
    if repo_brain.is_dir() and repo_brain.resolve() != brain.root.resolve():
        roots.append(repo_brain)

    retriever = PassageRetriever(brain.root / PASSAGE_INDEX_DB, roots)
    retriever.ensure_fresh_index()

    active_cases = list(cases) if cases is not None else _default_cases(brain)
    last_path = brain.root / SELFTEST_LAST_FILE
    prev_passed = _load_previous_passed_ids(last_path)

    outcomes: list[BrainSelfTestOutcome] = []
    controls_missed = 0
    truncation_losses = 0
    regressed: list[str] = []

    for case in active_cases:
        res = retriever.retrieve(case.query, max_passages=5, token_budget=token_budget)
        hit_count = len(res.passages)
        joined = "\n".join(p.text for p in res.passages).lower()

        if case.is_negative_control or not case.expect_hit:
            ok = hit_count == 0
            if not ok:
                controls_missed += 1
            detail = (
                "Abstained cleanly (0 hits)"
                if ok
                else f"False-positive leak: returned {hit_count} passage(s)"
            )
            trunc_loss = False
        else:
            has_sub = not case.expected_substring or case.expected_substring.lower() in joined
            ok = hit_count > 0 and has_sub
            trunc_loss = False
            if not ok and case.expected_substring:
                # Probe with generous budget to detect truncation loss
                wide = retriever.retrieve(case.query, max_passages=10, token_budget=20_000)
                wide_joined = "\n".join(p.text for p in wide.passages).lower()
                if case.expected_substring.lower() in wide_joined:
                    trunc_loss = True
                    truncation_losses += 1
            detail = (
                f"Matched {hit_count} passage(s)"
                if ok
                else (
                    "Truncation loss: expected text fell outside token_budget"
                    if trunc_loss
                    else f"Expected substring {case.expected_substring!r} not found in {hit_count} hits"
                )
            )

        if not ok and case.case_id in prev_passed:
            regressed.append(case.case_id)

        outcomes.append(
            BrainSelfTestOutcome(
                case_id=case.case_id,
                passed=ok,
                hit_count=hit_count,
                skipped_reason=res.skipped_reason,
                truncation_loss=trunc_loss,
                detail=detail,
            )
        )

    passed_count = sum(1 for o in outcomes if o.passed)
    overall_passed = passed_count == len(outcomes) and controls_missed == 0 and not regressed

    report = BrainSelfTestReport(
        passed=overall_passed,
        total_cases=len(outcomes),
        passed_cases=passed_count,
        controls_missed=controls_missed,
        truncation_losses=truncation_losses,
        regressed=regressed,
        outcomes=outcomes,
    )

    if persist_baseline:
        last_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = last_path.parent / f"{last_path.name}.tmp.{uuid.uuid4().hex}"
        tmp.write_text(
            json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(last_path)

    return report
