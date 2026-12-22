"""Aider-style deterministic PageRank RepoMap with binary-search token budget fitting."""

from __future__ import annotations

import ast
import json
import os
import re
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Final

import tree_sitter
from pydantic import Field

from app.codemap.builtin_ts import load_parsers
from app.codemap.provider import CodeGraph, EdgeKind, SymbolKind
from app.codemap.skeleton import skeletonize_python
from app.codemap.skeleton_ts import skeletonize_ts
from app.core.ids import sha256_hex
from app.core.types import FrozenModel
from app.memory.context_builder import estimate_tokens

DEFAULT_GLOBAL_MAP_BUDGET: Final[int] = 600
DEFAULT_TOPOLOGY_MAP_BUDGET: Final[int] = 600
DEFAULT_FOCUS_MAP_BUDGET: Final[int] = 1_400
DEFAULT_PAGERANK_DAMPING: Final[float] = 0.85
DEFAULT_PAGERANK_ITERATIONS: Final[int] = 30
_MAX_SCAN_FILE_BYTES: Final[int] = 300_000

_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        ".venv-spikes",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "graphify-out",
        ".gladron",
        ".gladron_brain",
        ".devbrain",
        "dist",
        "dist.staging",
        "build",
        "out",
        ".output",
        ".wxt",
        ".next",
        ".nuxt",
        ".svelte-kit",
        "target",
        "coverage",
    }
)

