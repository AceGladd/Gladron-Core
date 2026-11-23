"""Graphify implementation of CodeGraphProvider driven by spike CLI facts."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.codemap.graphify_env import hardened_env
from app.codemap.graphify_install import assert_safe_graphify_command
from app.codemap.provider import (
    CodeGraph,
    Confidence,
    Edge,
    EdgeKind,
    GraphSummary,
    ProbeResultTuple,
    QueryResult,
    Symbol,
    SymbolKind,
)
from app.core.errors import ConfigError, ExecError, ValidationFailure
from app.core.redactor import get_redactor
from app.core.safe_exec import safe_run

REQUIRED_COMMANDS: Final[tuple[str, ...]] = ("build", "update", "query", "path", "explain")
_GRAPHIFY_PROBE_CODE: Final[str] = (
    "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('graphify') is not None else 1)"
)


def _is_graphify_candidate_runnable(cmd_prefix: Sequence[str], *, cwd: Path) -> bool:
    """Return True if the candidate command prefix can import/run graphify."""
    if not cmd_prefix:
        return False
    probe_cwd = cwd if cwd.is_dir() else Path.cwd()
    if len(cmd_prefix) >= 3 and cmd_prefix[-2:] == ("-m", "graphify"):
        probe_cmd = [cmd_prefix[0], "-c", _GRAPHIFY_PROBE_CODE]
    else:
        probe_cmd = [*cmd_prefix, "--help"]
    try:
        res = safe_run(probe_cmd, cwd=probe_cwd, timeout_s=10.0)
    except Exception:
        return False
    return res.returncode == 0


def _venv_python_candidates(venv_root: Path) -> tuple[Path, Path]:
    return (
        venv_root / "Scripts" / "python.exe",
        venv_root / "bin" / "python",
    )


def resolve_graphify_command_prefix(
    *,
    tools_dir: Path | None = None,
    repo_root: Path | None = None,
    verify: bool = True,
) -> tuple[str, ...]:
    """Resolve the command prefix for running Graphify in priority order.

    Priority:
    1. ``GLADRON_GRAPHIFY_PYTHON`` environment variable (if set and file exists).
    2. ``<tools_dir>/graphify-venv/{Scripts/python.exe, bin/python}``.
    3. ``<repo_root>/.gladron/tools/graphify-venv/{Scripts/python.exe, bin/python}``
       (or cwd / package repo root when ``repo_root`` is omitted).
    4. ``shutil.which("graphify")`` direct CLI executable.
    5. Fallback to ``(sys.executable, "-m", "graphify")``.
    """
    candidates: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()

    def _add_python(path: Path) -> None:
        if not path.is_file():
            return
        cmd = (str(path), "-m", "graphify")
        if cmd not in seen:
            seen.add(cmd)
            candidates.append(cmd)

    # 1. Explicit env override
    env_python = os.environ.get("GLADRON_GRAPHIFY_PYTHON", "").strip()
    if env_python:
        _add_python(Path(env_python))

    # 2. DataDirs tools directory
    if tools_dir is not None:
        for py in _venv_python_candidates(tools_dir / "graphify-venv"):
            _add_python(py)

    # 3. Repo-local .gladron/tools/graphify-venv
    repo_roots: list[Path]
    if repo_root is not None:
        repo_roots = [repo_root]
    else:
        repo_roots = [Path.cwd()]
        inferred_root = Path(__file__).resolve().parents[3]
        if inferred_root not in repo_roots:
            repo_roots.append(inferred_root)

    for root in repo_roots:
        for py in _venv_python_candidates(root / ".gladron" / "tools" / "graphify-venv"):
            _add_python(py)

    # 4. Direct CLI on PATH
    cli_bin = shutil.which("graphify")
    if cli_bin and Path(cli_bin).is_file():
        cli_cmd = (cli_bin,)
        if cli_cmd not in seen:
            seen.add(cli_cmd)
            candidates.append(cli_cmd)

    # Evaluate candidates in priority order
    fallback: tuple[str, ...] = (sys.executable, "-m", "graphify")
    if not verify:
        return candidates[0] if candidates else fallback

    for cmd in candidates:
        cwd = Path(cmd[0]).parent
        if _is_graphify_candidate_runnable(cmd, cwd=cwd):
            return cmd

    return fallback


@dataclass(frozen=True, slots=True)
class GraphifyFacts:
    """Configuration derived from spike CLI facts and schema evidence."""

    source: str
    reviewed: bool
    commands: Mapping[str, tuple[str, ...]]
    output_dir_name: str
    output_graph_json: str
    output_report: str
    output_html: str
    output_relocatable: bool
    allowed_versions: tuple[str, ...]
    schema_version_key: str
    graphify_version_key: str
    schema_map: Mapping[str, str]
    kind_map_nodes: Mapping[str, str]
    kind_map_edges: Mapping[str, str]
    exit_codes: Mapping[str, int]
    missing_commands: tuple[str, ...] = ()

    @property
    def is_complete(self) -> bool:
        """True if all required command templates are present."""
        return len(self.missing_commands) == 0


def load_facts(path: Path | None = None) -> GraphifyFacts:
    """Load and parse graphify_cli_facts.toml."""
    if path is None:
        path = Path(__file__).resolve().parent / "graphify_cli_facts.toml"

    if not path.is_file():
        raise ConfigError(f"graphify CLI facts file not found: {path}")

    try:
        content = path.read_text(encoding="utf-8")
        data = tomllib.loads(content)
    except Exception as exc:
        raise ConfigError(f"failed to parse graphify CLI facts: {exc}") from exc

    meta = data.get("meta", {})
    source = str(meta.get("source", ""))
    reviewed = bool(meta.get("reviewed", False))

    raw_commands = data.get("commands", {})
    commands: dict[str, tuple[str, ...]] = {}
    missing_commands: list[str] = []
    for req_cmd in REQUIRED_COMMANDS:
        tpl = raw_commands.get(req_cmd)
        if isinstance(tpl, (list, tuple)) and tpl:
            commands[req_cmd] = tuple(str(x) for x in tpl)
        else:
            missing_commands.append(req_cmd)

    output = data.get("output", {})
    dir_name = str(output.get("dir_name", "graphify-out"))
    graph_json = str(output.get("graph_json", "graph.json"))
    report = str(output.get("report", "GRAPH_REPORT.md"))
    html = str(output.get("html", "graph.html"))
    relocatable = bool(output.get("relocatable", False))

    schema = data.get("schema", {})
    allowed_versions = tuple(str(v) for v in schema.get("allowed_versions", ()))
    schema_version_key = str(schema.get("schema_version_key", "schema_version"))
    graphify_version_key = str(schema.get("graphify_version_key", "graphify_version"))

    schema_map = {str(k): str(v) for k, v in data.get("schema_map", {}).items()}

    kind_map = data.get("kind_map", {})
    kind_map_nodes = {str(k): str(v) for k, v in kind_map.get("nodes", {}).items()}
    kind_map_edges = {str(k): str(v) for k, v in kind_map.get("edges", {}).items()}

    exit_codes = {str(k): int(v) for k, v in data.get("exit_codes", {}).items() if str(v).isdigit()}

    return GraphifyFacts(
        source=source,
        reviewed=reviewed,
        commands=commands,
        output_dir_name=dir_name,
        output_graph_json=graph_json,
        output_report=report,
        output_html=html,
        output_relocatable=relocatable,
        allowed_versions=allowed_versions,
        schema_version_key=schema_version_key,
        graphify_version_key=graphify_version_key,
        schema_map=schema_map,
        kind_map_nodes=kind_map_nodes,
        kind_map_edges=kind_map_edges,
        exit_codes=exit_codes,
        missing_commands=tuple(missing_commands),
    )


def _parse_line_numbers(loc: object, end_loc: object = None) -> tuple[int | None, int | None]:
    start: int | None = None
    end: int | None = None
    if isinstance(loc, int):
        start = loc
    elif isinstance(loc, str) and loc.strip():
        raw_s = loc.strip()
        if "-" in raw_s:
            p1, _, p2 = raw_s.partition("-")
            p1 = p1.strip().lstrip("L")
            p2 = p2.strip().lstrip("L")
            start = int(p1) if p1.isdigit() else None
            end = int(p2) if p2.isdigit() else None
        else:
            raw_s = raw_s.lstrip("L")
            if raw_s.isdigit():
                start = int(raw_s)

    if end_loc is not None:
        if isinstance(end_loc, int):
            end = end_loc
        elif isinstance(end_loc, str) and end_loc.strip().isdigit():
            end = int(end_loc.strip())

    return start, end


def normalize_graph(data: Mapping[str, object], facts: GraphifyFacts) -> CodeGraph:
    """Normalize raw Graphify JSON data into a CodeGraph model."""
    nodes_key = facts.schema_map.get("nodes_key", "nodes")
    edges_key = facts.schema_map.get("edges_key", "links")

    if nodes_key not in data:
        raise ValidationFailure(
            f"missing nodes key '{nodes_key}' in graph data",
            details={"key": nodes_key},
        )
    if edges_key not in data:
        raise ValidationFailure(
            f"missing edges key '{edges_key}' in graph data",
            details={"key": edges_key},
        )

    raw_nodes = data[nodes_key]
    raw_edges = data[edges_key]
    if not isinstance(raw_nodes, Sequence) or not isinstance(raw_edges, Sequence):
        raise ValidationFailure("nodes and edges must be sequences in graph data")

    node_id_k = facts.schema_map.get("node_id", "id")
    node_label_k = facts.schema_map.get("node_label", "label")
    node_kind_k = facts.schema_map.get("node_kind", "file_type")
    node_file_k = facts.schema_map.get("node_file", "source_file")
    node_start_k = facts.schema_map.get("node_line_start", "source_location")
    node_end_k = facts.schema_map.get("node_line_end", "")

    symbols: list[Symbol] = []
    notes: list[str] = []
    skipped_nodes = 0

    for item in raw_nodes:
        if not isinstance(item, Mapping):
            skipped_nodes += 1
            continue
        nid = item.get(node_id_k)
        sfile = item.get(node_file_k)
        if (
            not nid
            or not isinstance(nid, str)
            or not nid.strip()
            or not sfile
            or not isinstance(sfile, str)
            or not sfile.strip()
        ):
            skipped_nodes += 1
            continue

        clean_file = sfile.replace("\\", "/").strip()
        while clean_file.startswith("./"):
            clean_file = clean_file[2:]
        clean_file = clean_file.lstrip("/")

        if clean_file.startswith("../") or "/../" in clean_file or ":" in clean_file:
            skipped_nodes += 1
            continue

        lbl = item.get(node_label_k)
        name = str(lbl) if lbl is not None else nid.strip()

        raw_kind = str(item.get(node_kind_k, "")).strip() if node_kind_k else ""
        mapped_kind = facts.kind_map_nodes.get(raw_kind) or facts.kind_map_nodes.get(raw_kind.lower())
        if mapped_kind:
            try:
                kind_enum = SymbolKind[mapped_kind.upper()]
            except KeyError:
                kind_enum = SymbolKind.OTHER
        else:
            kind_enum = SymbolKind.OTHER

        loc_val = item.get(node_start_k) if node_start_k else None
        end_val = item.get(node_end_k) if node_end_k else None
        line_start, line_end = _parse_line_numbers(loc_val, end_val)

        symbols.append(
            Symbol(
                id=nid.strip(),
                name=name,
                kind=kind_enum,
                file=clean_file,
                line_start=line_start,
                line_end=line_end,
            )
        )

    if skipped_nodes > 0:
        notes.append(f"skipped {skipped_nodes} nodes without valid id or file")

    edge_source_k = facts.schema_map.get("edge_source", "source")
    edge_target_k = facts.schema_map.get("edge_target", "target")
    edge_kind_k = facts.schema_map.get("edge_kind", "relation")
    edge_conf_k = facts.schema_map.get("edge_confidence", "confidence")

    edges: list[Edge] = []
    for item in raw_edges:
        if not isinstance(item, Mapping):
            continue
        src = item.get(edge_source_k)
        tgt = item.get(edge_target_k)
        if not src or not tgt or not isinstance(src, str) or not isinstance(tgt, str):
            continue

        raw_rel = str(item.get(edge_kind_k, "")).strip() if edge_kind_k else ""
        mapped_rel = facts.kind_map_edges.get(raw_rel) or facts.kind_map_edges.get(raw_rel.lower())
        if mapped_rel:
            try:
                edge_kind = EdgeKind[mapped_rel.upper()]
            except KeyError:
                edge_kind = EdgeKind.OTHER
        else:
            edge_kind = EdgeKind.OTHER

        raw_conf = str(item.get(edge_conf_k, "")).strip().upper() if edge_conf_k else ""
        if raw_conf == "EXTRACTED":
            conf = Confidence.EXTRACTED
        elif raw_conf == "INFERRED":
            conf = Confidence.INFERRED
        else:
            conf = Confidence.HEURISTIC

        edges.append(
            Edge(
                source=src.strip(),
                target=tgt.strip(),
                kind=edge_kind,
                confidence=conf,
                provenance="graphify",
            )
        )

    return CodeGraph(symbols=symbols, edges=edges, notes=notes)


class GraphifyProvider:
    """CodeGraphProvider adapter for the official Graphify CLI."""

    name: str = "graphify"

    def __init__(
        self,
        *,
        command_prefix: Sequence[str],
        facts: GraphifyFacts,
        sandbox_home: Path,
        allowed_schema_versions: frozenset[str] | None = None,
        build_timeout_s: float = 300.0,
    ) -> None:
        self._command_prefix = tuple(command_prefix)
        self._facts = facts
        self._sandbox_home = sandbox_home
        self._allowed_schema_versions = allowed_schema_versions
        self._build_timeout_s = build_timeout_s

    def probe(self) -> ProbeResultTuple:
        """Verify graphify binary presence and facts completeness."""
        if not self._facts.is_complete:
            missing_str = ", ".join(self._facts.missing_commands)
            return ProbeResultTuple(
                False,
                f"graphify facts missing required command(s): {missing_str}",
            )

        res = safe_run(
            [*self._command_prefix, "--help"],
            cwd=self._sandbox_home,
            env_allowlist=(),
            extra_env=hardened_env(self._sandbox_home),
            timeout_s=30.0,
        )
        if res.returncode == 0:
            return ProbeResultTuple(True, "graphify probe ok")
        return ProbeResultTuple(
            False,
            f"graphify probe failed with exit code {res.returncode}: {res.stderr or res.stdout}",
        )

    def _locate_graph_file(self, out_dir: Path, repo: Path | None = None) -> Path:
        candidate_paths = [
            out_dir / self._facts.output_dir_name / self._facts.output_graph_json,
            out_dir / self._facts.output_graph_json,
        ]
        if repo is not None:
            candidate_paths.extend(
                [
                    repo / self._facts.output_dir_name / self._facts.output_graph_json,
                    repo / self._facts.output_graph_json,
                ]
            )
        for p in candidate_paths:
            if p.is_file():
                return p
        return candidate_paths[0]

    def _execute_build_or_update(
        self,
        command_key: str,
        repo: Path,
        out_dir: Path,
        *,
        commit: str | None = None,
    ) -> GraphSummary:
        repo.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        template = self._facts.commands.get(command_key)
        if not template:
            raise ExecError(f"graphify command template '{command_key}' is not defined")

        cmd = [
            arg.replace("{repo}", str(repo)).replace("{out}", str(out_dir))
            for arg in template
        ]
        full_cmd = [*self._command_prefix, *cmd]
        assert_safe_graphify_command(full_cmd)

        res = safe_run(
            full_cmd,
            cwd=repo,
            env_allowlist=(),
            extra_env=hardened_env(self._sandbox_home),
            timeout_s=self._build_timeout_s,
        )
        if res.timed_out or res.returncode != 0:
            raise ExecError(
                f"graphify {command_key} failed: exit={res.returncode}, timed_out={res.timed_out}",
                details={
                    "exit_code": res.returncode,
                    "timed_out": res.timed_out,
                    "stderr": res.stderr[:2000],
                    "stdout": res.stdout[:2000],
                },
            )

        graph_file = self._locate_graph_file(out_dir, repo)
        if not graph_file.is_file():
            raise ExecError(
                f"graph.json not found after graphify {command_key} at {graph_file}",
                details={"out_dir": str(out_dir), "repo": str(repo)},
            )

        try:
            raw_text = graph_file.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except Exception as exc:
            raise ExecError("graph.json is corrupt", details={"error": str(exc)}) from exc

        graph_dict = data.get("graph") if isinstance(data.get("graph"), Mapping) else data
        schema_ver_raw = (
            graph_dict.get(self._facts.schema_version_key)
            if isinstance(graph_dict, Mapping)
            else None
        )
        if schema_ver_raw is None and isinstance(data, Mapping):
            schema_ver_raw = data.get(self._facts.schema_version_key)
        schema_version_str = str(schema_ver_raw) if schema_ver_raw is not None else None

        graphify_ver_raw = (
            graph_dict.get(self._facts.graphify_version_key)
            if isinstance(graph_dict, Mapping)
            else None
        )
        if graphify_ver_raw is None and isinstance(data, Mapping):
            graphify_ver_raw = data.get(self._facts.graphify_version_key)
        graphify_version_str = str(graphify_ver_raw) if graphify_ver_raw is not None else None

        allowed = self._allowed_schema_versions or frozenset(self._facts.allowed_versions)
        if schema_version_str is None or schema_version_str not in allowed:
            degraded = True
            notes = [f"unknown schema version '{schema_version_str}', allowed: {sorted(allowed)}"]
        else:
            degraded = False
            notes = []

        nodes_key = self._facts.schema_map.get("nodes_key", "nodes")
        edges_key = self._facts.schema_map.get("edges_key", "links")
        node_count = len(data[nodes_key]) if isinstance(data.get(nodes_key), Sequence) else 0
        edge_count = len(data[edges_key]) if isinstance(data.get(edges_key), Sequence) else 0

        languages: set[str] = set()
        node_file_k = self._facts.schema_map.get("node_file", "source_file")
        if isinstance(data.get(nodes_key), Sequence):
            for n in data[nodes_key]:
                if isinstance(n, Mapping):
                    f = n.get(node_file_k)
                    if isinstance(f, str) and "." in f:
                        ext = f.rsplit(".", 1)[1].lower()
                        if ext in ("py", "pyi"):
                            languages.add("python")
                        elif ext in ("ts", "tsx"):
                            languages.add("typescript")
                        elif ext in ("js", "jsx"):
                            languages.add("javascript")
                        elif ext:
                            languages.add(ext)

        return GraphSummary(
            provider=self.name,
            provider_version=graphify_version_str,
            schema_version=schema_version_str,
            commit=commit,
            node_count=node_count,
            edge_count=edge_count,
            languages=sorted(languages),
            degraded=degraded,
            notes=notes,
        )

    def build(
        self,
        repo: Path,
        out_dir: Path,
        *,
        commit: str | None = None,
    ) -> GraphSummary:
        """Run full extraction build on the repository."""
        return self._execute_build_or_update("build", repo, out_dir, commit=commit)

    def update(
        self,
        repo: Path,
        out_dir: Path,
        *,
        commit: str | None = None,
    ) -> GraphSummary:
        """Run incremental update on the repository."""
        return self._execute_build_or_update("update", repo, out_dir, commit=commit)

    def load(self, out_dir: Path) -> CodeGraph:
        """Load and normalize graph.json from output directory."""
        graph_file = self._locate_graph_file(out_dir)
        if not graph_file.is_file():
            raise ExecError(
                f"graph.json not found in {out_dir}",
                details={"out_dir": str(out_dir)},
            )

        try:
            raw_text = graph_file.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except Exception as exc:
            raise ExecError("graph.json is corrupt", details={"error": str(exc)}) from exc

        if not isinstance(data, Mapping):
            raise ExecError("graph.json is corrupt", details={"error": "top-level data is not an object"})

        return normalize_graph(data, self._facts)

    def _validate_param(self, value: str, name: str) -> None:
        if "\x00" in value or len(value) > 2000:
            raise ValidationFailure(
                f"invalid argument for {name}: contains NUL or exceeds 2000 characters",
                details={"param": name, "length": len(value)},
            )

    def _run_query_command(
        self,
        out_dir: Path,
        command_key: str,
        replacements: Mapping[str, str],
        timeout_s: float,
    ) -> QueryResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        template = self._facts.commands.get(command_key)
        if not template:
            raise ExecError(f"graphify command template '{command_key}' is not defined")

        cmd_args: list[str] = []
        for item in template:
            formatted = item
            for k, v in replacements.items():
                formatted = formatted.replace(f"{{{k}}}", v)
            formatted = formatted.replace("{out}", str(out_dir)).replace("{repo}", str(out_dir))
            cmd_args.append(formatted)

        full_cmd = [*self._command_prefix, *cmd_args]
        res = safe_run(
            full_cmd,
            cwd=out_dir,
            env_allowlist=(),
            extra_env=hardened_env(self._sandbox_home),
            timeout_s=timeout_s,
            max_output_bytes=20000,
        )

        ok_code = self._facts.exit_codes.get("ok", 0)
        is_ok = bool(res.returncode == ok_code and not res.timed_out)

        raw_output = res.stdout if res.stdout else res.stderr
        clean_text = get_redactor().redact(raw_output)

        return QueryResult(
            ok=is_ok,
            text=clean_text,
            exit_code=res.returncode,
            truncated=res.truncated,
        )

    def query(
        self,
        out_dir: Path,
        question: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult:
        """Run structural traversal query on the code map."""
        self._validate_param(question, "question")
        return self._run_query_command(out_dir, "query", {"question": question}, timeout_s)

    def path(
        self,
        out_dir: Path,
        source: str,
        target: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult:
        """Find shortest connection path between two symbols."""
        self._validate_param(source, "source")
        self._validate_param(target, "target")
        return self._run_query_command(
            out_dir,
            "path",
            {"source": source, "target": target},
            timeout_s,
        )

    def explain(
        self,
        out_dir: Path,
        symbol: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult:
        """Explain a symbol and its immediate structural context."""
        self._validate_param(symbol, "symbol")
        return self._run_query_command(out_dir, "explain", {"symbol": symbol}, timeout_s)
