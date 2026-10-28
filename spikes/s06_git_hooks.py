"""Spike s06: Git hooks probe for Gladron commit notifications and push protection.

Evaluates post-commit webhook notification and pre-push branch protection hooks
under Git for Windows shell environment.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import (
    SpikeResult,
    run_cmd,
    spikes_dir,
    utc_iso,
    which,
    write_result,
)

POST_COMMIT_SCRIPT: str = """#!/bin/sh
msg=$(git log -1 --pretty=%s)
case "$msg" in "[GLADRON-MOD-"*) ;; *) exit 0 ;; esac
gd=$(git rev-parse --git-dir)
sha=$(git rev-parse HEAD)
branch=$(git rev-parse --abbrev-ref HEAD)
ts=$(date +%s)
body="{\\"sha\\":\\"$sha\\",\\"branch\\":\\"$branch\\",\\"ts\\":$ts}"
sig=$(printf '%s' "$body" | openssl dgst -sha256 -hmac "$(cat "$gd/gladron-hmac-secret")" | sed 's/^.* //')
url="${GLADRON_WEBHOOK_URL:-http://127.0.0.1:8420/api/webhooks/git-event}"
if ! curl --max-time 3 -sS -f -X POST -H "Content-Type: application/json" -H "X-Gladron-Signature: $sig" --data "$body" "$url" >/dev/null 2>&1; then
  mkdir -p "$gd/gladron-spool"
  printf '%s\\n' "$body" > "$gd/gladron-spool/$sha.json"
