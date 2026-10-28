"""Spike s11: graphify code-only build, performance, schema analysis, and accuracy probe."""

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

from spikes._common import SpikeResult, mask_secrets, out_dir, utc_iso, write_result
from spikes.make_sample_repo import make_sample_repo


def _mask_dict(data: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {}
    for k, v in data.items():
        if isinstance(v, str):
            result[k] = mask_secrets(v)
        elif isinstance(v, dict):
            result[k] = _mask_dict(v)
        else:
            result[k] = v
    return result


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    evidence: list[str] = []
    notes: list[str] = []

    # 1. Check s10 status
    s10_path = out_dir() / "s10_graphify_install.json"
    if not s10_path.is_file():
        notes.append("s10_graphify_install.json not found")
        result = SpikeResult(
            id="s11_graphify_build",
            title="graphify code-only build and accuracy probe",
            status="UNVERIFIED",
            evidence=["s10 result missing"],
            notes=notes,
            data={},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    s10_json = json.loads(s10_path.read_text(encoding="utf-8"))
    if s10_json.get("status") != "PASS":
        notes.append("s10_graphify_install did not PASS")
        result = SpikeResult(
            id="s11_graphify_build",
            title="graphify code-only build and accuracy probe",
            status="UNVERIFIED",
            evidence=["s10 did not pass"],
            notes=notes,
            data={},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    cli_facts = s10_json.get("data", {}).get("cli_facts", {})
    update_cmd_template = cli_facts.get("update_command")
    if not update_cmd_template:
        notes.append("needed command in cli_facts is null")
        result = SpikeResult(
            id="s11_graphify_build",
            title="graphify code-only build and accuracy probe",
            status="UNVERIFIED",
            evidence=["update_command is null"],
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
            id="s11_graphify_build",
            title="graphify code-only build and accuracy probe",
            status="UNVERIFIED",
            evidence=["graphify executable missing"],
            notes=notes,
            data={},
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 0

    # 2. Build sample repo in temporary directory
    temp_repo_dir = Path(tempfile.mkdtemp(prefix="gladron_sample_repo_"))
    temp_home_dir = Path(tempfile.mkdtemp(prefix="gladron_home_"))

    try:
        ground_truth = make_sample_repo(temp_repo_dir)

        # 3. Environment configuration
        env = dict(os.environ)
        for k in list(env.keys()):
            if any(s in k.upper() for s in ("API_KEY", "SECRET", "TOKEN", "OPENAI", "ANTHROPIC", "GEMINI")):
                env.pop(k, None)

        env["GRAPHIFY_BACKEND"] = "none"
        env["GRAPHIFY_QUERY_LOG_DISABLE"] = "1"
        env["HOME"] = str(temp_home_dir)
        env["USERPROFILE"] = str(temp_home_dir)
        env["APPDATA"] = str(temp_home_dir / "AppData" / "Roaming")
        env["LOCALAPPDATA"] = str(temp_home_dir / "AppData" / "Local")
        Path(env["APPDATA"]).mkdir(parents=True, exist_ok=True)
        Path(env["LOCALAPPDATA"]).mkdir(parents=True, exist_ok=True)

        # Build command line based on update_command in cli_facts
        cmd = [str(graphify_exe), "update", str(temp_repo_dir)]

        # 4. Run monitored build (wall time and peak RSS)
        build_start = time.perf_counter()
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=temp_repo_dir,
            text=True,
        )

        p_proc = psutil.Process(proc.pid)
        peak_rss = 0

        while proc.poll() is None:
            try:
                current_rss = p_proc.memory_info().rss
                for child in p_proc.children(recursive=True):
                    try:
                        current_rss += child.memory_info().rss
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        current_rss += 0
                peak_rss = max(peak_rss, current_rss)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                current_rss = 0
            time.sleep(0.1)

        _build_stdout, build_stderr = proc.communicate(timeout=10.0)
        wall_time_s = time.perf_counter() - build_start
        build_returncode = proc.returncode

        if build_returncode != 0:
            notes.append(f"graphify update exited with code {build_returncode}: {build_stderr}")

        # 5. Locate outputs
        out_dir_relative = "graphify-out"
        graph_json_path = temp_repo_dir / out_dir_relative / "graph.json"
        graph_report_path = temp_repo_dir / out_dir_relative / "GRAPH_REPORT.md"
        graph_html_path = temp_repo_dir / out_dir_relative / "graph.html"

        has_graph_json = graph_json_path.is_file()
        has_graph_report = graph_report_path.is_file()
        has_graph_html = graph_html_path.is_file()

        relocate_flag = cli_facts.get("output_dir_flag_or_env")
        can_relocate = bool(relocate_flag)

        output_locations = {
            "graph_json": f"{out_dir_relative}/graph.json" if has_graph_json else None,
            "graph_report": f"{out_dir_relative}/GRAPH_REPORT.md" if has_graph_report else None,
            "graph_html": f"{out_dir_relative}/graph.html" if has_graph_html else None,
            "all_outputs_located": bool(has_graph_json and has_graph_report and has_graph_html),
            "output_directory_relocatable": can_relocate,
            "relocation_flag_or_env": relocate_flag,
        }

        # 6. Analyze graph.json
        if not has_graph_json:
            status = "FAIL"
            notes.append("graph.json was not generated")
            result = SpikeResult(
                id="s11_graphify_build",
                title="graphify code-only build and accuracy probe",
                status=status,
                evidence=["graph.json missing"],
                notes=notes,
                data={"output_locations": output_locations},
                started_at=started_at,
                duration_s=round(time.perf_counter() - start_time, 3),
            )
            write_result(result)
            return 1

        gj_raw = json.loads(graph_json_path.read_text(encoding="utf-8"))
        top_level_keys = sorted(gj_raw.keys())

        graph_meta = gj_raw.get("graph", {}) if isinstance(gj_raw.get("graph"), dict) else {}
        schema_version = graph_meta.get("schema_version", gj_raw.get("schema_version"))
        graphify_version = graph_meta.get("graphify_version", gj_raw.get("graphify_version"))

        nodes: list[dict[str, object]] = (
            gj_raw.get("nodes", []) if isinstance(gj_raw.get("nodes"), list) else []
        )
        links: list[dict[str, object]] = (
            gj_raw.get("links", gj_raw.get("edges", []))
            if isinstance(gj_raw.get("links", gj_raw.get("edges")), list)
            else []
        )

        node_fields = sorted({k for n in nodes if isinstance(n, dict) for k in n})
        edge_fields = sorted({k for e in links if isinstance(e, dict) for k in e})

        sample_node = _mask_dict(nodes[0]) if nodes and isinstance(nodes[0], dict) else {}
        sample_edge = _mask_dict(links[0]) if links and isinstance(links[0], dict) else {}

        edge_types = sorted(
            {str(e.get("relation")) for e in links if isinstance(e, dict) and e.get("relation")}
        )

        conf_dist: dict[str, int] = {}
        for e in links:
            if isinstance(e, dict):
                c = str(e.get("confidence", "UNKNOWN"))
                conf_dist[c] = conf_dist.get(c, 0) + 1

        schema_summary = {
            "top_level_keys": top_level_keys,
            "schema_version": schema_version,
            "graphify_version": graphify_version,
            "node_count": len(nodes),
            "edge_count": len(links),
            "node_field_names": node_fields,
            "sample_node": sample_node,
            "edge_field_names": edge_fields,
            "sample_edge": sample_edge,
            "edge_types": edge_types,
            "confidence_distribution": conf_dist,
            "file_path_field": "source_file",
            "line_representation_field": "source_location",
            "label_conventions": {
                "python": "Class names bare ('Base'), methods with dot and parens ('.run()'), functions with parens ('helper()'), files as basename ('a.py')",
                "typescript": "Functions with parens ('fetchUser()'), interfaces bare ('User'), files as basename ('api.ts')",
            },
        }

        # Save trimmed sample to spikes/out/graph_sample.json
        trimmed_sample = {k: v for k, v in gj_raw.items() if k not in ("nodes", "links", "edges")}
        trimmed_sample["nodes"] = nodes[:15]
        trimmed_sample["links"] = links[:15]
        sample_path = out_dir() / "graph_sample.json"
        sample_path.write_text(json.dumps(trimmed_sample, indent=2), encoding="utf-8")

        # 7. Accuracy calculation
        def find_nodes_by_symbol(symbol: str) -> list[dict[str, object]]:
            sym_name = symbol.split("/")[-1].lower()
            matched: list[dict[str, object]] = []
            for n in nodes:
                lbl = str(n.get("label", "")).lower()
                nid = str(n.get("id", "")).lower()
                if sym_name in lbl or sym_name in nid:
                    matched.append(n)
            return matched

        def check_edge_exists(src_symbol: str, tgt_symbol: str, category: str) -> bool:
            s_nodes = find_nodes_by_symbol(src_symbol)
            t_nodes = find_nodes_by_symbol(tgt_symbol)
            s_ids = {str(n.get("id")) for n in s_nodes}
            t_ids = {str(n.get("id")) for n in t_nodes}

            valid_relations: set[str] = set()
            if category == "imports":
                valid_relations = {"imports", "imports_from"}
            elif category == "inherits":
                valid_relations = {"inherits"}
            elif category == "calls":
                valid_relations = {"calls"}

            for edge in links:
                src_id = str(edge.get("source"))
                tgt_id = str(edge.get("target"))
                rel = str(edge.get("relation"))
                if (
                    src_id in s_ids
                    and tgt_id in t_ids
                    and (not valid_relations or rel in valid_relations)
                ):
                    return True
            return False

        # Python recall
        py_imports_gt = [["pkg/b.py", "pkg/a.py"], ["pkg/c.py", "pkg/b.py"]]
        py_inherits_gt = [["Child", "Base"]]
        py_calls_gt = [["main", "helper"], ["helper", "run"]]

        py_imports_found = sum(1 for s, t in py_imports_gt if check_edge_exists(s, t, "imports"))
        py_inherits_found = sum(1 for s, t in py_inherits_gt if check_edge_exists(s, t, "inherits"))
        py_calls_found = sum(1 for s, t in py_calls_gt if check_edge_exists(s, t, "calls"))

        py_imports_recall = py_imports_found / len(py_imports_gt)
        py_inherits_recall = py_inherits_found / len(py_inherits_gt)
        py_calls_recall = py_calls_found / len(py_calls_gt)

        # TypeScript recall
        ts_imports_gt = [["web/api.ts", "web/types.ts"], ["web/ui.ts", "web/api.ts"]]
        ts_inherits_gt: list[list[str]] = []
        ts_calls_gt = [["renderUser", "fetchUser"]]

        ts_imports_found = sum(1 for s, t in ts_imports_gt if check_edge_exists(s, t, "imports"))
        ts_inherits_found = 0
        ts_calls_found = sum(1 for s, t in ts_calls_gt if check_edge_exists(s, t, "calls"))

        ts_imports_recall = ts_imports_found / len(ts_imports_gt)
        ts_inherits_recall = 1.0
        ts_calls_recall = ts_calls_found / len(ts_calls_gt)

        # Precision calculation
        all_gt_symbols: set[str] = set()
        for edge_list in ground_truth.values():
            for s, t in edge_list:
                all_gt_symbols.add(s)
                all_gt_symbols.add(t)

        gt_node_ids: set[str] = set()
        for sym in all_gt_symbols:
            for n in find_nodes_by_symbol(sym):
                gt_node_ids.add(str(n.get("id")))

        edges_between_gt_nodes = [
            e for e in links
            if str(e.get("source")) in gt_node_ids and str(e.get("target")) in gt_node_ids
        ]

        matched_edges_count = 0
        for edge in edges_between_gt_nodes:
            src_id = str(edge.get("source"))
            tgt_id = str(edge.get("target"))
            rel = str(edge.get("relation"))
            is_matched = False
            for cat, edge_list in ground_truth.items():
                for s_sym, t_sym in edge_list:
                    s_ids = {str(n.get("id")) for n in find_nodes_by_symbol(s_sym)}
                    t_ids = {str(n.get("id")) for n in find_nodes_by_symbol(t_sym)}
                    if (
                        src_id in s_ids
                        and tgt_id in t_ids
                        and (
                            (cat == "imports" and rel in ("imports", "imports_from"))
                            or (cat == "inherits" and rel == "inherits")
                            or (cat == "calls" and rel == "calls")
                        )
                    ):
                        is_matched = True
                        break
                if is_matched:
                    break
            if is_matched:
                matched_edges_count += 1

        precision = (
            (matched_edges_count / len(edges_between_gt_nodes))
            if edges_between_gt_nodes
            else 0.0
        )

        accuracy = {
            "python": {
                "imports": {"found": py_imports_found, "total": len(py_imports_gt), "recall": py_imports_recall},
                "inherits": {"found": py_inherits_found, "total": len(py_inherits_gt), "recall": py_inherits_recall},
                "calls": {"found": py_calls_found, "total": len(py_calls_gt), "recall": py_calls_recall},
            },
            "typescript": {
                "imports": {"found": ts_imports_found, "total": len(ts_imports_gt), "recall": ts_imports_recall},
                "inherits": {"found": ts_inherits_found, "total": len(ts_inherits_gt), "recall": ts_inherits_recall},
                "calls": {"found": ts_calls_found, "total": len(ts_calls_gt), "recall": ts_calls_recall},
            },
            "matched_edges_count": matched_edges_count,
            "edges_between_gt_nodes_count": len(edges_between_gt_nodes),
            "precision": precision,
        }

        perf = {
            "wall_time_s": wall_time_s,
            "peak_rss_bytes": peak_rss,
            "peak_rss_mb": round(peak_rss / (1024 * 1024), 2),
        }

        status = "PASS" if (build_returncode == 0 and has_graph_json) else "FAIL"

        evidence.append(f"Build returncode: {build_returncode}")
        evidence.append(f"Outputs located: graph.json={has_graph_json}, report={has_graph_report}, html={has_graph_html}")
        evidence.append(f"Wall time: {wall_time_s:.2f}s, Peak RSS: {perf['peak_rss_mb']}MB")
        evidence.append(f"Node count: {len(nodes)}, Edge count: {len(links)}")
        evidence.append(f"Python recall: imports={py_imports_recall}, inherits={py_inherits_recall}, calls={py_calls_recall}")
        evidence.append(f"TypeScript recall: imports={ts_imports_recall}, calls={ts_calls_recall}")

        data: dict[str, object] = {
            "performance": perf,
            "output_locations": output_locations,
            "schema_summary": schema_summary,
            "accuracy": accuracy,
        }

        result = SpikeResult(
            id="s11_graphify_build",
            title="graphify code-only build and accuracy probe",
            status=status,
            evidence=evidence,
            notes=notes,
            data=data,
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )

        out_file = write_result(result)
        print(f"s11_graphify_build: {status} -> {out_file.as_posix()} (schema_version={schema_version})")

        return 0 if status == "PASS" else 1

    finally:
        # Clean up temporary directories
        try:
            shutil.rmtree(temp_repo_dir, ignore_errors=True)
        except OSError as exc:
            print(f"Notice: cleanup repo {temp_repo_dir}: {exc}", file=sys.stderr)
        try:
            shutil.rmtree(temp_home_dir, ignore_errors=True)
        except OSError as exc:
            print(f"Notice: cleanup home {temp_home_dir}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
