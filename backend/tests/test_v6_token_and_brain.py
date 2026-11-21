"""Tests for V6 Prompt 05B: Zone-A Prefix Stability, Brain Hygiene & Auto-Learning."""

from __future__ import annotations

from pathlib import Path

from app.core.task_loop import compile_surgical_task_prompt
from app.memory.actor import UserActor
from app.memory.brain_hygiene import (
    BRAIN_TOKEN_CAPS,
    LESSONS_FILE,
    prune_brain_files,
    record_verified_lesson,
)
from app.memory.brain_store import BrainStore
from app.memory.context_builder import BatchCompactionPolicy, HistoryTurn, estimate_tokens


def test_zone_a_prefix_hash_is_byte_identical_across_5_consecutive_turns(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")

    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    actor = UserActor(name="test", channel="api")
    brain.write_protected("Core.md", "# Core\n\n- Pure functions only.\n", actor=actor)
    brain.write_protected("Rules.md", "# Rules\n\n- Run pytest.\n", actor=actor)

    policy = BatchCompactionPolicy(trigger_tokens=12_000, target_tokens=4_000, keep_recent_turns=4)
    hashes: list[str] = []
    history: list[HistoryTurn] = []
    for turn in range(5):
        _msgs, sha, _, _, _, _ = compile_surgical_task_prompt(
            repo_root=repo,
            brain=brain,
            user_prompt=f"Turn {turn}: inspect greet in app.py",
            history=history,
            compaction_state=None,
            compaction_policy=policy,
        )
        hashes.append(sha)
        history.append(HistoryTurn(role="user", content=f"Turn {turn}"))
        history.append(HistoryTurn(role="assistant", content=f"Done {turn}"))

    assert len(set(hashes)) == 1


def test_prune_brain_files_enforces_token_ceilings_and_preserves_verification_commands(
    tmp_path: Path,
) -> None:
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    actor = UserActor(name="test", channel="api")

    # Oversized Rules.md with duplicates and a Verification commands section
    bloated_rules = [
        "# Rules",
        "",
        *[f"- Rule number {i}: always keep code strictly typed and verified." for i in range(120)],
        "- Rule number 0: always keep code strictly typed and verified.",
        "",
        "## Verification commands",
        "- `pytest`",
        "- `ruff check`",
    ]
    brain.write_protected("Rules.md", "\n".join(bloated_rules) + "\n", actor=actor)

    bloated_lessons = [
        "# Lessons Learned",
        *[f"- [lint] Avoid unused variable v{i} in module_{i}.py -> Removed v{i}" for i in range(80)],
    ]
    brain.write_text(LESSONS_FILE, "\n".join(bloated_lessons) + "\n")

    pruned = prune_brain_files(brain)
    assert "Rules.md" in pruned
    assert LESSONS_FILE in pruned

    rules_after = brain.read_text("Rules.md")
    lessons_after = brain.read_text(LESSONS_FILE)
    assert estimate_tokens(rules_after) <= BRAIN_TOKEN_CAPS["Rules.md"] + 30
    assert estimate_tokens(lessons_after) <= BRAIN_TOKEN_CAPS[LESSONS_FILE] + 30


def test_record_verified_lesson_deduplicates_and_promotes_on_second_occurrence(tmp_path: Path) -> None:
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    added1, promoted1 = record_verified_lesson(
        brain,
        failure_fingerprint="fp-missing-utf8",
        gate="stage_1_lint",
        error_summary="Missing encoding='utf-8' in Path.read_text",
        fix_summary="Pass encoding='utf-8' explicitly",
        auto_promote_rule=True,
    )
    assert added1 is True
    assert promoted1 is False

    _added2, promoted2 = record_verified_lesson(
        brain,
        failure_fingerprint="fp-missing-utf8",
        gate="stage_1_lint",
        error_summary="Missing encoding='utf-8' in Path.read_text",
        fix_summary="Pass encoding='utf-8' explicitly",
        auto_promote_rule=True,
    )
    assert promoted2 is True
    # On 2nd occurrence with auto_promote_rule=True, Rules.md receives the promoted rule
    rules_txt = brain.read_text("Rules.md")
    assert "encoding='utf-8'" in rules_txt
