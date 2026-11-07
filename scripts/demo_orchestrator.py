"""Standalone CLI demo executing Orchestrator Scenarios S1, S2, and S3.

Scenarios:
- S1: Happy path with 2 modules (Contract + Feature) and human approval.
- S2: Induced failure on attempt 1 with recovery via fix ladder on attempt 2.
- S3: Circuit-breaker halt after 5 stub failures followed by whisper injection and resume.

Prints real-time state traces ("State: FROM -> TO (reason)") and git log on the base branch.
Exits 0 and prints DEMO OK on completion, or exits 1 with DEMO FAILED: <scenario>.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile

# Ensure backend directory is in sys.path
_ROOT = Path(__file__).resolve().parent.parent
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.core.enums import RunState
from app.core.event_log import BusItem
from app.memory.actor import UserActor
from tests.e2e.test_orchestrator_e2e import (
    _build_test_harness,
    _seed_modules,
    _wait_for_state,
)


def _print_git_log(repo_path: Path, branch: str = "main") -> None:
    """Print the git oneline commit log of the base branch."""
    res = subprocess.run(
        ["git", "log", "--oneline", "-n", "10", branch],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    print(f"\n--- Base branch git log ({branch}) ---", flush=True)
    log_output = res.stdout.strip()
    if log_output:
        print(log_output, flush=True)
    else:
        print("(empty log)", flush=True)
    print("---------------------------------------\n", flush=True)


async def run_scenario_s1(base_tmp: Path) -> None:
    """S1: 2-module plan (contract + feature) passes end-to-end with approval steps."""
    print("================================================================================", flush=True)
    print("Scenario S1: Happy Path with 2 Modules (auto_pilot=False)", flush=True)
    print("================================================================================", flush=True)
    s1_dir = base_tmp / "s1"
    s1_dir.mkdir(parents=True, exist_ok=True)
    services, runner, commander, _, _, local_repo, _ = _build_test_harness(
        s1_dir, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, s1_dir, count=2)  # type: ignore[arg-type]
    actor = UserActor("admin", "cli")

    def on_event(item: BusItem) -> None:
        if item.record.type == "run_state_changed":
            p = item.record.payload
            print(f"State: {p.get('from')} -> {p.get('to')} ({p.get('reason')})", flush=True)

    assert services.event_log.bus is not None
    unsub = services.event_log.bus.subscribe(on_event)
    runner.start_loop()
    try:
        # Start project
        res_start = commander.start(pid, actor=actor)
        if not res_start.ok:
            raise RuntimeError(f"commander.start failed: {res_start.message}")

        # Module 1 completes and awaits human approval
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL, timeout_s=45.0)

        # Human approves module 1
        res_app1 = commander.approve(pid, actor=actor)
        if not res_app1.ok:
            raise RuntimeError(f"commander.approve mod-1 failed: {res_app1.message}")

        # Module 2 completes and awaits human approval
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL, timeout_s=45.0)

        # Human approves module 2 -> runs final regression -> COMPLETED
        res_app2 = commander.approve(pid, actor=actor)
        if not res_app2.ok:
            raise RuntimeError(f"commander.approve mod-2 failed: {res_app2.message}")

        await _wait_for_state(services, pid, RunState.COMPLETED, timeout_s=45.0)
        _print_git_log(local_repo.path, "main")
        print("Scenario S1 completed successfully.\n", flush=True)
    finally:
        unsub()
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


async def run_scenario_s2(base_tmp: Path) -> None:
    """S2: Module 2 attempt 1 fails via cheat-skip; fix prompt on attempt 2 succeeds."""
    print("================================================================================", flush=True)
    print("Scenario S2: Induced Failure & Fix Ladder Recovery", flush=True)
    print("================================================================================", flush=True)
    s2_dir = base_tmp / "s2"
    s2_dir.mkdir(parents=True, exist_ok=True)
    services, runner, commander, _, state_file, local_repo, _ = _build_test_harness(
        s2_dir, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, s2_dir, count=2)  # type: ignore[arg-type]
    actor = UserActor("admin", "cli")

    def on_event(item: BusItem) -> None:
        if item.record.type == "run_state_changed":
            p = item.record.payload
            print(f"State: {p.get('from')} -> {p.get('to')} ({p.get('reason')})", flush=True)

    assert services.event_log.bus is not None
    unsub = services.event_log.bus.subscribe(on_event)
    runner.start_loop()
    try:
        res_start = commander.start(pid, actor=actor)
        if not res_start.ok:
            raise RuntimeError(f"commander.start failed: {res_start.message}")

        # Module 1 completes cleanly
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL, timeout_s=45.0)

        # Configure worker: attempt 1 cheat-skip, attempt 2 ok
        state_file.write_text(json.dumps({"modes": ["cheat-skip", "ok"]}), encoding="utf-8")
        res_app1 = commander.approve(pid, actor=actor)
        if not res_app1.ok:
            raise RuntimeError(f"commander.approve mod-1 failed: {res_app1.message}")

        # Module 2 attempt 1 fails -> attempt 2 succeeds -> reaches AWAITING_APPROVAL
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL, timeout_s=60.0)

        # Human approves module 2 -> COMPLETED
        res_app2 = commander.approve(pid, actor=actor)
        if not res_app2.ok:
            raise RuntimeError(f"commander.approve mod-2 failed: {res_app2.message}")

        await _wait_for_state(services, pid, RunState.COMPLETED, timeout_s=45.0)
        _print_git_log(local_repo.path, "main")
        print("Scenario S2 completed successfully.\n", flush=True)
    finally:
        unsub()
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


async def run_scenario_s3(base_tmp: Path) -> None:
    """S3: Module 1 fails 5 times with stubs -> HALTED_MAX_ATTEMPTS; whisper resumes."""
    print("================================================================================", flush=True)
    print("Scenario S3: Max Attempts Circuit Breaker & Whisper Resume", flush=True)
    print("================================================================================", flush=True)
    s3_dir = base_tmp / "s3"
    s3_dir.mkdir(parents=True, exist_ok=True)
    services, runner, commander, _, state_file, local_repo, _ = _build_test_harness(
        s3_dir, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, s3_dir, count=1)  # type: ignore[arg-type]
    actor = UserActor("admin", "cli")

    def on_event(item: BusItem) -> None:
        if item.record.type == "run_state_changed":
            p = item.record.payload
            print(f"State: {p.get('from')} -> {p.get('to')} ({p.get('reason')})", flush=True)

    assert services.event_log.bus is not None
    unsub = services.event_log.bus.subscribe(on_event)

    # Worker configured to output stubs (pass statements) triggering stubcheck failure across 5 attempts
    state_file.write_text(
        json.dumps({"modes": ["cheat-stub"] * 5}),
        encoding="utf-8",
    )
    runner.start_loop()
    try:
        res_start = commander.start(pid, actor=actor)
        if not res_start.ok:
            raise RuntimeError(f"commander.start failed: {res_start.message}")

        # Wait for all 5 attempts on the failure ladder to exhaust and halt
        await _wait_for_state(
            services, pid, RunState.HALTED_MAX_ATTEMPTS, timeout_s=90.0
        )
        print("Circuit breaker triggered: project halted at HALTED_MAX_ATTEMPTS as expected.", flush=True)

        # Switch worker to ok mode and whisper guidance to the runner
        state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")
        hint = "Do not use pass statements or placeholder stubs. Provide complete, fully tested implementation."
        res_whisper = commander.whisper(pid, hint, actor=actor)
        if not res_whisper.ok:
            raise RuntimeError(f"commander.whisper failed: {res_whisper.message}")

        # Resumed attempt succeeds and awaits approval
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL, timeout_s=45.0)

        # Human approves -> COMPLETED
        res_app = commander.approve(pid, actor=actor)
        if not res_app.ok:
            raise RuntimeError(f"commander.approve failed: {res_app.message}")

        await _wait_for_state(services, pid, RunState.COMPLETED, timeout_s=45.0)
        _print_git_log(local_repo.path, "main")
        print("Scenario S3 completed successfully.\n", flush=True)
    finally:
        unsub()
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


async def run_all_demos() -> None:
    """Execute S1, S2, and S3 sequential demos."""
    current_scenario = "initialization"
    temp_dir = tempfile.TemporaryDirectory(prefix="gladron_demo_", ignore_cleanup_errors=True)
    base_tmp = Path(temp_dir.name)
    try:
        current_scenario = "S1"
        await run_scenario_s1(base_tmp)

        current_scenario = "S2"
        await run_scenario_s2(base_tmp)

        current_scenario = "S3"
        await run_scenario_s3(base_tmp)

        print("DEMO OK", flush=True)
        sys.exit(0)
    except Exception as exc:
        print(f"DEMO FAILED: {current_scenario} ({exc})", file=sys.stderr, flush=True)
        sys.exit(1)
    finally:
        temp_dir.cleanup()


def main() -> None:
    """Entry point for orchestrator demo CLI."""
    asyncio.run(run_all_demos())


if __name__ == "__main__":
    main()
