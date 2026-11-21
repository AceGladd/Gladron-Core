"""Tests for V7 Prompt 01A: Task Economics Ledger, CLI Usage Parser & Replay A/B Harness."""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.benchmark.v7_replay import (
    ABTrialResult,
    extract_git_replay_cases,
    run_zone_a_ab_benchmark,
)
from app.core.task_economics import (
    TaskEconomicsRecord,
    ZoneAVariant,
    parse_cli_usage_json,
    record_task_economics,
    summarize_project_economics,
)
from app.core.task_loop import compile_surgical_task_prompt
from app.llm.types import LLMMessage
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore
from app.memory.context_builder import BatchCompactionPolicy


def test_parse_cli_usage_json_extracts_anthropic_and_openai_cache_tokens() -> None:
    stream = (
        '{"type":"assistant","message":"working"}\n'
        '{"type":"result","usage":{"input_tokens":1200,"cache_read_input_tokens":4800,'
        '"cache_creation_input_tokens":300,"output_tokens":250}}\n'
    )
    usage = parse_cli_usage_json(stream)
    assert usage.tokens_in == 1200
    assert usage.tokens_cache_read == 4800
    assert usage.tokens_cache_write == 300
    assert usage.tokens_out == 250
    assert usage.cache_hit_ratio > 0.75


def test_task_economics_ledger_computes_cost_per_verified_green_and_log_compression(
    tmp_path: Path,
) -> None:
    brain = BrainStore(tmp_path / "brain")
    pid = "a" * 32
    record_task_economics(
        brain,
        TaskEconomicsRecord(
            task_id="t1",
            project_id=pid,
            status="verified_passed",
            gear_used="gear1_direct",
            zone_a_variant="minimal",
            attempts=1,
            tier0_autofix_saves=1,
            tokens_in=500,
            tokens_cache_read=2000,
            tokens_out=200,
            raw_log_tokens=1000,
            sliced_log_tokens=100,
            estimated_cost_usd=0.004,
        ),
    )
    record_task_economics(
        brain,
        TaskEconomicsRecord(
            task_id="t2",
            project_id=pid,
            status="halted_max_attempts",
            gear_used="gear2_cli",
            zone_a_variant="full",
            attempts=3,
            tokens_in=3000,
            tokens_cache_read=0,
            tokens_out=800,
            raw_log_tokens=2000,
            sliced_log_tokens=200,
            estimated_cost_usd=0.02,
        ),
    )

    summary = summarize_project_economics(brain, pid)
    assert summary.total_tasks == 2
    assert summary.verified_green_tasks == 1
    assert summary.green_rate == 0.5
    assert summary.avg_tokens_per_green_task == 2700.0
    assert summary.avg_cost_per_green_task_usd == 0.004
    assert summary.log_compression_pct == 90.0
    assert summary.tier0_zero_token_saves == 1
    assert summary.gear1_share == 0.5
    assert len(summary.variant_breakdown) == 2


def test_replay_ab_harness_extracts_git_cases_and_recommends_minimal_zone_a(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Initial calc module"], cwd=repo, check=True, capture_output=True)
    (repo / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def mul(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Add mul helper to calc.py"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    cases = extract_git_replay_cases(repo, limit=10)
    assert len(cases) == 1
    assert cases[0].expected_files == ["calc.py"]

    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    actor = UserActor(name="test", channel="api")
    brain.write_protected("Core.md", "# Core\n\n- Pure math only.\n", actor=actor)
    brain.write_protected("Rules.md", "# Rules\n\n- Run pytest.\n", actor=actor)
    brain.write_text("CONVENTIONS.md", "# Conventions\n\n" + ("- Extra prose line.\n" * 40))

    def _compile(
        r: Path,
        b: BrainStore,
        q: str,
        v: ZoneAVariant,
        p: BatchCompactionPolicy,
    ) -> list[LLMMessage]:
        msgs, _, _, _, _, _ = compile_surgical_task_prompt(
            repo_root=r,
            brain=b,
            user_prompt=q,
            history=[],
            compaction_state=None,
            compaction_policy=p,
            zone_a_variant=v,
        )
        return list(msgs)

    report = run_zone_a_ab_benchmark(
        repo,
        brain,
        cases,
        prompt_compiler=_compile,
        evaluator=lambda _c, v, _m: ABTrialResult(
            passed=(v != "none"),
            prompt_tokens=0,
            cost_usd=0.002 if v == "minimal" else 0.005,
            cache_hit_ratio=0.8 if v == "minimal" else 0.5,
        ),
    )
    assert report.case_count == 1
    assert report.recommendation == "keep_minimal"
    by_v = {m.variant: m for m in report.variants}
    assert by_v["minimal"].avg_prompt_tokens < by_v["full"].avg_prompt_tokens
