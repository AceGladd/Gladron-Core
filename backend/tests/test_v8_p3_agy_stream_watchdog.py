"""V8-P3 deterministic offline tests: agy stream-json, --add-dir, Watchdog, denied_actions, quota, pool."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.safe_exec import ExecResult
from app.core.task_loop import format_tier_calibrated_brief
from app.llm.providers.antigravity_cli import (
    AntigravityCliProvider,
    WorkerWriteDeniedError,
    build_agy_command,
    probe_agy_quota,
)
from app.llm.types import CompletionRequest, LLMMessage
from app.workers.acp_adapter import AcpWorkerAdapter
from app.workers.session_pool import WarmSessionPool
from app.workers.stream_watchdog import (
    StreamJsonWatchdog,
    WatchdogAbortedError,
    WatchdogConfig,
)


def test_build_agy_command_enforces_add_dir_model_effort_stream_json_and_no_unsafe_flag(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "workspace"
    repo.mkdir()
    settings = tmp_path / "settings.json"
    settings.write_text("{}\n", encoding="utf-8")

    # 1. Model with embedded effort suffix (-medium/-high/-low) omits --effort to avoid agy conflict
    cmd = build_agy_command(
        binary="agy.EXE",
        model="gemini-4-argon-medium",
        mode="accept-edits",
        repo_root=repo,
        tier="tier1_architect",
        settings_path=settings,
        prompt_arg="Implement feature",
    )
    assert "--add-dir" in cmd
    assert cmd[cmd.index("--add-dir") + 1] == str(repo)
    assert "--model" in cmd
    assert cmd[cmd.index("--model") + 1] == "gemini-4-argon-medium"
    assert "--effort" not in cmd
    assert "--output-format" in cmd
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert "--mode" in cmd
    assert cmd[cmd.index("--mode") + 1] == "accept-edits"
    assert "--settings" in cmd
    assert "--dangerously-skip-permissions" not in cmd

    # 2. Model without embedded effort suffix passes --effort derived from tier
    cmd_no_suffix = build_agy_command(
        binary="agy.EXE",
        model="gemini-pro-orchestrator-neon",
        mode="accept-edits",
        repo_root=repo,
        tier="tier1_architect",
        settings_path=settings,
        prompt_arg="Implement feature",
    )
    assert "--effort" in cmd_no_suffix
    assert cmd_no_suffix[cmd_no_suffix.index("--effort") + 1] == "high"

    # Explicit opt-in only (and legacy mode="auto" normalizes to "accept-edits")
    unsafe_cmd = build_agy_command(
        binary="agy.EXE",
        model="gemini-4-argon-medium",
        mode="auto",
        repo_root=repo,
        unsafe_skip_permissions=True,
    )
    assert unsafe_cmd[unsafe_cmd.index("--mode") + 1] == "accept-edits"
    assert "--dangerously-skip-permissions" in unsafe_cmd


@pytest.mark.asyncio
async def test_stream_json_watchdog_clean_loop_thrash_and_zero_progress() -> None:
    # 1. Clean successful stream collects exact token/cache telemetry
    clean_lines = [
        json.dumps({"type": "tool_call", "tool": "read_file", "args": {"path": "a.py"}}),
        json.dumps({"type": "tool_call", "tool": "edit_file", "args": {"path": "a.py"}}),
        json.dumps(
            {
                "status": "SUCCESS",
                "response": "Updated a.py cleanly.",
                "conversation_id": "conv_99",
                "stats": {
                    "input_tokens": 1200,
                    "output_tokens": 300,
                    "cached_tokens": 900,
                },
            }
        ),
    ]

    async def _gen(items: list[str]) -> AsyncIterator[str]:
        for item in items:
            yield item

    wd_ok = StreamJsonWatchdog()
    tel = await wd_ok.supervise_stream(_gen(clean_lines), mode="accept-edits")
    assert tel.tool_calls_count == 2
    assert tel.tokens_in == 1200
    assert tel.tokens_out == 300
    assert tel.tokens_cache_read == 900
    assert tel.final_text == "Updated a.py cleanly."
    assert tel.conversation_id == "conv_99"
    assert tel.files_touched_claimed == ["a.py"]

    # 2. Identical tool-call loop (>= 3 repeats) -> LOOP_DETECTED
    wd_loop = StreamJsonWatchdog()
    loop_line = json.dumps({"type": "tool_call", "tool": "grep_search", "args": {"q": "foo"}})
    wd_loop.feed_line(loop_line)
    wd_loop.feed_line(loop_line)
    with pytest.raises(WatchdogAbortedError) as exc_loop:
        wd_loop.feed_line(loop_line)
    assert exc_loop.value.event.reason_code == "LOOP_DETECTED"

    # 3. Edit-test thrash loop (>= 4 cycles) -> THRASH_DETECTED
    wd_thrash = StreamJsonWatchdog(WatchdogConfig(max_identical_consecutive=10, max_identical_in_window=20))
    for i in range(4):
        wd_thrash.feed_line(
            json.dumps({"type": "tool_call", "tool": "edit_file", "args": {"path": "calc.py", "v": i}})
        )
        test_fail = json.dumps(
            {"type": "tool_result", "tool": "pytest", "failed": True, "error_count": 2}
        )
        if i < 3:
            wd_thrash.feed_line(test_fail)
        else:
            with pytest.raises(WatchdogAbortedError) as exc_thrash:
                wd_thrash.feed_line(test_fail)
            assert exc_thrash.value.event.reason_code == "THRASH_DETECTED"

    # 4. Zero-progress read burst (>= 12 consecutive reads) -> ZERO_PROGRESS
    wd_read = StreamJsonWatchdog()
    for i in range(11):
        wd_read.feed_line(
            json.dumps({"type": "tool_call", "tool": "read_file", "args": {"path": f"f{i}.py"}})
        )
    with pytest.raises(WatchdogAbortedError) as exc_read:
        wd_read.feed_line(
            json.dumps({"type": "tool_call", "tool": "read_file", "args": {"path": "f11.py"}})
        )
    assert exc_read.value.event.reason_code == "ZERO_PROGRESS"


@pytest.mark.asyncio
async def test_antigravity_cli_denied_actions_raises_worker_write_denied_on_exit_zero(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def _fake_runner(argv: list[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        _ = (argv, cwd, timeout_s)
        out = json.dumps(
            {
                "status": "SUCCESS",
                "response": "Tried to write file.",
                "denied_actions": [{"tool": "write_file", "reason": "permission denied"}],
            }
        )
        return ExecResult(
            args=tuple(argv),
            returncode=0,
            stdout=out,
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    provider = AntigravityCliProvider(binary_path="agy.EXE", runner=_fake_runner)
    req = CompletionRequest(
        model="gemini-4-argon-medium",
        messages=[LLMMessage(role="user", content="Edit app.py")],
        cwd=repo,
        execution_mode="accept-edits",
    )
    with pytest.raises(WorkerWriteDeniedError) as exc_info:
        await provider.complete(req)
    assert len(exc_info.value.denied_actions) == 1
    assert exc_info.value.denied_actions[0]["tool"] == "write_file"


@pytest.mark.asyncio
async def test_antigravity_cli_unwraps_stream_json_result_envelope_and_allows_command_tool(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    seen_settings: list[dict[str, object]] = []

    def _fake_runner(argv: list[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        _ = (cwd, timeout_s)
        if "--settings" in argv:
            sp = Path(argv[argv.index("--settings") + 1])
            seen_settings.append(json.loads(sp.read_text(encoding="utf-8")))
        ndjson = "\n".join(
            [
                json.dumps(
                    {
                        "event": "init",
                        "conversation_id": "conv-env-1",
                        "init": {"model": "gemini-4-neon-medium"},
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "conv-env-1",
                            "status": "SUCCESS",
                            "response": "Fixed all issues.",
                            "usage": {
                                "input_tokens": 1200,
                                "output_tokens": 80,
                                "cache_read_tokens": 900,
                            },
                        },
                    }
                ),
            ]
        )
        return ExecResult(
            args=tuple(argv),
            returncode=0,
            stdout=ndjson,
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    provider = AntigravityCliProvider(binary_path="agy.EXE", runner=_fake_runner)
    resp = await provider.complete(
        CompletionRequest(
            model="gemini-4-neon-medium",
            messages=[LLMMessage(role="user", content="Run tests")],
            cwd=repo,
            execution_mode="accept-edits",
        )
    )
    assert resp.text == "Fixed all issues."
    assert resp.raw_id == "conv-env-1"
    assert resp.usage.tokens_in == 1200
    assert resp.usage.tokens_out == 80
    assert resp.usage.tokens_cache_read == 900
    assert seen_settings and seen_settings[0]["permissions"] == {"allow": ["command(*)"]}


def test_probe_agy_quota_limit_semantics() -> None:
    now = datetime.now(UTC)

    # 1. Stale timestamp (>45m) -> UNKNOWN
    stale = probe_agy_quota(
        {
            "updated_at": (now - timedelta(minutes=60)).isoformat(),
            "used_5h_pct": 10.0,
            "used_7d_pct": 20.0,
        },
        now=now,
    )
    assert stale.status == "unknown"
    assert stale.stale is True

    # 2. All-zero after 429 -> UNKNOWN (never 0% used!)
    zero_429 = probe_agy_quota(
        {"used_5h_pct": 0.0, "used_7d_pct": 0.0, "status": "ok"},
        last_http_status=429,
        now=now,
    )
    assert zero_429.status == "unknown"
    assert zero_429.stale is True

    # 3. 99% 5h window resetting in 18m -> pause_and_wait_for_reset + handoff reserve warning
    near_wall = probe_agy_quota(
        {
            "updated_at": now.isoformat(),
            "used_5h_pct": 99.0,
            "used_7d_pct": 40.0,
            "reset_in_minutes": 18.0,
            "status": "ok",
        },
        now=now,
    )
    assert near_wall.status == "ok"
    assert near_wall.binding_window == "5h"
    assert near_wall.recommendation == "pause_and_wait_for_reset"
    assert near_wall.handoff_reserve_warning is True


def test_warm_session_pool_acp_wiring_and_tier_calibrated_briefs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    now = datetime.now(UTC)

    pool = WarmSessionPool(idle_ttl_s=240.0, max_pool_size=2)
    rec1, reused1 = pool.acquire("p1", model_id="m1", mode="auto", repo_root=repo, now=now)
    assert not reused1
    assert "--add-dir" in rec1.command
    assert "--input-format" in rec1.command

    rec1b, reused1b = pool.acquire(
        "p1", model_id="m1", mode="auto", repo_root=repo, now=now + timedelta(seconds=60)
    )
    assert reused1b
    assert rec1b.session_id == rec1.session_id

    # Idle past 240s -> evicted
    evicted = pool.evict_idle(now=now + timedelta(seconds=400))
    assert evicted == 1

    # ACP adapter wiring on AntigravityCliProvider
    prov = AntigravityCliProvider(binary_path="agy.EXE", transport="acp")
    assert prov.transport == "acp"
    acp = prov.create_acp_adapter()
    assert isinstance(acp, AcpWorkerAdapter)

    # Tier-calibrated briefs
    b1 = format_tier_calibrated_brief(
        "tier1_architect",
        "Design event bus",
        target_files=["backend/app/core/bus.py"],
        invariants=["Zero stubs"],
        verify_cmd="pytest -q",
    )
    b2 = format_tier_calibrated_brief(
        "tier2_coder",
        "Implement event bus",
        target_files=["backend/app/core/bus.py"],
        invariants=["Zero stubs"],
        verify_cmd="pytest -q",
    )
    b4 = format_tier_calibrated_brief(
        "tier4_fast",
        "Fix typo on line 42",
        target_files=["backend/app/core/bus.py"],
        invariants=["Zero stubs"],
        verify_cmd="pytest -q",
    )
    assert "TIER-1 ARCHITECT" in b1
    assert "TIER-2 CODER" in b2
    assert "TIER-4 FAST-FIX" in b4
    assert b1 != b2 and b2 != b4
