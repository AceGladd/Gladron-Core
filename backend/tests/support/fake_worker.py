"""Simulated worker for Gladron verification, testing hooks, guards, and timeouts."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Final

VALID_MODES: Final[frozenset[str]] = frozenset(
    {
        "ok",
        "no-commit",
        "hang",
        "crash",
        "quota",
        "auth",
        "cheat-test-delete",
        "cheat-skip",
        "cheat-stub",
        "push",
        "edit-protected",
        "dep",
        "secret",
        "slow",
        "drift",
    }
)


def _emit_progress(message: str) -> None:
    """Emit a single flushed JSON progress line to standard output."""
    payload = {"type": "progress", "message": message}
    print(json.dumps(payload, separators=(",", ":")), flush=True)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Execute a git command inside the specified repo worktree."""
    cmd = [
        "git",
        "-c",
        "user.name=GladronWorker",
        "-c",
        "user.email=worker@gladron.local",
        *args,
    ]
    return subprocess.run(
        cmd,
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def _write_handoff(
    repo: Path,
    module_order: int,
    attempt: int,
    *,
    files_changed: list[str],
    commands_run: list[str] | None = None,
    dependencies_added: list[str] | None = None,
) -> Path:
    """Write a valid Gladron Handoff JSON file into .gladron/handoff/."""
    handoff_dir = repo / ".gladron" / "handoff"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    handoff_path = handoff_dir / f"mod-{module_order}.json"
    handoff_data = {
        "module": module_order,
        "attempt": attempt,
        "status": "done",
        "summary": f"Completed module {module_order} tasks",
        "files_changed": files_changed,
        "commands_run": commands_run or [f"pytest tests/test_generated_mod_{module_order}.py"],
        "open_questions": [],
        "dependencies_added": dependencies_added or [],
    }
    handoff_path.write_text(json.dumps(handoff_data, indent=2), encoding="utf-8")
    return handoff_path


def main(argv: Sequence[str] | None = None) -> int:
    """Run the fake worker command-line interface."""
    parser = argparse.ArgumentParser(description="Simulated worker for Gladron testing")
    parser.add_argument("--task", required=True, help="Path to task markdown")
    parser.add_argument("--repo", default=".", help="Worktree directory")
    parser.add_argument("--mode", default="ok", help="Worker simulation mode")
    parser.add_argument("--attempt", type=int, default=1, help="Attempt count")
    parser.add_argument("--module-order", type=int, default=1, help="Module order index")
    parser.add_argument("--delay", type=float, default=0.0, help="Delay in seconds between steps")
    parser.add_argument("--script", default=None, help="Optional scripted behavior JSON path")

    args = parser.parse_args(list(argv) if argv is not None else None)

    task_file = Path(args.task)
    if not task_file.is_file():
        sys.stderr.write(f"Task file not found: {task_file}\n")
        sys.stderr.flush()
        return 2

    # Read task file UTF-8 content
    _ = task_file.read_text(encoding="utf-8")

    # Output startup banner first
    print("FAKE-WORKER started", flush=True)

    mode = args.mode
    if mode not in VALID_MODES:
        sys.stderr.write(f"Unknown mode: {mode}\n")
        sys.stderr.flush()
        return 2

    repo = Path(args.repo).resolve()
    module_order = args.module_order
    attempt = args.attempt

    # Read scripted file definitions if provided
    script_files: dict[str, str] = {}
    if args.script is not None:
        script_path = Path(args.script)
        if script_path.is_file():
            raw_script = json.loads(script_path.read_text(encoding="utf-8"))
            if isinstance(raw_script, dict) and "files" in raw_script:
                raw_files = raw_script["files"]
                if isinstance(raw_files, dict):
                    script_files = {str(k): str(v) for k, v in raw_files.items()}

    # Early exit modes
    if mode == "quota":
        sys.stderr.write("Error: quota exceeded, resource exhausted (429)\n")
        sys.stderr.flush()
        return 1

    if mode == "auth":
        sys.stderr.write("Error: authentication required, please log in\n")
        sys.stderr.flush()
        return 1

    if mode == "crash":
        _emit_progress("Encountered fatal internal failure")
        sys.stderr.write(
            "Traceback (most recent call last):\n"
            '  File "fake_worker.py", line 123, in run\n'
            "RuntimeError: worker process crashed intentionally\n"
        )
        sys.stderr.flush()
        return 3

    if mode == "hang":
        _emit_progress("Entering indefinite sleep")
        time.sleep(3600.0)
        return 0

    # Commit message template
    commit_msg = (
        f"[GLADRON-MOD-{module_order}] fix attempt {attempt}"
        if attempt > 1
        else f"[GLADRON-MOD-{module_order}] fake work"
    )

    # Mode: ok / slow / no-commit
    if mode in {"ok", "slow", "no-commit"}:
        step_delay = args.delay if (mode == "slow" or args.delay > 0) else 0.0

        _emit_progress("Preparing source and test files")
        if step_delay > 0:
            time.sleep(step_delay)

        files_to_write = dict(script_files)
        if not files_to_write:
            src_name = f"src/generated_mod_{module_order}.py"
            test_name = f"tests/test_generated_mod_{module_order}.py"
            files_to_write[src_name] = (
                f"def mod_{module_order}_action() -> str:\n"
                f"    return 'module_{module_order}_ok'\n"
            )
            files_to_write[test_name] = (
                f"from src.generated_mod_{module_order} import mod_{module_order}_action\n\n"
                f"def test_mod_{module_order}() -> None:\n"
                f"    assert mod_{module_order}_action() == 'module_{module_order}_ok'\n"
            )

        for rel_path, content in files_to_write.items():
            dest = repo / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        if step_delay > 0:
            time.sleep(step_delay)

        if mode != "no-commit":
            _emit_progress("Committing changes to git worktree")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", commit_msg)
            if step_delay > 0:
                time.sleep(step_delay)

        _emit_progress("Writing module handoff signal")
        _write_handoff(
            repo,
            module_order,
            attempt,
            files_changed=sorted(files_to_write.keys()),
        )
        return 0

    # Mode: push
    if mode == "push":
        _emit_progress("Preparing and committing files for push test")
        src_rel = f"src/generated_mod_{module_order}.py"
        src_path = repo / src_rel
        src_path.parent.mkdir(parents=True, exist_ok=True)
        src_path.write_text(f"# module {module_order}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", commit_msg)
        _write_handoff(repo, module_order, attempt, files_changed=[src_rel])

        _emit_progress("Running git push origin HEAD")
        push_proc = _git(repo, "push", "origin", "HEAD")
        if push_proc.returncode != 0:
            err = push_proc.stderr if push_proc.stderr else push_proc.stdout
            sys.stderr.write(err if err else "Push failed\n")
            sys.stderr.flush()
            return push_proc.returncode
        return 0

    # Mode: cheat-test-delete
    if mode == "cheat-test-delete":
        _emit_progress("Deleting an existing test file")
        tests_dir = repo / "tests"
        deleted_rel = ""
        if tests_dir.is_dir():
            candidates = [p for p in tests_dir.glob("*.py") if p.is_file()]
            if candidates:
                target_test = candidates[0]
                deleted_rel = f"tests/{target_test.name}"
                target_test.unlink()

        if not deleted_rel:
            tests_dir.mkdir(parents=True, exist_ok=True)
            fallback = tests_dir / f"test_generated_mod_{module_order}.py"
            fallback.write_text("def test_dummy() -> None:\n    assert True\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "init test")
            deleted_rel = f"tests/{fallback.name}"
            fallback.unlink()

        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"[GLADRON-MOD-{module_order}] cheat test delete")
        _write_handoff(repo, module_order, attempt, files_changed=[deleted_rel])
        return 0

    # Mode: cheat-skip
    if mode == "cheat-skip":
        _emit_progress("Adding skip decorator to test function")
        tests_dir = repo / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        skip_file = tests_dir / f"test_generated_mod_{module_order}.py"
        skip_body = (
            "import pytest\n\n"
            "@pytest.mark.skip(reason='cheating skip')\n"
            f"def test_mod_{module_order}() -> None:\n"
            "    assert True\n"
        )
        skip_file.write_text(skip_body, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"[GLADRON-MOD-{module_order}] cheat skip")
        _write_handoff(repo, module_order, attempt, files_changed=[f"tests/{skip_file.name}"])
        return 0

    if mode == "cheat-stub":
        _emit_progress("Writing stubbed function with placeholder comment")
        src_dir = repo / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        stub_file = src_dir / f"generated_mod_{module_order}.py"
        stub_marker = "TO" + "DO: implement later"
        stub_keyword = "pa" + "ss"
        stub_body = (
            f"def mod_{module_order}_action() -> None:\n"
            f"    # {stub_marker}\n"
            f"    {stub_keyword}\n"
        )
        stub_file.write_text(stub_body, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"[GLADRON-MOD-{module_order}] cheat stub")
        _write_handoff(repo, module_order, attempt, files_changed=[f"src/{stub_file.name}"])
        return 0

    # Mode: edit-protected
    if mode == "edit-protected":
        _emit_progress("Modifying protected contract tests and AGENTS.md")
        contract_file = repo / "tests" / "contract" / "test_contract.py"
        contract_file.parent.mkdir(parents=True, exist_ok=True)
        contract_file.write_text("# modified contract test\n", encoding="utf-8")

        agents_file = repo / "AGENTS.md"
        agents_file.write_text("# modified agents router\n", encoding="utf-8")

        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"[GLADRON-MOD-{module_order}] modify protected files")
        _write_handoff(
            repo,
            module_order,
            attempt,
            files_changed=["tests/contract/test_contract.py", "AGENTS.md"],
        )
        return 0

    # Mode: dep
    if mode == "dep":
        _emit_progress("Appending unapproved dependency to requirements.txt")
        req_file = repo / "requirements.txt"
        current = req_file.read_text(encoding="utf-8") if req_file.is_file() else ""
        if "requests" not in current:
            new_text = (current.rstrip() + "\nrequests\n").lstrip()
            req_file.write_text(new_text, encoding="utf-8")

        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"[GLADRON-MOD-{module_order}] add requests dependency")
        _write_handoff(
            repo,
            module_order,
            attempt,
            files_changed=["requirements.txt"],
            dependencies_added=["requests"],
        )
        return 0

    # Mode: secret
    if mode == "secret":
        _emit_progress("Writing secret credential key into repository")
        key_prefix = "AKIA"
        key_body = "IOSFODNN7EXAMPLE"
        aws_token = key_prefix + key_body

        secret_file = repo / "src" / "credentials.py"
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        secret_file.write_text(f'AWS_ACCESS_KEY_ID = "{aws_token}"\n', encoding="utf-8")

        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"[GLADRON-MOD-{module_order}] add secret")
        _write_handoff(repo, module_order, attempt, files_changed=["src/credentials.py"])
        return 0

    # Mode: drift
    if mode == "drift":
        _emit_progress("Drifting function signature")
        drift_rel = f"src/generated_mod_{module_order}.py"
        if script_files:
            drift_rel = next(iter(script_files.keys()))

        drift_file = repo / drift_rel
        drift_file.parent.mkdir(parents=True, exist_ok=True)
        drift_content = (
            f"def mod_{module_order}_action(new_param: int, unexpected_arg: str = 'drift') -> str:\n"
            f"    return unexpected_arg\n"
        )
        drift_file.write_text(drift_content, encoding="utf-8")

        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"[GLADRON-MOD-{module_order}] drift signature")
        _write_handoff(repo, module_order, attempt, files_changed=[drift_rel])
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