_SUPPORTED_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
)
_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_TS_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?from\s+)?['"]([^'"]+)['"]"""
)
_TS_DECL_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:function|class|interface|type|enum|const)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)


class RepoMapResult(FrozenModel):
    """Deterministic PageRank-ordered repository skeleton map bounded by token budget."""

    text: str
    tokens: int = Field(ge=0)
    files_included: list[str] = Field(default_factory=list)
    total_repo_files: int = Field(ge=0)
    map_sha256: str
    commit_sha: str | None = None
    ranked_scores: list[tuple[str, float]] = Field(default_factory=list)


def compute_pagerank(
    nodes: Sequence[str],
    weighted_edges: Mapping[str, Mapping[str, float]],
    *,
    personalization: Mapping[str, float] | None = None,
    damping: float = DEFAULT_PAGERANK_DAMPING,
    iterations: int = DEFAULT_PAGERANK_ITERATIONS,
) -> dict[str, float]:
    """Deterministic pure-Python personalized PageRank via fixed power iteration."""
    ordered_nodes = sorted(set(nodes))
    count = len(ordered_nodes)
    if count == 0:
        return {}

    node_set = set(ordered_nodes)
    if personalization:
        raw_p = {u: max(0.0, float(personalization.get(u, 0.0))) for u in ordered_nodes}
        total_p = sum(raw_p.values())
        if total_p > 0.0:
            p_vec = {u: raw_p[u] / total_p for u in ordered_nodes}
        else:
            p_vec = dict.fromkeys(ordered_nodes, 1.0 / count)
    else:
        p_vec = dict.fromkeys(ordered_nodes, 1.0 / count)

    adj: dict[str, list[tuple[str, float]]] = {}
    out_sum: dict[str, float] = {}
    for u in ordered_nodes:
        targets = weighted_edges.get(u, {})
        filtered = [
            (v, float(w))
            for v, w in sorted(targets.items())
            if v in node_set and v != u and float(w) > 0.0
        ]
        adj[u] = filtered
        out_sum[u] = sum(w for _, w in filtered)

    rank: dict[str, float] = dict.fromkeys(ordered_nodes, 1.0 / count)
    for _ in range(max(1, iterations)):
        dangling_mass = sum(rank[u] for u in ordered_nodes if out_sum[u] <= 0.0)
        next_rank: dict[str, float] = {
            v: ((1.0 - damping) + damping * dangling_mass) * p_vec[v] for v in ordered_nodes
        }
        for u in ordered_nodes:
            total_out = out_sum[u]
            if total_out <= 0.0:
                continue
            share = damping * rank[u] / total_out
            for v, w in adj[u]:
                next_rank[v] += share * w
        rank = next_rank

    return {u: round(rank[u], 12) for u in ordered_nodes}


def _discover_source_files(repo_root: Path) -> list[str]:
    found: list[str] = []
    resolved = repo_root.resolve()
    for current, dirs, files in os.walk(resolved):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        cur_path = Path(current)
        for fname in sorted(files):
            full = cur_path / fname
            if full.suffix.lower() not in _SUPPORTED_SUFFIXES:
                continue
            try:
                if full.stat().st_size > _MAX_SCAN_FILE_BYTES:
                    continue
            except OSError:
                continue
            rel = full.relative_to(resolved).as_posix()
            found.append(rel)
    return sorted(set(found))


def _extract_python_defs_and_imports(
    rel_path: str,
    source: str,
) -> tuple[set[str], set[str]]:
    defs: set[str] = set()
    imported_modules: set[str] = set()
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return defs, imported_modules

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and len(target.id) >= 3:
                    defs.add(target.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and len(node.target.id) >= 3
        ):
            defs.add(node.target.id)

    for walk_node in ast.walk(tree):
        if isinstance(walk_node, ast.Import):
            for alias in walk_node.names:
                imported_modules.add(alias.name)
        elif isinstance(walk_node, ast.ImportFrom) and walk_node.module:
            imported_modules.add(walk_node.module)
    return defs, imported_modules


def _extract_ts_defs_and_imports(source: str) -> tuple[set[str], set[str]]:
    defs = {m.group(1) for m in _TS_DECL_RE.finditer(source) if len(m.group(1)) >= 3}
    imports = {m.group(1) for m in _TS_IMPORT_RE.finditer(source)}
    return defs, imports


def _module_candidates_for_file(rel_path: str) -> set[str]:
    stem = rel_path
    for ext in (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        if stem.endswith(ext):
            stem = stem[: -len(ext)]
            break
    if stem.endswith("/__init__"):
        stem = stem[: -len("/__init__")]
    elif stem.endswith("/index"):
        stem = stem[: -len("/index")]

    parts = [p for p in stem.split("/") if p]
    cands: set[str] = set()
    if parts:
        cands.add(".".join(parts))
        cands.add(parts[-1])
        for start in range(1, len(parts)):
            cands.add(".".join(parts[start:]))
    return cands


def _resolve_ts_relative_import(src_file: str, specifier: str, known_files: set[str]) -> str | None:
    if not specifier.startswith("."):
        return None
    base_dir = Path(src_file).parent
    raw_target = (base_dir / specifier).as_posix()
    # Normalize '..' segments deterministically
    parts: list[str] = []
    for seg in raw_target.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
        else:
            parts.append(seg)
    norm = "/".join(parts)
    for suffix in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx", "/index.js"):
        cand = norm + suffix
        if cand in known_files:
            return cand
    return None


def _is_test_rel_path(rel_path: str) -> bool:
    low = f"/{rel_path.replace(chr(92), '/').lower()}"
    return (
        "/tests/" in low
        or "/test/" in low
        or "/__tests__/" in low
        or "/e2e/" in low
        or ".test." in low
        or ".spec." in low
        or low.endswith("_test.py")
        or "/test_" in low
    )


def _discover_workspace_pkg_entries(repo_root: Path, known_files: set[str]) -> dict[str, str]:
    """Map monorepo package names (e.g. `@scope/shared`) to their primary entry file."""
    pkg_map: dict[str, str] = {}
    for parent_name in ("packages", "apps", "libs"):
        parent = repo_root / parent_name
        if not parent.is_dir():
            continue
        try:
            children = sorted(parent.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            pkg_json = child / "package.json"
            if not pkg_json.is_file():
                continue
            try:
                data: object = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            pkg_name = data.get("name")
            if not isinstance(pkg_name, str) or not pkg_name.strip():
                continue
            rel_base = child.relative_to(repo_root).as_posix()
            for entry_rel in (
                f"{rel_base}/src/index.ts",
                f"{rel_base}/src/index.tsx",
                f"{rel_base}/src/index.js",
                f"{rel_base}/index.ts",
                f"{rel_base}/index.js",
            ):
                if entry_rel in known_files:
                    pkg_map[pkg_name.strip()] = entry_rel
                    break
    return pkg_map


def _resolve_ts_import(
    src_file: str,
    specifier: str,
    known_files: set[str],
    workspace_pkgs: Mapping[str, str],
) -> str | None:
    if specifier in workspace_pkgs:
        return workspace_pkgs[specifier]
    for pkg_name, entry in workspace_pkgs.items():
        if specifier.startswith(f"{pkg_name}/"):
            sub = specifier[len(pkg_name) + 1 :]
            pkg_src = Path(entry).parent
            for suffix in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx", "/index.js"):
                cand = (pkg_src / f"{sub}{suffix}").as_posix()
                if cand in known_files:
                    return cand
    return _resolve_ts_relative_import(src_file, specifier, known_files)


def _build_reference_graph(
    repo_root: Path,
    files: Sequence[str],
    sources: Mapping[str, str],
    graph: CodeGraph | None,
) -> tuple[dict[str, dict[str, float]], dict[str, set[str]]]:
    """Build directed weighted graph file_A -> file_B and symbol->files map."""
    file_set = set(files)
    workspace_pkgs = _discover_workspace_pkg_entries(repo_root, file_set)
    edges: dict[str, dict[str, float]] = {f: {} for f in files}
    symbol_to_files: dict[str, set[str]] = {}
    mod_to_files: dict[str, set[str]] = {}
    file_imports: dict[str, set[str]] = {f: set() for f in files}

    for rel in files:
        for mod_key in _module_candidates_for_file(rel):
            mod_to_files.setdefault(mod_key, set()).add(rel)

        src = sources.get(rel, "")
        if rel.endswith(".py"):
            defs, imps = _extract_python_defs_and_imports(rel, src)
        else:
            defs, imps = _extract_ts_defs_and_imports(src)

        for sym in defs:
            symbol_to_files.setdefault(sym, set()).add(rel)
        file_imports[rel] = imps

    if graph is not None:
        for graph_sym in graph.symbols.values():
            if (
                graph_sym.file in file_set
                and graph_sym.kind != SymbolKind.FILE
                and len(graph_sym.name) >= 3
            ):
                symbol_to_files.setdefault(graph_sym.name, set()).add(graph_sym.file)

        for edge in graph.edges:
            src_sym = graph.symbols.get(edge.source)
            tgt_sym = graph.symbols.get(edge.target)
            if (
                src_sym is None
                or tgt_sym is None
                or src_sym.file not in file_set
                or tgt_sym.file not in file_set
                or src_sym.file == tgt_sym.file
            ):
                continue
            weight = 2.5 if edge.kind == EdgeKind.IMPORTS else 1.5
            edges[src_sym.file][tgt_sym.file] = edges[src_sym.file].get(tgt_sym.file, 0.0) + weight

    # Add direct import edges + identifier reference counts across repo
    for rel in files:
        # 1. Explicit module imports (high signal)
        for imp in sorted(file_imports.get(rel, ())):
            if rel.endswith(".py"):
                targets = mod_to_files.get(imp) or mod_to_files.get(imp.split(".")[-1], set())
                for tgt in sorted(targets):
                    if tgt != rel and tgt in file_set:
                        edges[rel][tgt] = edges[rel].get(tgt, 0.0) + 3.0
            else:
                ts_tgt = _resolve_ts_import(rel, imp, file_set, workspace_pkgs)
                if ts_tgt is not None and ts_tgt != rel:
                    edges[rel][ts_tgt] = edges[rel].get(ts_tgt, 0.0) + 3.0

        # 2. Identifier reference weighting
        src = sources.get(rel, "")
        ident_counts: dict[str, int] = {}
        for match in _IDENT_RE.finditer(src):
            tok = match.group(0)
            if tok in symbol_to_files:
                ident_counts[tok] = ident_counts.get(tok, 0) + 1

        for tok, cnt in sorted(ident_counts.items()):
            definers = [f for f in sorted(symbol_to_files[tok]) if f != rel]
            if not definers:
                continue
            per_target_weight = float(cnt) / float(len(definers))
            for tgt in definers:
                edges[rel][tgt] = edges[rel].get(tgt, 0.0) + per_target_weight

    return edges, symbol_to_files


def _render_file_skeleton(
    rel_path: str,
    source: str,
    parsers: Mapping[str, tree_sitter.Parser],
) -> str:
    if rel_path.endswith(".py"):
        skel = skeletonize_python(source)
    elif rel_path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
        lang = "tsx" if rel_path.endswith((".tsx", ".jsx")) else (
            "typescript" if rel_path.endswith(".ts") else "javascript"
        )
        skel = skeletonize_ts(source, parsers, language=lang)
    else:
        return ""
    cleaned = skel.strip()
    if not cleaned:
        return ""
    return f"### {rel_path}\n{cleaned}"


def _fit_single_block_without_mid_signature_cut(block: str, token_budget: int) -> str:
    """Trim a single file skeleton on complete top-level declaration boundaries only."""
    lines = block.splitlines()
    if not lines:
        return ""
    header = lines[0]
    body_text = "\n".join(lines[1:]).strip()
    if not body_text:
        return header if estimate_tokens(header) <= token_budget else ""

    chunks = [chunk.strip() for chunk in body_text.split("\n\n") if chunk.strip()]
    lo = 0
    hi = len(chunks)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = header if mid == 0 else f"{header}\n" + "\n\n".join(chunks[:mid])
        if estimate_tokens(candidate) <= token_budget:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _pack_blocks_binary_search(
    ranked_blocks: Sequence[tuple[str, str]],
    token_budget: int,
) -> tuple[str, list[str]]:
    """Use binary search to pack the maximum prefix of ranked file skeletons within token_budget."""
    if not ranked_blocks or token_budget <= 0:
        return "", []

    lo = 0
    hi = len(ranked_blocks)
    best_k = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = "\n\n".join(block for _, block in ranked_blocks[:mid])
        if estimate_tokens(candidate) <= token_budget:
            best_k = mid
            lo = mid + 1
        else:
            hi = mid - 1

    if best_k > 0:
        chosen = ranked_blocks[:best_k]
        return "\n\n".join(block for _, block in chosen), [f for f, _ in chosen]

    # Even top-1 skeleton exceeded budget: fit top-1 on complete declaration boundaries
    top_file, top_block = ranked_blocks[0]
    trimmed = _fit_single_block_without_mid_signature_cut(top_block, token_budget)
    if trimmed:
        return trimmed, [top_file]
    return "", []


def build_repo_map(
    repo_root: Path,
    *,
    graph: CodeGraph | None = None,
    commit_sha: str | None = None,
    token_budget: int = DEFAULT_GLOBAL_MAP_BUDGET,
    focus_files: Collection[str] | None = None,
    focus_symbols: Collection[str] | None = None,
    parsers: Mapping[str, tree_sitter.Parser] | None = None,
) -> RepoMapResult:
    """Build a deterministic PageRank-ranked RepoMap (Global Zone A or Focused Zone C)."""
    resolved_root = repo_root.resolve()
    files = _discover_source_files(resolved_root)
    if graph is not None:
        graph_files = [
            f
            for f in graph.files()
            if (resolved_root / f).is_file() and Path(f).suffix.lower() in _SUPPORTED_SUFFIXES
        ]
        files = sorted(set(files) | set(graph_files))

    sources: dict[str, str] = {}
    for rel in files:
        try:
            sources[rel] = (resolved_root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            sources[rel] = ""

    edges, symbol_to_files = _build_reference_graph(resolved_root, files, sources, graph)

    personalization: dict[str, float] | None = None
    has_focus = bool(focus_files) or bool(focus_symbols)
    if has_focus and files:
        pers: dict[str, float] = {}
        file_set = set(files)
        for raw_f in sorted(set(focus_files or ())):
            norm_f = raw_f.replace("\\", "/").lstrip("./")
            if norm_f in file_set:
                pers[norm_f] = pers.get(norm_f, 0.0) + 10.0
        for sym in sorted(set(focus_symbols or ())):
            for def_file in sorted(symbol_to_files.get(sym, ())):
                pers[def_file] = pers.get(def_file, 0.0) + 6.0
            if graph is not None:
                for gsym in graph.find(sym):
                    if gsym.file in file_set:
                        pers[gsym.file] = pers.get(gsym.file, 0.0) + 6.0
        if pers:
            personalization = pers

    scores = compute_pagerank(files, edges, personalization=personalization)
    ranked_files = sorted(files, key=lambda f: (-scores.get(f, 0.0), f))

    parsers_map = parsers if parsers is not None else load_parsers()
    ranked_blocks: list[tuple[str, str]] = []
    for rel in ranked_files:
        block = _render_file_skeleton(rel, sources.get(rel, ""), parsers_map)
        if block:
            ranked_blocks.append((rel, block))

    packed_text, included_files = _pack_blocks_binary_search(ranked_blocks, token_budget)
    return RepoMapResult(
        text=packed_text,
        tokens=estimate_tokens(packed_text),
        files_included=included_files,
        total_repo_files=len(files),
        map_sha256=sha256_hex(packed_text),
        commit_sha=commit_sha,
        ranked_scores=[(f, scores.get(f, 0.0)) for f in ranked_files],
    )


def _compact_topology_line(
    rel: str,
    source: str,
    parsers_map: Mapping[str, tree_sitter.Parser],
) -> str:
    """Render a 1-line ~12-token topology summary (`path: sym1, sym2, sym3, sym4`)."""
    raw_skel = _render_file_skeleton(rel, source, parsers_map)
    names: list[str] = []
    for line in raw_skel.splitlines()[1:]:
        cleaned = line.strip()
        if not cleaned or cleaned.startswith(("#", "//", "/*", "*")):
            continue
        m = re.search(
            r"\b(?:def|async\s+def|class|function|interface|type|const)\s+([A-Za-z_][A-Za-z0-9_]*)",
            cleaned,
        )
        if m is not None:
            sym = m.group(1)
            if sym not in names and not sym.startswith("_"):
                names.append(sym)
        if len(names) >= 4:
            break
    if names:
        return f"- `{rel}`: {', '.join(names)}"
    return f"- `{rel}`"


def build_topology_repo_map(
    repo_root: Path,
    *,
    graph: CodeGraph | None = None,
    token_budget: int = DEFAULT_TOPOLOGY_MAP_BUDGET,
    commit_sha: str | None = None,
) -> RepoMapResult:
    """Build a compact multi-file topology map prioritizing production modules before test files."""
    resolved_root = repo_root.resolve()
    budget = min(max(200, token_budget), 2_000)
    files = _discover_source_files(resolved_root)
    if not files:
        return RepoMapResult(
            text="",
            tokens=0,
            files_included=[],
            total_repo_files=0,
            map_sha256=sha256_hex(""),
            commit_sha=commit_sha,
            ranked_scores=[],
        )

    sources: dict[str, str] = {}
    for rel in files:
        try:
            sources[rel] = (resolved_root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            sources[rel] = ""

    edges, _ = _build_reference_graph(resolved_root, files, sources, graph)
    scores = compute_pagerank(files, edges, personalization=None)
    # Rank production modules before test/e2e suites so REPO_MAP reflects real architecture hubs.
    ranked_files = sorted(
        files,
        key=lambda f: (1 if _is_test_rel_path(f) else 0, -scores.get(f, 0.0), f),
    )
    parsers_map = load_parsers()

    lines: list[str] = ["# Repository Topology (Top Modules)"]
    included: list[str] = []
    used = estimate_tokens(lines[0])
    for rel in ranked_files:
        line = _compact_topology_line(rel, sources.get(rel, ""), parsers_map)
        line_tok = estimate_tokens(line) + 1
        if used + line_tok > budget:
            break
        lines.append(line)
        included.append(rel)
        used += line_tok

    packed_text = "\n".join(lines)
    return RepoMapResult(
        text=packed_text,
        tokens=estimate_tokens(packed_text),
        files_included=included,
        total_repo_files=len(files),
        map_sha256=sha256_hex(packed_text),
        commit_sha=commit_sha,
        ranked_scores=[(f, scores.get(f, 0.0)) for f in ranked_files],
    )


def build_focus_repo_map(
    repo_root: Path,
    *,
    focus_files: Collection[str] = (),
    focus_symbols: Collection[str] = (),
    graph: CodeGraph | None = None,
    commit_sha: str | None = None,
    token_budget: int = DEFAULT_FOCUS_MAP_BUDGET,
    parsers: Mapping[str, tree_sitter.Parser] | None = None,
) -> RepoMapResult:
    """Build a compact Zone C task-focused neighborhood RepoMap with focus_files guaranteed first."""
    resolved_root = repo_root.resolve()
    files = _discover_source_files(resolved_root)
    norm_focus = [
        f.replace("\\", "/").lstrip("./")
        for f in focus_files
        if f.replace("\\", "/").lstrip("./") in set(files)
    ]
    if not norm_focus:
        return build_repo_map(
            repo_root,
            graph=graph,
            commit_sha=commit_sha,
            token_budget=token_budget,
            focus_files=focus_files,
            focus_symbols=focus_symbols,
            parsers=parsers,
        )

    parsers_map = parsers if parsers is not None else load_parsers()
    per_file_tok = max(80, min(180, token_budget // max(1, min(len(norm_focus), 8))))
    blocks: list[str] = []
    included: list[str] = []
    used = 0
    for rel in norm_focus[:8]:
        try:
            src = (resolved_root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        skel = _render_file_skeleton(rel, src, parsers_map)
        if not skel:
            continue
        trimmed = _fit_single_block_without_mid_signature_cut(skel, per_file_tok)
        if not trimmed:
            continue
        tok = estimate_tokens(trimmed)
        if used + tok > token_budget and blocks:
            break
        blocks.append(trimmed)
        included.append(rel)
        used += tok

    packed_text = "\n\n".join(blocks)
    return RepoMapResult(
        text=packed_text,
        tokens=estimate_tokens(packed_text),
        files_included=included,
        total_repo_files=len(files),
        map_sha256=sha256_hex(packed_text),
        commit_sha=commit_sha,
        ranked_scores=[(f, 1.0) for f in included],
    )
