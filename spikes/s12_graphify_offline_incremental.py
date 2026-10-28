"""Spike s12: graphify offline build, incremental update, worktree, and query error probe."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, out_dir, utc_iso, write_result
from spikes.make_sample_repo import make_sample_repo


def _get_hardened_env(temp_home: Path, offline: bool = True) -> dict[str, str]:
    env = dict(os.environ)
    for k in list(env.keys()):
        if any(s in k.upper() for s in ("API_KEY", "SECRET", "TOKEN", "OPENAI", "ANTHROPIC", "GEMINI")):
            env.pop(k, None)

    env["GRAPHIFY_BACKEND"] = "none"
    env["GRAPHIFY_QUERY_LOG_DISABLE"] = "1"
    env["HOME"] = str(temp_home)
    env["USERPROFILE"] = str(temp_home)
    env["APPDATA"] = str(temp_home / "AppData" / "Roaming")
    env["LOCALAPPDATA"] = str(temp_home / "AppData" / "Local")
    Path(env["APPDATA"]).mkdir(parents=True, exist_ok=True)
    Path(env["LOCALAPPDATA"]).mkdir(parents=True, exist_ok=True)

    if offline:
        env["HTTP_PROXY"] = "http://127.0.0.1:9"
        env["HTTPS_PROXY"] = "http://127.0.0.1:9"
        env["ALL_PROXY"] = "http://127.0.0.1:9"
        env.pop("NO_PROXY", None)

    return env


def _run_with_net_monitor(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout_s: float = 300.0,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    remote_conns: list[str] = []
    p_proc = psutil.Process(proc.pid)

    while proc.poll() is None:
        try:
            tree_pids = {proc.pid}
            for child in p_proc.children(recursive=True):
                tree_pids.add(child.pid)

            for conn in psutil.net_connections(kind="inet"):
                if conn.pid in tree_pids and conn.raddr:
                    ip = str(conn.raddr.ip)
                    if not (ip.startswith("127.") or ip == "::1" or ip == "localhost"):
                        remote_conns.append(f"{ip}:{conn.raddr.port} (status={conn.status}, pid={conn.pid})")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            _ = None
        time.sleep(0.05)

    stdout, stderr = proc.communicate(timeout=10.0)
    res = subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    return res, remote_conns


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    evidence: list[str] = []
    notes: list[str] = []

    # Check s11 status
    s11_path = out_dir() / "s11_graphify_build.json"
    if not s11_path.is_file():
        notes.append("s11_graphify_build.json not found")
        result = SpikeResult(
            id="s12_graphify_offline_incremental",
            title="graphify offline and incremental probe",
            status="UNVERIFIED",
            evidence=["s11 result missing"],
            notes=notes,
            data={},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    s11_json = json.loads(s11_path.read_text(encoding="utf-8"))
    if s11_json.get("status") != "PASS":
        notes.append("s11_graphify_build did not PASS")
        result = SpikeResult(
            id="s12_graphify_offline_incremental",
            title="graphify offline and incremental probe",
            status="UNVERIFIED",
            evidence=["s11 did not pass"],
            notes=notes,
            data={},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    graphify_exe = _ROOT / "spikes" / "tools" / "graphify-venv" / "Scripts" / "graphify.exe"
    if not graphify_exe.is_file():
        notes.append("graphify.exe not found in isolated venv")
        result = SpikeResult(
            id="s12_graphify_offline_incremental",
            title="graphify offline and incremental probe",
            status="UNVERIFIED",
            evidence=["graphify executable missing"],
            notes=notes,
            data={},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    temp_dirs_to_clean: list[Path] = []
    scenarios: dict[str, dict[str, object]] = {}
    all_remote_conns: list[str] = []

    try:
        # Common temporary environment
        home_dir = Path(tempfile.mkdtemp(prefix="gladron_offline_home_"))
        temp_dirs_to_clean.append(home_dir)
        env = _get_hardened_env(home_dir, offline=True)

        # -------------------------------------------------------------------------
        # O1: Offline build with proxy blackhole and no API keys
        # -------------------------------------------------------------------------
        repo1_dir = Path(tempfile.mkdtemp(prefix="gladron_repo1_"))
        temp_dirs_to_clean.append(repo1_dir)
        make_sample_repo(repo1_dir)

        t0 = time.perf_counter()
        res_o1, conns_o1 = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo1_dir)],
            cwd=repo1_dir,
            env=env,
        )
        t_full = time.perf_counter() - t0
        all_remote_conns.extend(conns_o1)

        gj1_path = repo1_dir / "graphify-out" / "graph.json"
        o1_ok = (res_o1.returncode == 0) and (len(conns_o1) == 0) and gj1_path.is_file()
        scenarios["O1"] = {
            "ok": o1_ok,
            "evidence": (
                f"returncode={res_o1.returncode}, remote_connections={len(conns_o1)}, "
                f"graph.json_exists={gj1_path.is_file()}, duration={t_full:.2f}s"
            ),
        }
        evidence.append(f"O1 Offline: ok={o1_ok}, remote_conns={len(conns_o1)}")

        # -------------------------------------------------------------------------
        # O2: Incremental build (modify pkg/c.py only)
        # -------------------------------------------------------------------------
        gj1_data = json.loads(gj1_path.read_text(encoding="utf-8")) if gj1_path.is_file() else {}
        nodes1 = gj1_data.get("nodes", [])

        # Record node ids for untouched files
        untouched_files = {"pkg/a.py", "pkg/b.py", "web/api.ts", "web/ui.ts", "web/types.ts"}
        untouched_ids_before = {
            str(n.get("id"))
            for n in nodes1
            if str(n.get("source_file")) in untouched_files
        }

        # Modify pkg/c.py
        c_py = repo1_dir / "pkg" / "c.py"
        c_py.write_text(
            c_py.read_text(encoding="utf-8") + "\ndef extra_c_function() -> None:\n    print('incremental')\n",
            encoding="utf-8",
        )

        t0 = time.perf_counter()
        res_o2, conns_o2 = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo1_dir)],
            cwd=repo1_dir,
            env=env,
        )
        t_inc = time.perf_counter() - t0
        all_remote_conns.extend(conns_o2)

        gj2_data = json.loads(gj1_path.read_text(encoding="utf-8")) if gj1_path.is_file() else {}
        nodes2 = gj2_data.get("nodes", [])
        untouched_ids_after = {
            str(n.get("id"))
            for n in nodes2
            if str(n.get("source_file")) in untouched_files
        }

        untouched_unchanged = bool(untouched_ids_before and (untouched_ids_before == untouched_ids_after))
        o2_ok = (res_o2.returncode == 0) and untouched_unchanged
        scenarios["O2"] = {
            "ok": o2_ok,
            "evidence": (
                f"returncode={res_o2.returncode}, full_time={t_full:.2f}s, inc_time={t_inc:.2f}s, "
                f"untouched_unchanged={untouched_unchanged}"
            ),
        }
        evidence.append(f"O2 Incremental: ok={o2_ok}, full={t_full:.2f}s, inc={t_inc:.2f}s")

        # -------------------------------------------------------------------------
        # O3: Deleted file (delete web/ui.ts)
        # -------------------------------------------------------------------------
        (repo1_dir / "web" / "ui.ts").unlink()
        res_o3, conns_o3 = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo1_dir)],
            cwd=repo1_dir,
            env=env,
        )
        all_remote_conns.extend(conns_o3)

        gj3_data = json.loads(gj1_path.read_text(encoding="utf-8")) if gj1_path.is_file() else {}
        ui_nodes_remaining = [
            str(n.get("id"))
            for n in gj3_data.get("nodes", [])
            if "ui" in str(n.get("id")).lower() or "ui.ts" in str(n.get("source_file", "")).lower()
        ]

        o3_ok = (res_o3.returncode == 0) and (len(ui_nodes_remaining) == 0)
        scenarios["O3"] = {
            "ok": o3_ok,
            "evidence": (
                f"returncode={res_o3.returncode}, ui_nodes_remaining={len(ui_nodes_remaining)}"
            ),
        }
        evidence.append(f"O3 Deleted file: ok={o3_ok}, ui_nodes_remaining={len(ui_nodes_remaining)}")

        # -------------------------------------------------------------------------
        # O4: Branch checkout (create branch, add file, switch back, update)
        # -------------------------------------------------------------------------
        repo4_dir = Path(tempfile.mkdtemp(prefix="gladron_repo4_"))
        temp_dirs_to_clean.append(repo4_dir)
        make_sample_repo(repo4_dir)

        # Ignore graphify-out in git to allow branch switching without collision
        (repo4_dir / ".gitignore").write_text("graphify-out/\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=repo4_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "ignore graphify-out"], cwd=repo4_dir, check=True, capture_output=True)

        _res_init, conns_init = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo4_dir)], cwd=repo4_dir, env=env
        )
        all_remote_conns.extend(conns_init)
        gj4_path = repo4_dir / "graphify-out" / "graph.json"
        count_master1 = len(json.loads(gj4_path.read_text(encoding="utf-8")).get("nodes", []))

        # Create branch, add file, commit
        subprocess.run(["git", "checkout", "-b", "feat-branch"], cwd=repo4_dir, check=True, capture_output=True)
        (repo4_dir / "pkg" / "d.py").write_text("def d_fn() -> None:\n    print(1)\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo4_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add d.py"], cwd=repo4_dir, check=True, capture_output=True)

        _res_b, conns_b = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo4_dir)], cwd=repo4_dir, env=env
        )
        all_remote_conns.extend(conns_b)
        count_branch = len(json.loads(gj4_path.read_text(encoding="utf-8")).get("nodes", []))

        # Switch back to master
        subprocess.run(["git", "checkout", "-f", "master"], cwd=repo4_dir, check=True, capture_output=True)
        _res_m2, conns_m2 = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo4_dir)], cwd=repo4_dir, env=env
        )
        all_remote_conns.extend(conns_m2)
        count_master2 = len(json.loads(gj4_path.read_text(encoding="utf-8")).get("nodes", []))

        o4_ok = bool(count_branch > count_master1 and count_master2 == count_master1)
        scenarios["O4"] = {
            "ok": o4_ok,
            "evidence": (
                f"master_initial={count_master1}, branch={count_branch}, "
                f"master_restored={count_master2}"
            ),
        }
        evidence.append(f"O4 Branch checkout: ok={o4_ok}, counts=({count_master1} -> {count_branch} -> {count_master2})")

        # -------------------------------------------------------------------------
        # O5: Git worktree
        # -------------------------------------------------------------------------
        wt_dir = Path(tempfile.mkdtemp(prefix="gladron_wt_"))
        temp_dirs_to_clean.append(wt_dir)
        subprocess.run(
            ["git", "worktree", "add", "-b", "wt-test-branch", str(wt_dir)],
            cwd=repo4_dir,
            check=True,
            capture_output=True,
        )

        res_o5, conns_o5 = _run_with_net_monitor(
            [str(graphify_exe), "update", str(wt_dir)], cwd=wt_dir, env=env
        )
        all_remote_conns.extend(conns_o5)

        wt_gj = wt_dir / "graphify-out" / "graph.json"
        wt_nodes = len(json.loads(wt_gj.read_text(encoding="utf-8")).get("nodes", [])) if wt_gj.is_file() else 0
        o5_ok = (res_o5.returncode == 0) and wt_gj.is_file() and (wt_nodes > 0)
        scenarios["O5"] = {
            "ok": o5_ok,
            "evidence": (
                f"returncode={res_o5.returncode}, output_file={wt_gj.as_posix()}, "
                f"nodes={wt_nodes}"
            ),
        }
        evidence.append(f"O5 Worktree: ok={o5_ok}, nodes={wt_nodes}")

        # -------------------------------------------------------------------------
        # O6: Corrupt graph
        # -------------------------------------------------------------------------
        repo6_dir = Path(tempfile.mkdtemp(prefix="gladron_repo6_"))
        temp_dirs_to_clean.append(repo6_dir)
        make_sample_repo(repo6_dir)

        _res, conns_init6 = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo6_dir)], cwd=repo6_dir, env=env
        )
        all_remote_conns.extend(conns_init6)
        gj6_path = repo6_dir / "graphify-out" / "graph.json"

        # Truncate graph.json to half its bytes
        raw_b = gj6_path.read_bytes()
        gj6_path.write_bytes(raw_b[: len(raw_b) // 2])

        q_corrupt, conns_q = _run_with_net_monitor(
            [str(graphify_exe), "query", "Base", "--graph", str(gj6_path)],
            cwd=repo6_dir,
            env=env,
        )
        all_remote_conns.extend(conns_q)

        u_corrupt, conns_u = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo6_dir)],
            cwd=repo6_dir,
            env=env,
        )
        all_remote_conns.extend(conns_u)

        # Clean failure without uncaught exception traceback
        clean_error = ("Traceback" not in q_corrupt.stderr) and ("could not load graph" in q_corrupt.stderr)
        update_clean_error = ("Traceback" not in u_corrupt.stderr) and (
            "Cannot read" in u_corrupt.stderr or "Nothing to update" in u_corrupt.stderr
        )
        o6_ok = bool((q_corrupt.returncode != 0) and clean_error and update_clean_error)
        scenarios["O6"] = {
            "ok": o6_ok,
            "evidence": (
                f"query_rc={q_corrupt.returncode}, query_clean={clean_error}, "
                f"update_rc={u_corrupt.returncode}, update_clean={update_clean_error}"
            ),
        }
        evidence.append(f"O6 Corrupt graph: ok={o6_ok}, clean_query_error={clean_error}")

        # -------------------------------------------------------------------------
        # O7: Ambiguous / unknown query exit codes
        # -------------------------------------------------------------------------
        # Restore full graph for O7
        gj6_path.write_bytes(raw_b)

        # Unknown symbol query
        q_unk, _ = _run_with_net_monitor(
            [str(graphify_exe), "query", "NonExistentSymbol123", "--graph", str(gj6_path)],
            cwd=repo6_dir,
            env=env,
        )
        # Ambiguous explain
        e_ambig, _ = _run_with_net_monitor(
            [str(graphify_exe), "explain", "run", "--graph", str(gj6_path)],
            cwd=repo6_dir,
            env=env,
        )
        # Normal query
        q_norm, _ = _run_with_net_monitor(
            [str(graphify_exe), "query", "Base", "--graph", str(gj6_path)],
            cwd=repo6_dir,
            env=env,
        )

        confirms_doc = (q_norm.returncode == 0) and (e_ambig.returncode == 3) and (q_unk.returncode == 4)
        scenarios["O7"] = {
            "ok": confirms_doc,
            "evidence": (
                f"answer_rc={q_norm.returncode} (expected 0), "
                f"ambiguous_rc={e_ambig.returncode} (expected 3), "
                f"no_match_rc={q_unk.returncode} (expected 4), confirms_docs={confirms_doc}"
            ),
        }
        evidence.append(f"O7 Exit codes: confirms_docs={confirms_doc} (0/3/4)")

        # -------------------------------------------------------------------------
        # O8: Ignore files (.graphifyignore)
        # -------------------------------------------------------------------------
        repo8_dir = Path(tempfile.mkdtemp(prefix="gladron_repo8_"))
        temp_dirs_to_clean.append(repo8_dir)
        make_sample_repo(repo8_dir)

        (repo8_dir / ".graphifyignore").write_text("web/\n", encoding="utf-8")
        res_o8, conns_o8 = _run_with_net_monitor(
            [str(graphify_exe), "update", str(repo8_dir)], cwd=repo8_dir, env=env
        )
        all_remote_conns.extend(conns_o8)

        gj8_path = repo8_dir / "graphify-out" / "graph.json"
        nodes8 = json.loads(gj8_path.read_text(encoding="utf-8")).get("nodes", []) if gj8_path.is_file() else []
        ts_nodes8 = [
            str(n.get("id"))
            for n in nodes8
            if str(n.get("source_file", "")).endswith(".ts")
        ]

        o8_ok = (res_o8.returncode == 0) and (len(ts_nodes8) == 0) and (len(nodes8) > 0)
        scenarios["O8"] = {
            "ok": o8_ok,
            "evidence": f"returncode={res_o8.returncode}, total_nodes={len(nodes8)}, ts_nodes={len(ts_nodes8)}",
        }
        evidence.append(f"O8 Ignore files: ok={o8_ok}, ts_nodes={len(ts_nodes8)}")

    finally:
        for t_dir in temp_dirs_to_clean:
            try:
                shutil.rmtree(t_dir, ignore_errors=True)
            except OSError as exc:
                print(f"Notice: cleanup {t_dir}: {exc}", file=sys.stderr)

    # Status determination: PASS if O1 (no remote conns), O2 and O6 behave acceptably
    o1_pass = scenarios.get("O1", {}).get("ok", False) and (len(all_remote_conns) == 0)
    o2_pass = scenarios.get("O2", {}).get("ok", False)
    o6_pass = scenarios.get("O6", {}).get("ok", False)

    status = "PASS" if (o1_pass and o2_pass and o6_pass) else "FAIL"

    data: dict[str, object] = {
        "scenarios": scenarios,
        "remote_connections": all_remote_conns,
    }

    result = SpikeResult(
        id="s12_graphify_offline_incremental",
        title="graphify offline and incremental probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s12_graphify_offline_incremental: {status} -> {out_file.as_posix()} (remote_conns={len(all_remote_conns)})")

    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
