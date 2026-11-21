"""Tests for V7 Prompt 01B: Slim Zone A (<600 tok), Native CLI Memory Sync & Anti-Poisoning Hygiene."""

from __future__ import annotations

from pathlib import Path

from app.codemap.repomap import DEFAULT_TOPOLOGY_MAP_BUDGET, build_topology_repo_map
from app.memory.brain_hygiene import (
    GRADUATED_RULES_FILE,
    decay_stale_rules,
    record_verified_lesson,
)
from app.memory.brain_store import BrainStore
from app.memory.native_memory_sync import (
    ZONE_A_BEGIN,
    ZONE_A_END,
    native_memory_filename_for,
    sync_native_cli_memory,
)


def test_build_topology_repo_map_respects_600_token_ceiling(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for i in range(25):
        (repo / f"mod_{i}.py").write_text(
            f"class Service{i}:\n    def handle_{i}(self, x: int) -> int:\n        return x + {i}\n",
            encoding="utf-8",
        )
    res = build_topology_repo_map(repo, token_budget=DEFAULT_TOPOLOGY_MAP_BUDGET)
    assert res.tokens <= DEFAULT_TOPOLOGY_MAP_BUDGET + 20
    assert len(res.files_included) > 0


def test_sync_native_cli_memory_is_idempotent_and_preserves_user_prose(tmp_path: Path) -> None:
    assert native_memory_filename_for("claude_code") == "CLAUDE.md"
    assert native_memory_filename_for("gemini_cli") == "GEMINI.md"
    assert native_memory_filename_for("codex") == "AGENTS.md"

    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# My Custom Team Notes\n\nKeep PRs small.\n", encoding="utf-8")

    r1 = sync_native_cli_memory(tmp_path, tool_id="claude_code", zone_a_text="# Invariants\n- Run pytest")
    assert r1.changed is True
    text = claude_md.read_text(encoding="utf-8")
    assert "# My Custom Team Notes" in text
    assert ZONE_A_BEGIN in text and ZONE_A_END in text

    # Second identical sync must be a no-op (changed=False) to preserve mtime/cache
    r2 = sync_native_cli_memory(tmp_path, tool_id="claude_code", zone_a_text="# Invariants\n- Run pytest")
    assert r2.changed is False
    assert r2.content_sha256 == r1.content_sha256


def test_anti_poisoning_requires_cross_module_recurrence_and_graduates_linter_rules(
    tmp_path: Path,
) -> None:
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    # Two occurrences in the SAME module must NOT auto-promote when require_cross_module=True
    _, p1 = record_verified_lesson(
        brain,
        failure_fingerprint="fp-shell-true",
        gate="stage_1_lint",
        error_summary="Avoid shell=True in subprocess call",
        fix_summary="Use list argv without shell=True",
        auto_promote_rule=True,
        module_key="mod_a",
        require_cross_module=True,
    )
    _, p2 = record_verified_lesson(
        brain,
        failure_fingerprint="fp-shell-true",
        gate="stage_1_lint",
        error_summary="Avoid shell=True in subprocess call",
        fix_summary="Use list argv without shell=True",
        auto_promote_rule=True,
        module_key="mod_a",
        require_cross_module=True,
    )
    assert p1 is False and p2 is False

    # Occurrence in a SECOND distinct module triggers graduation into graduated_rules.json!
    _, p3 = record_verified_lesson(
        brain,
        failure_fingerprint="fp-shell-true",
        gate="stage_1_lint",
        error_summary="Avoid shell=True in subprocess call",
        fix_summary="Use list argv without shell=True",
        auto_promote_rule=True,
        module_key="mod_b",
        require_cross_module=True,
    )
    assert p3 is True
    assert brain.exists(GRADUATED_RULES_FILE)
    assert "forbid-shell-true" in brain.read_text(GRADUATED_RULES_FILE)

    # Decay evicts idle rules cleanly
    evicted = decay_stale_rules(brain, max_idle_tasks=0)
    assert evicted >= 1