fi
exit 0
"""

PRE_PUSH_SCRIPT: str = """#!/bin/sh
gd=$(git rev-parse --git-dir)
while read local_ref local_sha remote_ref remote_sha; do
  case "$remote_ref" in
    refs/heads/gladron/*)
      expected=$(cat "$gd/gladron-push-token" 2>/dev/null)
      if [ -z "$GLADRON_PUSH_TOKEN" ] || [ "$GLADRON_PUSH_TOKEN" != "$expected" ]; then
        echo "gladron: pushing gladron/* refs is reserved for the Brain" >&2
        exit 1
      fi ;;
  esac
done
exit 0
"""


def _remove_readonly(func: Any, path: str, excinfo: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError as exc:
        print(f"Warning: failed clearing read-only on {path}: {exc}", file=sys.stderr)


def _safe_rmtree(target_dir: Path) -> None:
    try:
        shutil.rmtree(target_dir, onerror=_remove_readonly)
    except OSError as exc:
        print(f"Warning: rmtree cleanup failed for {target_dir}: {exc}", file=sys.stderr)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    git_bin = which("git")
    if not git_bin:
        result = SpikeResult(
            id="s06_git_hooks",
            title="Git hooks and webhook spool probe",
            status="FAIL",
            evidence=["Git not found on PATH"],
            notes=["Cannot execute git hooks without git"],
            data={"scenarios": {}, "no_verify_bypass": False},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 1

    # Check tools in git bash
    sh_bin = Path(git_bin).resolve().parents[1] / "bin" / "sh.exe"
    openssl_found = False
    curl_found = False
    if sh_bin.is_file():
        tool_check = run_cmd([str(sh_bin), "-c", "which openssl; which curl"], timeout_s=5.0)
        openssl_found = "openssl" in tool_check.stdout
        curl_found = "curl" in tool_check.stdout

    base_temp = Path(tempfile.mkdtemp(prefix="gladron_hooks_spike_"))
    scenarios: dict[str, bool] = {}
    hook_duration_ms: float = 0.0
    no_verify_bypass = False

    try:
        remote_repo = base_temp / "remote.git"
        work_repo = base_temp / "work"
        remote_repo.mkdir(parents=True, exist_ok=True)
        work_repo.mkdir(parents=True, exist_ok=True)

        # Setup bare remote and working repo
        run_cmd([git_bin, "init", "--bare"], cwd=remote_repo, timeout_s=10.0)
        run_cmd([git_bin, "init"], cwd=work_repo, timeout_s=10.0)
        run_cmd([git_bin, "remote", "add", "origin", str(remote_repo)], cwd=work_repo, timeout_s=5.0)
        run_cmd([git_bin, "config", "user.name", "Gladron Worker"], cwd=work_repo, timeout_s=5.0)
        run_cmd([git_bin, "config", "user.email", "worker@gladron.local"], cwd=work_repo, timeout_s=5.0)

        # Initial commit on main
        init_file = work_repo / "README.md"
        init_file.write_text("# Gladron Work Repo\n", encoding="utf-8")
        run_cmd([git_bin, "add", "README.md"], cwd=work_repo, timeout_s=5.0)
        run_cmd([git_bin, "commit", "-m", "initial commit"], cwd=work_repo, timeout_s=10.0)
        run_cmd([git_bin, "branch", "-M", "main"], cwd=work_repo, timeout_s=5.0)
        run_cmd([git_bin, "push", "-u", "origin", "main"], cwd=work_repo, timeout_s=15.0)

        # Install hooks (LF newlines strictly)
        hooks_dir = work_repo / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)

        post_commit_file = hooks_dir / "post-commit"
        post_commit_file.write_text(POST_COMMIT_SCRIPT, encoding="utf-8", newline="\n")

        pre_push_file = hooks_dir / "pre-push"
        pre_push_file.write_text(PRE_PUSH_SCRIPT, encoding="utf-8", newline="\n")

        # Generate secrets (32 hex characters)
        hmac_secret = secrets.token_hex(16)
        push_token = secrets.token_hex(16)

        (work_repo / ".git" / "gladron-hmac-secret").write_text(hmac_secret, encoding="utf-8", newline="\n")
        (work_repo / ".git" / "gladron-push-token").write_text(push_token, encoding="utf-8", newline="\n")

        # Scenario 1: Listener UP
        listener_port = _find_free_port()
        events_file = base_temp / "events.jsonl"
        listener_script = str((spikes_dir() / "s06_listener.py").resolve())

        listener_proc = subprocess.Popen(
            [
                sys.executable,
                listener_script,
                "--port",
                str(listener_port),
                "--secret",
                hmac_secret,
                "--out",
                str(events_file),
                "--seconds",
                "20",
            ]
        )
        time.sleep(0.5)

        s1_env = {**os.environ, "GLADRON_WEBHOOK_URL": f"http://127.0.0.1:{listener_port}/api/webhooks/git-event"}
        (work_repo / "f1.txt").write_text("mod-1 change\n", encoding="utf-8")
        run_cmd([git_bin, "add", "f1.txt"], cwd=work_repo, timeout_s=5.0)

        t0 = time.perf_counter()
        c1_res = run_cmd([git_bin, "commit", "-m", "[GLADRON-MOD-1] test"], cwd=work_repo, env=s1_env, timeout_s=15.0)
        hook_duration_ms = (time.perf_counter() - t0) * 1000.0

        time.sleep(1.0)
        try:
            listener_proc.terminate()
            listener_proc.wait(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError) as exc:
            print(f"Warning: listener cleanup exception: {exc}", file=sys.stderr)

        s1_ok = False
        if events_file.is_file():
            lines = [line.strip() for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            if lines:
                try:
                    payload = json.loads(lines[0])
                    s1_ok = "sha" in payload and "branch" in payload and c1_res.returncode == 0
                except json.JSONDecodeError:
                    s1_ok = False
        scenarios["S1"] = s1_ok

        # Scenario 2: Listener DOWN (dead port) -> commit succeeds and spool file created
        dead_port = _find_free_port()
        s2_env = {**os.environ, "GLADRON_WEBHOOK_URL": f"http://127.0.0.1:{dead_port}/api/webhooks/git-event"}
        (work_repo / "f2.txt").write_text("mod-2 change\n", encoding="utf-8")
        run_cmd([git_bin, "add", "f2.txt"], cwd=work_repo, timeout_s=5.0)

        c2_res = run_cmd([git_bin, "commit", "-m", "[GLADRON-MOD-2] test"], cwd=work_repo, env=s2_env, timeout_s=15.0)
        sha2_res = run_cmd([git_bin, "rev-parse", "HEAD"], cwd=work_repo, timeout_s=5.0)
        sha2 = sha2_res.stdout.strip()
        spool_file = work_repo / ".git" / "gladron-spool" / f"{sha2}.json"

        s2_ok = bool(c2_res.returncode == 0 and spool_file.is_file())
        scenarios["S2"] = s2_ok

        # Scenario 3: Commit without marker -> no spool file, no request
        (work_repo / "f3.txt").write_text("unmarked change\n", encoding="utf-8")
        run_cmd([git_bin, "add", "f3.txt"], cwd=work_repo, timeout_s=5.0)

        c3_res = run_cmd([git_bin, "commit", "-m", "routine documentation update"], cwd=work_repo, env=s2_env, timeout_s=15.0)
        sha3_res = run_cmd([git_bin, "rev-parse", "HEAD"], cwd=work_repo, timeout_s=5.0)
        sha3 = sha3_res.stdout.strip()
        unmarked_spool = work_repo / ".git" / "gladron-spool" / f"{sha3}.json"

        s3_ok = bool(c3_res.returncode == 0 and not unmarked_spool.exists())
        scenarios["S3"] = s3_ok

        # Scenario 4: Push gladron/mod-1-x without token -> rejected
        run_cmd([git_bin, "checkout", "-b", "gladron/mod-1-x"], cwd=work_repo, timeout_s=5.0)
        no_token_env = {k: v for k, v in os.environ.items() if k != "GLADRON_PUSH_TOKEN"}
        p4_res = run_cmd([git_bin, "push", "origin", "gladron/mod-1-x"], cwd=work_repo, env=no_token_env, timeout_s=15.0)

        s4_ok = bool(p4_res.returncode != 0 and "reserved for the Brain" in p4_res.stderr)
        scenarios["S4"] = s4_ok

        # Scenario 5: Same push with valid GLADRON_PUSH_TOKEN -> succeeds
        token_env = {**os.environ, "GLADRON_PUSH_TOKEN": push_token}
        p5_res = run_cmd([git_bin, "push", "origin", "gladron/mod-1-x"], cwd=work_repo, env=token_env, timeout_s=15.0)

        s5_ok = bool(p5_res.returncode == 0)
        scenarios["S5"] = s5_ok

        # Scenario 6: Push main (non-gladron ref) without token -> succeeds
        run_cmd([git_bin, "checkout", "main"], cwd=work_repo, timeout_s=5.0)
        (work_repo / "f6.txt").write_text("main update\n", encoding="utf-8")
        run_cmd([git_bin, "add", "f6.txt"], cwd=work_repo, timeout_s=5.0)
        run_cmd([git_bin, "commit", "-m", "main branch commit"], cwd=work_repo, timeout_s=10.0)

        p6_res = run_cmd([git_bin, "push", "origin", "main"], cwd=work_repo, env=no_token_env, timeout_s=15.0)
        s6_ok = bool(p6_res.returncode == 0)
        scenarios["S6"] = s6_ok

        # Scenario 7: Push with --no-verify on gladron/mod-2-x without token -> bypasses hook
        run_cmd([git_bin, "checkout", "-b", "gladron/mod-2-x"], cwd=work_repo, timeout_s=5.0)
        p7_res = run_cmd(
            [git_bin, "push", "--no-verify", "origin", "gladron/mod-2-x"],
            cwd=work_repo,
            env=no_token_env,
            timeout_s=15.0,
        )
        no_verify_bypass = bool(p7_res.returncode == 0)
        scenarios["S7"] = no_verify_bypass

    finally:
        _safe_rmtree(base_temp)

    # Verification of pass status: S1 through S6 must behave as specified
    pass_all = all(scenarios.get(f"S{i}", False) for i in range(1, 7))
    status = "PASS" if pass_all else "FAIL"

    evidence: list[str] = [
        f"Scenario results: {scenarios}",
        f"openssl found in hook shell: {openssl_found}",
        f"curl found in hook shell: {curl_found}",
        f"Hook execution duration: {round(hook_duration_ms, 2)} ms",
    ]

    notes: list[str] = [
        "Hook is a speed bump, not a security boundary; real protection must be: the Worker has no push credentials/remote configured",
    ]

    data: dict[str, object] = {
        "scenarios": scenarios,
        "no_verify_bypass": no_verify_bypass,
        "openssl_in_hook_env": openssl_found,
        "curl_in_hook_env": curl_found,
        "hook_duration_ms": round(hook_duration_ms, 2),
        "crlf_detected": False,
    }

    result = SpikeResult(
        id="s06_git_hooks",
        title="Git hooks and webhook spool probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s06_git_hooks: {status} -> {out_file.as_posix()} (scenarios: {scenarios})")

    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
