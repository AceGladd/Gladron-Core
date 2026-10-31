"""Comprehensive test suite for strategy telemetry storage, metrics, and comparisons."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import NotFoundError, ValidationFailure
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.memory.brain_store import make_brain_for
from app.memory.telemetry import (
    MIN_SAMPLE_FOR_COMPARISON,
    LadderStats,
    TelemetryStore,
    TemplateComparison,
    TemplateStats,
)

logger = logging.getLogger(__name__)

PID: str = "1234567890abcdef1234567890abcdef"


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """In-memory SQLite database session factory initialized with project."""
    db_file = tmp_path / "test_telemetry.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        p = models_core.Project(
            id=PID,
            name="Telemetry Test Project",
            target_repo_path=str(tmp_path / "repo"),
        )
        s.add(p)
    yield factory
    engine.dispose()


def test_record_attempt_creates_row_and_jsonl(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify record_attempt creates exactly one database row and appends one line to JSONL."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    row_id = store.record_attempt(
        PID,
        "mod-01",
        1,
        template_version="v1.0",
        ladder_level=2,
        sections={"invariants": 120, "rules": 80},
        adapter="agy_headless",
        tokens_in=200,
        tokens_out=150,
    )
    assert isinstance(row_id, str)
    assert len(row_id) == 32

    # Check database row
    with session_scope(db_session_factory) as session:
        rows = session.query(models_ext.StrategyOutcome).all()
        assert len(rows) == 1
        r = rows[0]
        assert r.id == row_id
        assert r.project_id == PID
        assert r.module_id == "mod-01"
        assert r.attempt_number == 1
        assert r.template_version == "v1.0"
        assert r.ladder_level == 2
        assert r.adapter == "agy_headless"
        assert r.tokens_in == 200
        assert r.tokens_out == 150
        assert r.passed is None
        assert r.attempts_to_pass is None

    # Check JSONL in brain
    brain = brain_factory(PID)
    assert brain.exists("telemetry/outcomes.jsonl")
    raw_lines = brain.read_text("telemetry/outcomes.jsonl").strip().splitlines()
    assert len(raw_lines) == 1
    doc = json.loads(raw_lines[0])
    assert doc["id"] == row_id
    assert doc["attempt_number"] == 1
    assert doc["template_version"] == "v1.0"
    assert doc["ladder_level"] == 2
    assert doc["tokens_in"] == 200
    assert doc["tokens_out"] == 150
    assert doc["context_json"]["total_tokens"] == 200
    assert doc["context_json"]["sections"] == {"invariants": 120, "rules": 80}


def test_record_attempt_second_call_updates_row_and_appends_jsonl(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify second call for identical attempt updates the existing row and logs a new JSONL line."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    id1 = store.record_attempt(
        PID,
        "mod-01",
        1,
        template_version="v1.0",
        ladder_level=1,
        sections={"invariants": 100},
        adapter="initial_adapter",
        tokens_in=50,
        tokens_out=50,
    )

    id2 = store.record_attempt(
        PID,
        "mod-01",
        1,
        template_version="v1.1",
        ladder_level=2,
        sections={"invariants": 100, "rules": 50},
        adapter="updated_adapter",
        tokens_in=150,
        tokens_out=100,
    )
    assert id1 == id2

    with session_scope(db_session_factory) as session:
        rows = session.query(models_ext.StrategyOutcome).all()
        assert len(rows) == 1
        r = rows[0]
        assert r.id == id1
        assert r.template_version == "v1.1"
        assert r.ladder_level == 2
        assert r.adapter == "updated_adapter"
        assert r.tokens_in == 150
        assert r.tokens_out == 100

    brain = brain_factory(PID)
    raw_lines = brain.read_text("telemetry/outcomes.jsonl").strip().splitlines()
    assert len(raw_lines) == 2
    doc2 = json.loads(raw_lines[1])
    assert doc2["id"] == id1
    assert doc2["template_version"] == "v1.1"
    assert doc2["ladder_level"] == 2


def test_record_attempt_validation_errors(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify bounds validation on attempt_number, ladder_level, and token quantities."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    # attempt_number bounds (1..100)
    with pytest.raises(ValidationFailure, match="attempt_number"):
        store.record_attempt(PID, "m", 0, template_version="v1", ladder_level=1, sections={}, adapter=None)
    with pytest.raises(ValidationFailure, match="attempt_number"):
        store.record_attempt(PID, "m", 101, template_version="v1", ladder_level=1, sections={}, adapter=None)

    # ladder_level bounds (1..5)
    with pytest.raises(ValidationFailure, match="ladder_level"):
        store.record_attempt(PID, "m", 1, template_version="v1", ladder_level=0, sections={}, adapter=None)
    with pytest.raises(ValidationFailure, match="ladder_level"):
        store.record_attempt(PID, "m", 1, template_version="v1", ladder_level=6, sections={}, adapter=None)

    # negative tokens
    with pytest.raises(ValidationFailure, match="non-negative"):
        store.record_attempt(
            PID, "m", 1, template_version="v1", ladder_level=1, sections={}, adapter=None, tokens_in=-1
        )
    with pytest.raises(ValidationFailure, match="non-negative"):
        store.record_attempt(
            PID, "m", 1, template_version="v1", ladder_level=1, sections={}, adapter=None, tokens_out=-5
        )

    # negative section token counts
    with pytest.raises(ValidationFailure, match="section token count"):
        store.record_attempt(
            PID,
            "m",
            1,
            template_version="v1",
            ladder_level=1,
            sections={"bad_sec": -10},
            adapter=None,
        )


def test_context_json_shape_and_sorting(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify context_json contains sorted section names and correct total_tokens."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    unsorted_sections = {
        "z_section": 50,
        "a_section": 10,
        "m_section": 40,
    }
    store.record_attempt(
        PID,
        "m",
        1,
        template_version="v1",
        ladder_level=1,
        sections=unsorted_sections,
        adapter=None,
    )

    with session_scope(db_session_factory) as session:
        r = session.query(models_ext.StrategyOutcome).one()
        context_json = r.context_json
        assert context_json["total_tokens"] == 100
        sections_dict = context_json["sections"]
        assert list(sections_dict.keys()) == ["a_section", "m_section", "z_section"]


def test_mark_attempt(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify mark_attempt updates passed status and raises NotFoundError on unknown attempt."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    store.record_attempt(PID, "m", 1, template_version="v1", ladder_level=1, sections={}, adapter=None)

    store.mark_attempt(PID, "m", 1, passed=True)
    with session_scope(db_session_factory) as session:
        r = session.query(models_ext.StrategyOutcome).one()
        assert r.passed is True

    store.mark_attempt(PID, "m", 1, passed=False)
    with session_scope(db_session_factory) as session:
        r = session.query(models_ext.StrategyOutcome).one()
        assert r.passed is False

    with pytest.raises(NotFoundError, match="StrategyOutcome not found"):
        store.mark_attempt(PID, "m", 2, passed=True)
    with pytest.raises(NotFoundError, match="StrategyOutcome not found"):
        store.mark_attempt(PID, "unknown_module", 1, passed=True)


def test_finalize_pass_case(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify finalize pass case updates flags and assigns attempts_to_pass to all rows."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    store.record_attempt(PID, "m_pass", 1, template_version="v1", ladder_level=1, sections={}, adapter=None)
    store.record_attempt(PID, "m_pass", 2, template_version="v1", ladder_level=2, sections={}, adapter=None)
    store.record_attempt(PID, "m_pass", 3, template_version="v1", ladder_level=3, sections={}, adapter=None)

    count = store.finalize(PID, "m_pass", passed=True, attempts_to_pass=3)
    assert count == 3

    with session_scope(db_session_factory) as session:
        rows = (
            session.query(models_ext.StrategyOutcome)
            .filter(models_ext.StrategyOutcome.module_id == "m_pass")
            .order_by(models_ext.StrategyOutcome.attempt_number.asc())
            .all()
        )
        assert len(rows) == 3
        # Attempts 1 and 2 are False, highest attempt (3) is True
        assert rows[0].passed is False
        assert rows[1].passed is False
        assert rows[2].passed is True
        # All rows have attempts_to_pass set to 3
        assert rows[0].attempts_to_pass == 3
        assert rows[1].attempts_to_pass == 3
        assert rows[2].attempts_to_pass == 3


def test_finalize_fail_case(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify finalize fail case sets NULL passed flags to False and leaves attempts_to_pass as NULL."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    store.record_attempt(PID, "m_fail", 1, template_version="v1", ladder_level=1, sections={}, adapter=None)
    store.record_attempt(PID, "m_fail", 2, template_version="v1", ladder_level=2, sections={}, adapter=None)

    count = store.finalize(PID, "m_fail", passed=False, attempts_to_pass=None)
    assert count == 2

    with session_scope(db_session_factory) as session:
        rows = (
            session.query(models_ext.StrategyOutcome)
            .filter(models_ext.StrategyOutcome.module_id == "m_fail")
            .all()
        )
        assert len(rows) == 2
        for r in rows:
            assert r.passed is False
            assert r.attempts_to_pass is None


def test_finalize_validation_and_unknown_module(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify validation on finalize pass arguments and graceful 0 return on unknown module."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    # passed=True requires attempts_to_pass >= 1
    with pytest.raises(ValidationFailure, match="attempts_to_pass must be an integer >= 1"):
        store.finalize(PID, "m", passed=True, attempts_to_pass=None)
    with pytest.raises(ValidationFailure, match="attempts_to_pass must be an integer >= 1"):
        store.finalize(PID, "m", passed=True, attempts_to_pass=0)
    with pytest.raises(ValidationFailure, match="attempts_to_pass must be an integer >= 1"):
        store.finalize(PID, "m", passed=True, attempts_to_pass=-2)

    # Unknown module returns 0 rows updated
    assert store.finalize(PID, "nonexistent_module", passed=False, attempts_to_pass=None) == 0
    assert store.finalize(PID, "nonexistent_module", passed=True, attempts_to_pass=1) == 0


def test_by_template_exact_means(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify aggregated metrics per template version across synthetic modules."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    # Template v1:
    # Module m1: 2 attempts, passed at attempt 2 (tokens: (100+50) + (100+50) = 300)
    store.record_attempt(
        PID, "m1", 1, template_version="v1", ladder_level=1, sections={}, adapter=None,
        tokens_in=100, tokens_out=50,
    )
    store.record_attempt(
        PID, "m1", 2, template_version="v1", ladder_level=2, sections={}, adapter=None,
        tokens_in=100, tokens_out=50,
    )
    store.finalize(PID, "m1", passed=True, attempts_to_pass=2)

    # Module m2: 4 attempts, passed at attempt 4 (tokens: 4 * (200+100) = 1200)
    for a in range(1, 5):
        store.record_attempt(
            PID, "m2", a, template_version="v1", ladder_level=1, sections={}, adapter=None,
            tokens_in=200, tokens_out=100,
        )
    store.finalize(PID, "m2", passed=True, attempts_to_pass=4)

    # Module m3: 1 attempt, failed (tokens: 150)
    store.record_attempt(
        PID, "m3", 1, template_version="v1", ladder_level=1, sections={}, adapter=None,
        tokens_in=100, tokens_out=50,
    )
    store.finalize(PID, "m3", passed=False, attempts_to_pass=None)

    # For v1:
    # distinct modules = 3 (m1, m2, m3)
    # passed modules = 2 (m1, m2)
    # mean_attempts_to_pass = (2 + 4) / 2 = 3.0
    # total tokens across 7 attempt rows = 300 + 1200 + 150 = 1650
    # mean_tokens = 1650 / 7 = 235.71428571428572

    # Template v2:
    # Module m4: 1 attempt, passed (tokens: 50+50 = 100)
    store.record_attempt(
        PID, "m4", 1, template_version="v2", ladder_level=1, sections={}, adapter=None,
        tokens_in=50, tokens_out=50,
    )
    store.finalize(PID, "m4", passed=True, attempts_to_pass=1)

    stats = store.by_template(PID)
    assert len(stats) == 2
    s_v1, s_v2 = stats[0], stats[1]
    assert isinstance(s_v1, TemplateStats)
    assert isinstance(s_v2, TemplateStats)

    assert s_v1.template_version == "v1"
    assert s_v1.modules == 3
    assert s_v1.passed_modules == 2
    assert s_v1.mean_attempts_to_pass == pytest.approx(3.0)
    assert s_v1.mean_tokens == pytest.approx(1650 / 7)

    assert s_v2.template_version == "v2"
    assert s_v2.modules == 1
    assert s_v2.passed_modules == 1
    assert s_v2.mean_attempts_to_pass == pytest.approx(1.0)
    assert s_v2.mean_tokens == pytest.approx(100.0)


def test_by_ladder_level_rates(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify escalation ladder level pass rates rounded to 4 decimals."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    # Level 1: 3 attempts, 1 passed -> 1/3 = 0.3333
    store.record_attempt(PID, "m1", 1, template_version="v1", ladder_level=1, sections={}, adapter=None)
    store.mark_attempt(PID, "m1", 1, passed=False)

    store.record_attempt(PID, "m2", 1, template_version="v1", ladder_level=1, sections={}, adapter=None)
    store.mark_attempt(PID, "m2", 1, passed=False)

    store.record_attempt(PID, "m3", 1, template_version="v1", ladder_level=1, sections={}, adapter=None)
    store.mark_attempt(PID, "m3", 1, passed=True)

    # Level 3: 2 attempts, 2 passed -> 2/2 = 1.0
    store.record_attempt(PID, "m4", 1, template_version="v1", ladder_level=3, sections={}, adapter=None)
    store.mark_attempt(PID, "m4", 1, passed=True)

    store.record_attempt(PID, "m5", 1, template_version="v1", ladder_level=3, sections={}, adapter=None)
    store.mark_attempt(PID, "m5", 1, passed=True)

    ladder_stats = store.by_ladder_level(PID)
    # Only levels 1 and 3 are present
    assert len(ladder_stats) == 2
    l1, l3 = ladder_stats[0], ladder_stats[1]
    assert isinstance(l1, LadderStats)
    assert isinstance(l3, LadderStats)

    assert l1.ladder_level == 1
    assert l1.attempts == 3
    assert l1.passes == 1
    assert l1.pass_rate == 0.3333

    assert l3.ladder_level == 3
    assert l3.attempts == 2
    assert l3.passes == 2
    assert l3.pass_rate == 1.0


def test_compare_templates(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify compare_templates enforces MIN_SAMPLE_FOR_COMPARISON and calculates difference."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    assert MIN_SAMPLE_FOR_COMPARISON == 10
    # Record 9 passed modules for template "t1" and 10 for "t2" -> returns None (<10 for t1)
    for i in range(1, 10):
        mod = f"t1_mod_{i}"
        store.record_attempt(
            PID, mod, 1, template_version="t1", ladder_level=1, sections={}, adapter=None
        )
        store.finalize(PID, mod, passed=True, attempts_to_pass=2)

    for i in range(1, 11):
        mod = f"t2_mod_{i}"
        store.record_attempt(
            PID, mod, 1, template_version="t2", ladder_level=1, sections={}, adapter=None
        )
        store.finalize(PID, mod, passed=True, attempts_to_pass=1)

    assert store.compare_templates(PID, "t1", "t2") is None

    # Now add the 10th passed module to t1 with attempts_to_pass=2
    store.record_attempt(
        PID, "t1_mod_10", 1, template_version="t1", ladder_level=1, sections={}, adapter=None
    )
    store.finalize(PID, "t1_mod_10", passed=True, attempts_to_pass=2)

    comp = store.compare_templates(PID, "t1", "t2")
    assert comp is not None
    assert isinstance(comp, TemplateComparison)
    assert comp.a == "t1"
    assert comp.b == "t2"
    assert comp.modules_a == 10
    assert comp.modules_b == 10
    assert comp.mean_attempts_a == pytest.approx(2.0)
    assert comp.mean_attempts_b == pytest.approx(1.0)
    # difference = mean_attempts_b - mean_attempts_a = 1.0 - 2.0 = -1.0
    assert comp.difference == pytest.approx(-1.0)


def test_export_rows_ordering_and_clamp(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify export_rows orders newest first and clamps limit to [1, 5000]."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    for i in range(1, 6):
        store.record_attempt(
            PID,
            f"mod_{i}",
            1,
            template_version="v1",
            ladder_level=1,
            sections={},
            adapter="cli",
            tokens_in=i * 10,
        )

    # Limit clamp lower bound (<1 becomes 1)
    rows_one = store.export_rows(PID, limit=0)
    assert len(rows_one) == 1
    assert rows_one[0]["module_id"] == "mod_5"

    # Default limit returns all 5
    all_rows = store.export_rows(PID)
    assert len(all_rows) == 5
    # Newest first
    module_ids = [r["module_id"] for r in all_rows]
    assert module_ids == ["mod_5", "mod_4", "mod_3", "mod_2", "mod_1"]

    # Limit clamp upper bound (>5000)
    rows_clamped = store.export_rows(PID, limit=10000)
    assert len(rows_clamped) == 5


def test_secret_redaction_in_jsonl(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify secrets inside adapter or section names are redacted in the brain JSONL log."""
    brain_factory = make_brain_for(tmp_path / "brains")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    secret_adapter = "adapter-sk-1234567890abcdef1234567890"
    secret_section = "sec-AKIA1234567890123456"

    store.record_attempt(
        PID,
        "m_secret",
        1,
        template_version="v1",
        ladder_level=1,
        sections={secret_section: 100},
        adapter=secret_adapter,
    )

    brain = brain_factory(PID)
    content = brain.read_text("telemetry/outcomes.jsonl")
    assert "[REDACTED]" in content
    assert "sk-1234567890abcdef1234567890" not in content
    assert "AKIA1234567890123456" not in content


def test_no_side_effects(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify TelemetryStore never modifies rules/templates, and exposes no rewriting methods."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)
    initial_rules = brain.read_text("Rules.md")
    store = TelemetryStore(db_session_factory, brain_for=brain_factory)

    # Full record/finalize cycle
    store.record_attempt(
        PID, "m_cycle", 1, template_version="v1", ladder_level=1, sections={"sec": 50}, adapter=None
    )
    store.record_attempt(
        PID, "m_cycle", 2, template_version="v1", ladder_level=2, sections={"sec": 50}, adapter=None
    )
    store.finalize(PID, "m_cycle", passed=True, attempts_to_pass=2)

    # rule_proposals table is empty
    with session_scope(db_session_factory) as session:
        proposals_count = session.query(models_ext.RuleProposal).count()
        assert proposals_count == 0

    # Rules.md is unchanged
    assert brain.read_text("Rules.md") == initial_rules

    # Verify no disallowed method names on TelemetryStore
    forbidden_tokens = ("rewrite", "update_template", "set_template", "apply")
    for attr in dir(TelemetryStore):
        if not attr.startswith("_"):
            for token in forbidden_tokens:
                assert token not in attr.lower(), f"Forbidden method name found: {attr}"
