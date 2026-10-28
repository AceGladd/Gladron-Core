"""Spike s01: Antigravity CLI headless adapter probe.

Probes the 'agy' command line interface in non-interactive/headless mode,
evaluating json/stream-json outputs, TTY requirements, and error shapes.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import (
    SpikeResult,
    mask_secrets,
    out_dir,
    run_cmd,
    utc_iso,
    which,
    write_result,
)


def _parse_json_safe(text: str) -> tuple[bool, list[str]]:
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return True, sorted(data.keys())
        if isinstance(data, list):
            keys: set[str] = set()
            for item in data:
                if isinstance(item, dict):
                    keys.update(item.keys())
            return True, sorted(keys)
        return True, []
    except (json.JSONDecodeError, ValueError):
        return False, []


def _parse_stream_json(text: str) -> tuple[bool, list[str]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return False, []
    keys: set[str] = set()
    for line in lines:
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                keys.update(item.keys())
        except (json.JSONDecodeError, ValueError):
            return False, []
    return True, sorted(keys)


def _detect_auth_error(text: str) -> str | None:
    lower = text.lower()
    auth_indicators = (
        "not authenticated",
        "unauthorized",
        "unauthenticated",
        "login required",
        "please log in",
        "api key missing",
        "invalid credentials",
        "auth error",
    )
    for ind in auth_indicators:
        if ind in lower:
            return text.strip()
    return None


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    cli_facts: dict[str, object] = {
        "print_flag": None,
        "json_flag": None,
        "stream_flag": None,
        "model_flag": None,
        "cwd_scoping": None,
        "needs_tty": None,
        "error_shapes": [],
    }

    agy_path = which("agy")
    if not agy_path:
        result = SpikeResult(
            id="s01_agy_headless",
            title="Antigravity headless CLI probe",
            status="UNVERIFIED",
            evidence=[],
            notes=["agy not on PATH"],
            data={
                "cli_facts": cli_facts,
                "agy_path": None,
            },
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        out_path = write_result(result)
        print(f"s01_agy_headless: UNVERIFIED (agy not on PATH) -> {out_path.as_posix()}")
        return 0

    # 2. Capture agy --version and agy --help
    ver_cmd = run_cmd([agy_path, "--version"], timeout_s=30.0)
    help_cmd = run_cmd([agy_path, "--help"], timeout_s=30.0)

    help_text = help_cmd.stdout or help_cmd.stderr
    help_lines = help_text.splitlines()[:300]
    help_file = out_dir() / "s01_agy_help.txt"
    help_file.write_text("\n".join(help_lines) + "\n", encoding="utf-8")

    evidence: list[str] = [
        f"agy found at: {agy_path}",
        f"version output: {ver_cmd.stdout.strip() or ver_cmd.stderr.strip()}",
    ]
    notes: list[str] = []

    # Inspect help text for candidate flags
    print_flag = "-p" if "-p" in help_text else None
    json_flag = "--output-format" if "--output-format" in help_text else None
    stream_flag = "stream-json" if "stream-json" in help_text else None
    model_flag = "--model" if "--model" in help_text else None

    # 3. Create a temporary git repo and run candidates
    tmp_dir = Path(tempfile.mkdtemp(prefix="gladron_agy_probe_"))
    cand_a_record: dict[str, object] = {}
    cand_b_record: dict[str, object] = {}
    auth_error_text: str | None = None
    runs_count = 2  # ver_cmd, help_cmd

    try:
        git_bin = which("git") or "git"
        run_cmd([git_bin, "init"], timeout_s=15.0, cwd=tmp_dir)
        run_cmd([git_bin, "config", "user.name", "Gladron Probe"], timeout_s=15.0, cwd=tmp_dir)
        run_cmd([git_bin, "config", "user.email", "probe@gladron.local"], timeout_s=15.0, cwd=tmp_dir)
        (tmp_dir / "README.md").write_text("# Temp\n", encoding="utf-8")
        run_cmd([git_bin, "add", "README.md"], timeout_s=15.0, cwd=tmp_dir)
        run_cmd([git_bin, "commit", "-m", "init"], timeout_s=15.0, cwd=tmp_dir)

        cand_a_args = [agy_path, "-p", "Reply with exactly the single word PONG", "--output-format", "json"]
        cand_b_args = [agy_path, "-p", "Reply with exactly the single word PONG", "--output-format", "stream-json"]

        # Run Candidate A
        res_a = run_cmd(cand_a_args, timeout_s=90.0, cwd=tmp_dir)
        runs_count += 1
        parses_a, keys_a = _parse_json_safe(res_a.stdout)
        cand_a_record = {
            "cmd": cand_a_args,
            "returncode": res_a.returncode,
            "timed_out": res_a.timed_out,
            "duration_s": res_a.duration_s,
            "stdout_snippet": mask_secrets(res_a.stdout[:2000]),
            "stderr_snippet": mask_secrets(res_a.stderr[:500]),
            "parses_json": parses_a,
            "top_level_keys": keys_a,
        }

        # Save raw stdout of (a)
        sample_json_path = out_dir() / "s01_sample_json.txt"
        sample_json_path.write_text(mask_secrets(res_a.stdout[:20000]), encoding="utf-8")

        auth_err_a = _detect_auth_error(res_a.stdout + " " + res_a.stderr)
        if auth_err_a:
            auth_error_text = auth_err_a

        # Run Candidate B
        res_b = run_cmd(cand_b_args, timeout_s=90.0, cwd=tmp_dir)
        runs_count += 1
        parses_b, keys_b = _parse_stream_json(res_b.stdout)
        cand_b_record = {
            "cmd": cand_b_args,
            "returncode": res_b.returncode,
            "timed_out": res_b.timed_out,
            "duration_s": res_b.duration_s,
            "stdout_snippet": mask_secrets(res_b.stdout[:2000]),
            "stderr_snippet": mask_secrets(res_b.stderr[:500]),
            "parses_stream_json": parses_b,
            "top_level_keys": keys_b,
        }

        auth_err_b = _detect_auth_error(res_b.stdout + " " + res_b.stderr)
        if auth_err_b and not auth_error_text:
            auth_error_text = auth_err_b

        # 4. If candidate (a) timed out and winpty is available, repeat under pseudo-terminal
        pty_record: dict[str, object] = {
            "attempted": False,
            "output_arrived": False,
        }
        if res_a.timed_out and runs_count < 6:
            try:
                from winpty import PtyProcess

                pty_record["attempted"] = True
                runs_count += 1
                proc = PtyProcess.spawn(cand_a_args, cwd=str(tmp_dir))
                collected: list[str] = []
                start_pty = time.perf_counter()
                while time.perf_counter() - start_pty < 60.0:
                    if not proc.isalive():
                        break
                    try:
                        chunk = proc.read(1024)
                        if chunk:
                            collected.append(chunk)
                    except (OSError, EOFError):
                        break
                    time.sleep(0.5)

                raw_pty = "".join(collected)
                if raw_pty.strip():
                    pty_record["output_arrived"] = True
                    pty_record["stdout_snippet"] = mask_secrets(raw_pty[:1000])
                if proc.isalive():
                    proc.terminate(force=True)
            except ImportError:
                pty_record["attempted"] = False
                notes.append("winpty not installed; ConPTY retry skipped")

        # 5. Provoke error shape
        error_shapes: list[dict[str, object]] = []
        if runs_count < 6:
            err_cmd = [agy_path, "-p", "x", "--model", "nonexistent-model-id"]
            res_err = run_cmd(err_cmd, timeout_s=30.0, cwd=tmp_dir)
            runs_count += 1
            error_shapes.append(
                {
                    "cmd": err_cmd,
                    "returncode": res_err.returncode,
                    "stdout": mask_secrets(res_err.stdout[:1000]),
                    "stderr": mask_secrets(res_err.stderr[:1000]),
                }
            )

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # 6. Status determination
    pass_a = bool(cand_a_record.get("returncode") == 0 and not cand_a_record.get("timed_out") and cand_a_record.get("parses_json"))
    pass_b = bool(cand_b_record.get("returncode") == 0 and not cand_b_record.get("timed_out") and cand_b_record.get("parses_stream_json"))

    if auth_error_text:
        status = "UNVERIFIED"
        notes.append(f"agy authentication error: {auth_error_text}")
    elif pass_a or pass_b:
        status = "PASS"
    else:
        status = "FAIL"

    # 7. Formulate cli_facts based on evidence
    needs_tty: bool | None = None
    if cand_a_record.get("timed_out") and pty_record.get("output_arrived"):
        needs_tty = True
    elif pass_a or pass_b:
        needs_tty = False

    cli_facts = {
        "print_flag": print_flag,
        "json_flag": json_flag,
        "stream_flag": stream_flag,
        "model_flag": model_flag,
        "cwd_scoping": True if (pass_a or pass_b) else None,
        "needs_tty": needs_tty,
        "error_shapes": error_shapes,
    }

    result = SpikeResult(
        id="s01_agy_headless",
        title="Antigravity headless CLI probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data={
            "cli_facts": cli_facts,
            "candidate_a": cand_a_record,
            "candidate_b": cand_b_record,
            "pty_retry": pty_record,
            "runs_count": runs_count,
        },
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s01_agy_headless: {status} -> {out_file.as_posix()}")

    return 0 if status in {"PASS", "UNVERIFIED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
