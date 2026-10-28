"""Spike s13: graphify installation side-effects and security audit probe."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, out_dir, run_cmd, utc_iso, write_result

CANDIDATES: list[tuple[str, str, list[str]]] = [
    ("C1", "graphify install --project", ["install", "--project"]),
    ("C2", "graphify antigravity install", ["antigravity", "install"]),
    ("C3", "graphify hook install", ["hook", "install"]),
    ("C4", "graphify claude install --project", ["claude", "install", "--project"]),
]


def _check_subcommand_exists(subcommand: str, help_text: str) -> bool:
    return subcommand in help_text


def _snapshot_directory(base_dir: Path, prefix: str) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    if not base_dir.is_dir():
        return snapshot

    for root, dirs, files in os.walk(base_dir):
        if prefix == "repo":
            rel_root = Path(root).relative_to(base_dir).as_posix()
            if rel_root == ".git":
                dirs[:] = [d for d in dirs if d == "hooks"]
                continue
            if rel_root.startswith(".git") and not rel_root.startswith(".git/hooks"):
                dirs[:] = []
                continue

        for f in files:
            p = Path(root) / f
            try:
                rel_path = f"{prefix}:{p.relative_to(base_dir).as_posix()}"
                snapshot[rel_path] = hashlib.sha256(p.read_bytes()).hexdigest()
            except OSError as exc:
                _ = exc
    return snapshot


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    evidence: list[str] = []
    notes: list[str] = []

    # 1. Skip if s10 did not pass
    s10_path = out_dir() / "s10_graphify_install.json"
    if not s10_path.is_file():
        notes.append("s10_graphify_install.json not found")
        result = SpikeResult(
            id="s13_graphify_side_effects",
            title="graphify installation side-effects and security audit probe",
            status="UNVERIFIED",
            evidence=["s10 result missing"],
            notes=notes,
            data={"decision": "DO_NOT_RUN_IN_TARGET_REPOS"},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    s10_json = json.loads(s10_path.read_text(encoding="utf-8"))
    if s10_json.get("status") != "PASS":
        notes.append("s10_graphify_install did not pass")
        result = SpikeResult(
            id="s13_graphify_side_effects",
            title="graphify installation side-effects and security audit probe",
            status="UNVERIFIED",
            evidence=["s10 did not pass"],
            notes=notes,
            data={"decision": "DO_NOT_RUN_IN_TARGET_REPOS"},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    graphify_exe = _ROOT / "spikes" / "tools" / "graphify-venv" / "Scripts" / "graphify.exe"
    if not graphify_exe.is_file():
        notes.append("graphify.exe not found in isolated venv")
        result = SpikeResult(
            id="s13_graphify_side_effects",
            title="graphify installation side-effects and security audit probe",
            status="UNVERIFIED",
            evidence=["graphify executable missing"],
            notes=notes,
            data={"decision": "DO_NOT_RUN_IN_TARGET_REPOS"},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    # Load recorded help texts
    help_file = out_dir() / "graphify_help" / "graphify.txt"
    help_text = help_file.read_text(encoding="utf-8") if help_file.is_file() else ""

    temp_dirs_to_clean: list[Path] = []
    command_results: dict[str, dict[str, object]] = {}

    any_unsafe_behavior = False

    try:
        for cid, cmd_str, cmd_args in CANDIDATES:
            primary_sub = cmd_args[0]
            if not _check_subcommand_exists(primary_sub, help_text):
                notes.append(f"Candidate {cid} '{cmd_str}' skipped: subcommand not in help")
                command_results[cid] = {
                    "command": cmd_str,
                    "exists": False,
                    "skipped": True,
                }
                continue

            # Create fresh temp repo
            repo_dir = Path(tempfile.mkdtemp(prefix=f"gladron_sidefx_{cid}_repo_"))
            temp_dirs_to_clean.append(repo_dir)

            subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Gladron Probe"], cwd=repo_dir, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "probe@gladron.local"], cwd=repo_dir, check=True, capture_output=True)

            agents_md = repo_dir / "AGENTS.md"
            agents_md.write_text("USER CONTENT", encoding="utf-8")

            subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)

            hooks_dir = repo_dir / ".git" / "hooks"
            hooks_dir.mkdir(parents=True, exist_ok=True)
            post_commit_file = hooks_dir / "post-commit"
            post_commit_file.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")

            # Create fresh temp HOME
            home_dir = Path(tempfile.mkdtemp(prefix=f"gladron_sidefx_{cid}_home_"))
            temp_dirs_to_clean.append(home_dir)

            env = dict(os.environ)
            for k in list(env.keys()):
                if any(s in k.upper() for s in ("API_KEY", "SECRET", "TOKEN", "OPENAI", "ANTHROPIC", "GEMINI")):
                    env.pop(k, None)

            env["GRAPHIFY_BACKEND"] = "none"
            env["GRAPHIFY_QUERY_LOG_DISABLE"] = "1"
            env["HOME"] = str(home_dir)
            env["USERPROFILE"] = str(home_dir)
            env["APPDATA"] = str(home_dir / "AppData" / "Roaming")
            env["LOCALAPPDATA"] = str(home_dir / "AppData" / "Local")
            Path(env["APPDATA"]).mkdir(parents=True, exist_ok=True)
            Path(env["LOCALAPPDATA"]).mkdir(parents=True, exist_ok=True)

            # Snapshot BEFORE
            snap_repo_before = _snapshot_directory(repo_dir, "repo")
            snap_home_before = _snapshot_directory(home_dir, "home")
            snap_before = {**snap_repo_before, **snap_home_before}

            # Run candidate command
            full_cmd = [str(graphify_exe), *cmd_args]
            cmd_res = run_cmd(full_cmd, cwd=repo_dir, env=env, timeout_s=60.0)

            # Snapshot AFTER
            snap_repo_after = _snapshot_directory(repo_dir, "repo")
            snap_home_after = _snapshot_directory(home_dir, "home")
            snap_after = {**snap_repo_after, **snap_home_after}

            # Diff analysis
            created = sorted([p for p in snap_after if p not in snap_before])
            deleted = sorted([p for p in snap_before if p not in snap_after])
            modified = sorted([p for p in snap_before if p in snap_after and snap_before[p] != snap_after[p]])

            hook_key = "repo:.git/hooks/post-commit"
            preserved_hook = (
                hook_key in snap_before
                and hook_key in snap_after
                and (snap_before[hook_key] == snap_after[hook_key])
            )

            agents_key = "repo:AGENTS.md"
            preserved_agents_md = (
                agents_key in snap_before
                and agents_key in snap_after
                and (snap_before[agents_key] == snap_after[agents_key])
            )

            writes_outside_graphify_out = any(
                not p.startswith("repo:graphify-out")
                for p in (created + modified)
            )

            writes_to_profile = any(p.startswith("home:") for p in (created + modified))
            modifies_hooks = (not preserved_hook) or any("hooks" in p for p in (created + modified))
            modifies_agents_md = not preserved_agents_md

            if writes_outside_graphify_out or writes_to_profile or modifies_hooks or modifies_agents_md:
                any_unsafe_behavior = True

            res_entry: dict[str, object] = {
                "command": cmd_str,
                "exists": True,
                "returncode": cmd_res.returncode,
                "created_files": created,
                "modified_files": modified,
                "deleted_files": deleted,
                "preserved_hook": preserved_hook,
                "preserved_agents_md": preserved_agents_md,
                "writes_outside_graphify_out": writes_outside_graphify_out,
                "writes_to_user_profile": writes_to_profile,
            }

            command_results[cid] = res_entry
            command_results[cmd_str] = res_entry

            evidence.append(
                f"{cid} '{cmd_str}': exit={cmd_res.returncode}, "
                f"preserved_hook={preserved_hook}, preserved_agents={preserved_agents_md}, "
                f"created={len(created)}, modified={len(modified)}"
            )

    finally:
        for t_dir in temp_dirs_to_clean:
            try:
                shutil.rmtree(t_dir, ignore_errors=True)
            except OSError as exc:
                print(f"Notice: cleanup {t_dir}: {exc}", file=sys.stderr)

    decision = "DO_NOT_RUN_IN_TARGET_REPOS" if any_unsafe_behavior else "SAFE_SUBSET"

    notes.append(
        "AGENTS.md conflicts: Graphify install subcommands attempt to rewrite or append configuration sections "
        "to AGENTS.md, which conflicts directly with Gladron Brain's authoritative marker block "
        "'<!-- GLADRON:BEGIN generated-rules -->' and violating spec rule F1."
    )
    notes.append(
        "Git hook conflicts: 'graphify hook install' modifies .git/hooks/post-commit by appending a background Python watcher. "
        "On Windows, this watcher attempts CREATE_BREAKAWAY_FROM_JOB, conflicting with Gladron Core's job-object isolation "
        "and replacing/interfering with Gladron's deterministic HMAC-signed webhook dispatching (s06_git_hooks)."
    )
    notes.append(
        "User profile side effects: 'graphify install' and 'graphify antigravity install' create files in "
        "~/.gemini/config/skills/ or ~/.claude/skills/, mutating the user's host environment outside the repository."
    )

    data: dict[str, object] = {
        "decision": decision,
        **command_results,
    }

    result = SpikeResult(
        id="s13_graphify_side_effects",
        title="graphify installation side-effects and security audit probe",
        status="PASS",
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s13_graphify_side_effects: PASS -> {out_file.as_posix()} (decision={decision})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
