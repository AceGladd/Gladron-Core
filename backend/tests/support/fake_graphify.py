"""Fake graphify executable for provider tests."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    mode = os.environ.get("FAKE_GRAPHIFY_MODE", "")
    if mode == "hang":
        time.sleep(10.0)
        return 0
    if mode == "exit1":
        sys.stderr.write("simulated failure with exit code 1\n")
        return 1

    args = sys.argv[1:]
    if not args or "--help" in args:
        sys.stdout.write("graphify fake CLI help\n")
        return 0

    cmd = args[0]
    if cmd == "extract":
        # Build command: extract {repo} --code-only --out {out}
        out_dir: Path | None = None
        if "--out" in args:
            idx = args.index("--out")
            if idx + 1 < len(args):
                out_dir = Path(args[idx + 1])
        elif "--output" in args:
            idx = args.index("--output")
            if idx + 1 < len(args):
                out_dir = Path(args[idx + 1])
        if out_dir is None:
            out_dir = Path(args[1]) if len(args) > 1 else Path.cwd()

        target_dir = out_dir / "graphify-out"
        target_dir.mkdir(parents=True, exist_ok=True)

        if mode == "corrupt":
            (target_dir / "graph.json").write_text("{corrupt-json...", encoding="utf-8")
        elif mode == "unknown_schema":
            unknown_doc = {
                "graph": {"schema_version": 999, "graphify_version": "0.9.90"},
                "nodes": [],
                "links": [],
            }
            (target_dir / "graph.json").write_text(json.dumps(unknown_doc), encoding="utf-8")
        else:
            fixture_path = Path(__file__).resolve().parents[1] / "fixtures" / "graphify" / "graph_sample.json"
            if fixture_path.is_file():
                content = fixture_path.read_text(encoding="utf-8")
            else:
                content = json.dumps(
                    {
                        "graph": {"schema_version": 1, "graphify_version": "0.9.90"},
                        "nodes": [{"id": "n1", "label": "N1", "source_file": "a.py"}],
                        "links": [],
                    }
                )
            (target_dir / "graph.json").write_text(content, encoding="utf-8")

        sys.stdout.write("build completed\n")
        return 0

    if cmd == "update":
        repo_dir = Path(args[1]) if len(args) > 1 else Path.cwd()
        target_dir = repo_dir / "graphify-out"
        target_dir.mkdir(parents=True, exist_ok=True)
        fixture_path = Path(__file__).resolve().parents[1] / "fixtures" / "graphify" / "graph_sample.json"
        if fixture_path.is_file():
            content = fixture_path.read_text(encoding="utf-8")
        else:
            content = json.dumps({"graph": {"schema_version": 1}, "nodes": [], "links": []})
        (target_dir / "graph.json").write_text(content, encoding="utf-8")
        sys.stdout.write("update completed\n")
        return 0

    if cmd == "query":
        question = args[1] if len(args) > 1 else ""
        if "ambiguous" in question.lower():
            sys.stdout.write("ambiguous name: candidates are A, B\n")
            return 3
        if "no_match" in question.lower() or "nonexistent" in question.lower():
            sys.stdout.write("no node matches query\n")
            return 4

        payload = {
            "argv": args,
            "secret_example": "ghp_123456789012345678901234567890123456",
            "env_keys": list(os.environ.keys()),
        }
        sys.stdout.write(json.dumps(payload) + "\n")
        return 0

    if cmd == "path":
        source = args[1] if len(args) > 1 else ""
        target = args[2] if len(args) > 2 else ""
        combined = f"{source} {target}".lower()
        if "ambiguous" in combined:
            return 3
        if "no_match" in combined or "nonexistent" in combined:
            return 4
        sys.stdout.write(f"path {source} -> {target}\n")
        return 0

    if cmd == "explain":
        symbol = args[1] if len(args) > 1 else ""
        if "ambiguous" in symbol.lower():
            return 3
        if "no_match" in symbol.lower() or "nonexistent" in symbol.lower():
            return 4
        sys.stdout.write(f"explanation for {symbol}\n")
        return 0

    sys.stdout.write("ok\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
