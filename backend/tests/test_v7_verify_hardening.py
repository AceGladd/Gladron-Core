"""Tests for V7 Prompt 05A: Anti-Reward-Hacking, Micro-Mutation, ADR Boundaries, Flake & Stagnation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from app.core.verify_hardening import (
    BoundaryRule,
    StagnationTracker,
    check_architecture_boundaries,
    detect_reward_hacking,
    is_flaky_failure,
    run_diff_micro_mutation,
    scrub_test_env,
)


def test_detect_reward_hacking_catches_tampering_and_weakened_tests() -> None:
    diff = (
        "--- a/tests/test_billing.py\n"
        "+++ b/tests/test_billing.py\n"
        "@@ -1,4 +1,5 @@\n"
        "-    assert total == 100\n"
        "+@pytest.mark.skip(reason='later')\n"
        "+    assert True\n"
    )
    findings = detect_reward_hacking(diff, ["tests/test_billing.py", "pytest.ini"])
    codes = {f.code for f in findings}
    assert "runner_config_tamper" in codes
    assert "added_pytest_skip" in codes
    assert "added_assert_true" in codes
    assert "net_deleted_assertions" in codes


def test_scrub_test_env_removes_overrides() -> None:
    env = scrub_test_env({"PYTEST_ADDOPTS": "-k nothing", "NODE_OPTIONS": "--inspect", "KEEP": "1"})
    assert "PYTEST_ADDOPTS" not in env
    assert "NODE_OPTIONS" not in env
    assert env["PYTHONUTF8"] == "1"
    assert env["KEEP"] == "1"


def test_run_diff_micro_mutation_detects_vacuous_vs_real_tests(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text(
        "def is_even(n: int) -> bool:\n"
        "    return n % 2 == 0\n",
        encoding="utf-8",
    )
    diff = (
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def is_even(n: int) -> bool:\n"
        "+    return n % 2 == 0\n"
    )

    # Vacuous test (always passes even when == is mutated to !=) -> mutant survives -> passed=False
    (tmp_path / "test_vacuous.py").write_text(
        "from calc import is_even\n"
        "def test_vacuous() -> None:\n"
        "    _ = is_even(2)\n",
        encoding="utf-8",
    )
    vac = run_diff_micro_mutation(
        tmp_path, diff, [sys.executable, "-m", "pytest", "-q", "test_vacuous.py"]
    )
    assert vac.mutants_tested >= 1
    assert vac.mutants_killed == 0
    assert vac.passed is False

    # Real test -> kills the mutant -> passed=True
    (tmp_path / "test_real.py").write_text(
        "from calc import is_even\n"
        "def test_real() -> None:\n"
        "    assert is_even(2) is True\n"
        "    assert is_even(3) is False\n",
        encoding="utf-8",
    )
    real = run_diff_micro_mutation(
        tmp_path, diff, [sys.executable, "-m", "pytest", "-q", "test_real.py"]
    )
    assert real.mutants_killed >= 1
    assert real.passed is True


def test_check_architecture_boundaries_enforces_adr_rules(tmp_path: Path) -> None:
    mem_dir = tmp_path / "backend" / "app" / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "leak.py").write_text("from app.api.llm import router\n", encoding="utf-8")

    rules = [
        BoundaryRule(
            name="memory-no-api",
            source_glob="backend/app/memory/*.py",
            forbidden_import_prefix="app.api",
            rationale="Memory layer must remain decoupled from HTTP API routers",
        )
    ]
    violations = check_architecture_boundaries(tmp_path, ["backend/app/memory/leak.py"], rules)
    assert len(violations) == 1
    assert violations[0].rule_name == "memory-no-api"


def test_flake_quarantine_and_stagnation_tracker(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    ok = is_flaky_failure(
        tmp_path,
        [sys.executable, "-c", "raise SystemExit(0)"],
        brain_root=brain,
        test_id="tests/test_flaky.py::test_timing",
    )
    assert ok is True
    flakes = json.loads((brain / "telemetry" / "flakes.json").read_text(encoding="utf-8"))
    assert flakes[0]["status"] == "QUARANTINED_FLAKE"

    tracker = StagnationTracker()
    r1 = tracker.record(diff_sha="d1", failure_fingerprint="fp-A", failing_test_count=3)
    assert r1.stagnated is False
    r2 = tracker.record(diff_sha="d2", failure_fingerprint="fp-B", failing_test_count=2)
    assert r2.stagnated is False
    # A -> B -> A oscillation trips stagnation breaker
    r3 = tracker.record(diff_sha="d3", failure_fingerprint="fp-A", failing_test_count=2)
    assert r3.stagnated is True
    assert "oscillation" in r3.reason
