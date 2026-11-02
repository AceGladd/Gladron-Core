"""Tests for retry ladder calculations, circuit breaker predicates, and run loop ports."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import get_type_hints

from app.core import ports
from app.core.ladder import (
    TAMPER_RULES,
    AttemptSummary,
    attempts_left,
    consecutive_repeats,
    distill_lessons,
    next_ladder_level,
    policy_halt,
    resume_code_attempts,
    should_halt,
    tamper_streak,
)


def test_ladder_table_code_attempts_1_to_4() -> None:
    """Verify default ladder level progression from code attempt failure counts."""
    assert next_ladder_level(code_attempts=1) == 2
    assert next_ladder_level(code_attempts=2) == 3
    assert next_ladder_level(code_attempts=3) == 4
    assert next_ladder_level(code_attempts=4) == 5
    # Edge checks below 1 and above 4
    assert next_ladder_level(code_attempts=0) == 2
    assert next_ladder_level(code_attempts=5) == 5


def test_ladder_repeated_fingerprints_bumps_level() -> None:
    """Verify repeated failure fingerprints bump ladder level by one, capped at 5."""
    assert next_ladder_level(code_attempts=1, repeated_fingerprints=2) == 2
    assert next_ladder_level(code_attempts=1, repeated_fingerprints=3) == 3
    assert next_ladder_level(code_attempts=2, repeated_fingerprints=3) == 4
    assert next_ladder_level(code_attempts=3, repeated_fingerprints=3) == 5
    assert next_ladder_level(code_attempts=4, repeated_fingerprints=3) == 5
    assert next_ladder_level(code_attempts=4, repeated_fingerprints=10) == 5


def test_ladder_forced_level_wins() -> None:
    """Verify forced level overrides all other parameters and stays clamped to 2..5."""
    assert next_ladder_level(code_attempts=1, forced_level=4) == 4
    assert next_ladder_level(code_attempts=1, forced_level=2) == 2
    assert next_ladder_level(code_attempts=1, forced_level=5) == 5
    # Clamping out-of-range forced levels
    assert next_ladder_level(code_attempts=1, forced_level=1) == 2
    assert next_ladder_level(code_attempts=1, forced_level=9) == 5
    # Forced level wins over first_after_resume and repeated_fingerprints
    assert (
        next_ladder_level(
            code_attempts=1,
            repeated_fingerprints=5,
            forced_level=4,
            first_after_resume=True,
        )
        == 4
    )


def test_ladder_first_after_resume_sets_level_3() -> None:
    """Verify first attempt after resume uses level 3 unless forced."""
    assert next_ladder_level(code_attempts=1, first_after_resume=True) == 3
    assert next_ladder_level(code_attempts=4, first_after_resume=True) == 3
    assert (
        next_ladder_level(
            code_attempts=1,
            repeated_fingerprints=4,
            first_after_resume=True,
        )
        == 3
    )


def test_attempts_left_and_should_halt_boundaries() -> None:
    """Verify attempt limits and halt boundaries at attempt count 5."""
    assert attempts_left(0) == 5
    assert should_halt(0) is False

    assert attempts_left(1) == 4
    assert should_halt(1) is False

    assert attempts_left(4) == 1
    assert should_halt(4) is False

    assert attempts_left(5) == 0
    assert should_halt(5) is True

    assert attempts_left(6) == 0
    assert should_halt(6) is True


def test_resume_code_attempts_calculation() -> None:
    """Verify translation of human-granted resume attempts to code attempt baselines."""
    assert resume_code_attempts(3) == 2
    assert resume_code_attempts(1) == 4
    assert resume_code_attempts(5) == 0
    # Clamping boundaries
    assert resume_code_attempts(0) == 4
    assert resume_code_attempts(6) == 0


def test_consecutive_repeats_various_cases() -> None:
    """Verify calculation of trailing consecutive repeated non-empty fingerprints."""
    assert consecutive_repeats([]) == 0
    assert consecutive_repeats([""]) == 0
    assert consecutive_repeats(["   "]) == 0
    assert consecutive_repeats(["fp1"]) == 1
    assert consecutive_repeats(["fp1", "fp2"]) == 1
    assert consecutive_repeats(["fp1", "fp2", "fp2"]) == 2
    assert consecutive_repeats(["fp2", "fp2", "fp2"]) == 3
    assert consecutive_repeats(["fp1", "fp2", "fp2", ""]) == 0
    assert consecutive_repeats(["fp1", "fp2", "fp2", "   "]) == 0
    assert consecutive_repeats(["fp1", "fp2", " fp2 "]) == 2


def test_tamper_streak_and_policy_halt() -> None:
    """Verify detection of consecutive tamper attempts and circuit breaker halt trigger."""
    assert tamper_streak([]) == 0
    assert policy_halt(0) is False

    # Non-tamper rule does not count
    assert tamper_streak([{"G1_BUILD"}]) == 0

    # Tamper rule counted
    assert tamper_streak([{"G0_PROTECTED_PATH"}]) == 1
    assert policy_halt(1) is False

    # Broken streak resets trailing count
    assert tamper_streak([{"G0_PROTECTED_PATH"}, {"G1_BUILD"}]) == 0

    # Streak of 2
    assert tamper_streak([{"G1_BUILD"}, {"G0_CONFIG_TAMPER"}, {"G0_HOOK_TAMPER"}]) == 2
    assert policy_halt(2) is False

    # Streak of 3 triggers halt
    streak_3 = [
        {"G0_PROTECTED_PATH", "G1_BUILD"},
        {"G0_CONFIG_TAMPER"},
        {"G0_FROZEN_CONTRACT"},
    ]
    assert tamper_streak(streak_3) == 3
    assert policy_halt(3) is True

    # Streak of 4 stays halted
    streak_4 = [{"G0_HOOK_TAMPER"}] * 4
    assert tamper_streak(streak_4) == 4
    assert policy_halt(4) is True

    # Verify all expected tamper rule constants are present
    expected_tamper_rules = {
        "G0_PROTECTED_PATH",
        "G0_CONFIG_TAMPER",
        "G0_HOOK_TAMPER",
        "G0_FROZEN_CONTRACT",
    }
    assert expected_tamper_rules == TAMPER_RULES


def test_distill_lessons_determinism_and_content() -> None:
    """Verify lesson distillation uses root cause when present and falls back deterministically."""
    attempts = [
        AttemptSummary(
            number=1,
            top_rule_ids=("G0_PROTECTED_PATH", "G1_BUILD"),
            top_files=("app/core/auth.py", "app/api.py"),
            root_cause="Accessing forbidden path in auth module",
        ),
        AttemptSummary(
            number=2,
            top_rule_ids=("G2_TEST_FAIL", "G3_SAST", "G4_SECRETS", "G5_SCA"),
            top_files=("test_a.py", "test_b.py", "test_c.py", "test_d.py"),
            root_cause=None,
        ),
        AttemptSummary(
            number=3,
            top_rule_ids=(),
            top_files=(),
            root_cause="   ",
        ),
    ]

    lessons_1 = distill_lessons(attempts)
    lessons_2 = distill_lessons(attempts)

    assert lessons_1 == lessons_2
    assert len(lessons_1) == 3

    assert lessons_1[0].attempt == 1
    assert lessons_1[0].text == "Accessing forbidden path in auth module"

    assert lessons_1[1].attempt == 2
    # Capped at top 3 rules and top 3 files
    assert (
        lessons_1[1].text
        == "failed with G2_TEST_FAIL, G3_SAST, G4_SECRETS in test_a.py, test_b.py, test_c.py"
    )

    assert lessons_1[2].attempt == 3
    assert lessons_1[2].text == "failed with unknown rules in unknown files"


def test_distill_lessons_truncation_and_max_8() -> None:
    """Verify lessons are capped at 8 entries and each text is truncated to 300 characters."""
    long_cause = "x" * 500
    summaries = [
        AttemptSummary(number=i, root_cause=f"{i}: {long_cause}")
        for i in range(1, 12)
    ]

    lessons = distill_lessons(summaries)
    assert len(lessons) == 8

    for idx, lesson in enumerate(lessons, start=1):
        assert lesson.attempt == idx
        assert len(lesson.text) <= 300
        assert lesson.text.startswith(f"{idx}: x")


def test_ports_protocol_method_signatures() -> None:
    """Verify all 12 ports in ports.py export every required method by name."""
    expected_protocol_methods: dict[str, list[str]] = {
        "PromptPort": ["task_prompt", "fix_prompt"],
        "PreflightPort": ["run"],
        "GitPort": [
            "prepare_branch",
            "head_of",
            "reset_to_checkpoint",
            "merge",
            "tag_passed",
            "changed_files",
            "hooks_ok",
            "install_hooks",
            "commit_brain_files",
        ],
        "WorkerPort": ["dispatch", "poll", "cancel"],
        "CompletionPort": ["watch", "unwatch", "wait", "cancel_wait"],
        "VerifierPort": ["verify", "full_regression"],
        "MapPort": ["ensure_fresh", "refresh_after_merge"],
        "MemoryPort": [
            "refresh_mirror",
            "on_module_end",
            "record_attempt_telemetry",
            "finalize_telemetry",
            "create_adr_draft",
            "freeze_contract",
            "promote_red_team",
            "save_forensic",
            "load_lessons",
        ],
        "ForensicPort": ["analyze"],
        "SlicePort": ["propose", "apply"],
        "NotifyPort": ["notify"],
        "PushPort": ["push_after_pass"],
    }

    for proto_name, method_names in expected_protocol_methods.items():
        proto_cls = getattr(ports, proto_name, None)
        assert proto_cls is not None, f"Protocol {proto_name} not found in ports.py"
        assert inspect.isclass(proto_cls), f"{proto_name} should be a class"

        for method_name in method_names:
            method = getattr(proto_cls, method_name, None)
            assert method is not None, (
                f"Protocol {proto_name} missing required method {method_name}"
            )
            assert callable(method), (
                f"{proto_name}.{method_name} must be callable"
            )


def test_ports_dataclasses() -> None:
    """Verify dataclasses defined in ports.py have expected fields."""
    branch = ports.BranchInfo(
        branch="gladron/mod-1",
        worktree=Path("sandbox/worktree"),
        checkpoint_tag="gladron/checkpoint-1",
        base_sha="abcdef1234567890",
    )
    assert branch.branch == "gladron/mod-1"
    assert branch.checkpoint_tag == "gladron/checkpoint-1"

    completion = ports.CompletionResult(
        kind="signal",
        commit_sha="11223344",
        signals=(),
    )
    assert completion.kind == "signal"
    assert completion.commit_sha == "11223344"

    push = ports.PushResult(
        pushed=True,
        ci_status="success",
        message="pushed cleanly",
    )
    assert push.pushed is True
    assert push.ci_status == "success"

    # Verify RunServices dataclass fields
    run_services_hints = get_type_hints(ports.RunServices)
    required_services = [
        "session_factory",
        "fsm",
        "event_log",
        "settings_for",
        "prompts",
        "preflight",
        "git",
        "worker",
        "completion",
        "verifier",
        "maps",
        "memory",
        "forensic",
        "slicer",
        "notify",
        "push",
        "clock",
        "sleep",
        "new_task_id",
    ]
    for service_name in required_services:
        assert service_name in run_services_hints, (
            f"RunServices missing service field {service_name}"
        )
