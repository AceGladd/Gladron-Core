"""Deterministic Phase A Code Intelligence: AST CodeMap, PageRank RepoMap, HybridRetriever, Verify Suites."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.codemap.builtin_python import BuiltinAstProvider
from app.codemap.hybrid_retriever import HybridRetriever
from app.codemap.provider import CodeGraph
from app.codemap.repomap import build_focus_repo_map, build_topology_repo_map
from app.core.deep_analyzer import (
    DiscoveredVerifySuite,
    _run_tool_audit,
    discover_project_suites,
    top_modules_from_graph,
)
from app.core.redactor import get_redactor
from app.core.types import FrozenModel

_EXTRA_LANG_EXTS: Final[frozenset[str]] = frozenset({".rs", ".cs", ".go", ".sql", ".proto"})
_SKIP_WALK_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        "node_modules",
        "target",
        ".venv",
        "venv",
        "dist",
        "build",
        "bin",
        "obj",
        ".output",
        ".wxt",
        ".cargo",
        ".vs",
        "spikes",
        "playwright-report",
        "test-results",
        "coverage",
        "logs",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".hypothesis",
        ".devbrain",
        "archive_refs",
    }
)
_DECL_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:(?:pub(?:\([^)]*\))?|public|internal|private|protected)\s+)*"
    r"(?:(?:async|unsafe|sealed|abstract|static|partial|readonly|ref)\s+)*"
    r"(?:fn|struct|enum|trait|impl|class|interface|record|func|type|const|message|service|rpc|"
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|POLICY|FUNCTION|TRIGGER|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?)"
    r"\s*\"?([A-Za-z_][A-Za-z0-9_.]*)\"?",
    re.IGNORECASE,
)


class VerifySuiteSummary(FrozenModel):
    """Serializable summary of discovered verification commands for a repo/subproject."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subproject_root: str
    language: str
    lint_cmds: list[str] = Field(default_factory=list)
    type_cmds: list[str] = Field(default_factory=list)
    test_cmds: list[str] = Field(default_factory=list)
    build_cmds: list[str] = Field(default_factory=list)
    security_cmds: list[str] = Field(default_factory=list)


class BaselineToolCheck(FrozenModel):
    """Read-only baseline check output from an installed lint/security tool."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_id: str
    category: Literal["codemap", "lint", "typecheck", "test", "security", "deps"]
    status: Literal["passed", "repaired", "warnings", "degraded", "not_installed", "skipped"]
    summary: str
    findings_count: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)


class CodeIntelSummary(FrozenModel):
    """Deterministic AST CodeMap, PageRank RepoMap, HybridRetriever, and Verify Suite snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    codemap_provider: str = "builtin"
    symbols_count: int = Field(default=0, ge=0)
    edges_count: int = Field(default=0, ge=0)
    repomap_tokens: int = Field(default=0, ge=0)
    repomap_files: int = Field(default=0, ge=0)
    top_modules: list[str] = Field(default_factory=list)
    indexed_files: int = Field(default=0, ge=0)
    co_change_edges: int = Field(default=0, ge=0)
    verify_suites: list[VerifySuiteSummary] = Field(default_factory=list)
    tool_checks: list[BaselineToolCheck] = Field(default_factory=list)
    repomap_written: bool = False
    verify_suites_written: bool = False


def _local_index_dir(repo_root: Path) -> Path:
    key = repo_root.resolve().as_posix().lower()
    repo_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    local = os.environ.get("LOCALAPPDATA", "")
    base = Path(local) if local else (Path.home() / ".gladron-local")
    return base / "Gladron" / "indexes" / repo_hash


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    tmp.write_text(content, encoding="utf-8", newline="\n")
    tmp.replace(path)


_NORMALIZED_BINS: Final[frozenset[str]] = frozenset(
    {"pnpm", "npm", "npx", "yarn", "pytest", "ruff", "mypy", "bandit", "cargo", "dotnet", "go"}
)


def _format_cmd(cmd: Sequence[str], *, repo_root: Path | None = None) -> str:
    if not cmd:
        return ""
    raw_head = cmd[0]
    norm_posix = raw_head.replace("\\", "/").lower()
    p = Path(raw_head)
    stem_low = p.stem.lower()
    if "/node_modules/.bin/" in norm_posix:
        use_pnpm = repo_root is not None and (
            (repo_root / "pnpm-workspace.yaml").is_file()
            or (repo_root / "pnpm-lock.yaml").is_file()
        )
        prefix = ["pnpm", "exec", stem_low] if use_pnpm else ["npx", stem_low]
        return " ".join([*prefix, *cmd[1:]]).strip()
    if p.suffix.lower() in (".cmd", ".exe", ".bat") and stem_low in _NORMALIZED_BINS:
        head = stem_low
    else:
        head = p.name
    return " ".join([head, *cmd[1:]]).strip()


def _discover_extended_suites(repo_root: Path) -> list[DiscoveredVerifySuite]:
    """Extend V8 `discover_project_suites` with pnpm workspaces, .NET, and repo check scripts."""
    suites = discover_project_suites(repo_root)
    existing_keys = {(s.subproject_root, s.language) for s in suites}

    pnpm_bin = shutil.which("pnpm")
    has_root_js_ts = any(
        s.subproject_root == "." and s.language in ("typescript", "javascript") for s in suites
    )
    if (repo_root / "pnpm-workspace.yaml").is_file() and pnpm_bin and not has_root_js_ts:
        suites.append(
            DiscoveredVerifySuite(
                subproject_root=".",
                language="typescript",
                test_cmds=[[pnpm_bin, "-r", "test"]],
            )
        )

    dotnet_bin = shutil.which("dotnet")
    csproj_hits: list[Path] = []
    if dotnet_bin and (".", "csharp") not in existing_keys:
        for cur, dirs, files in os.walk(repo_root):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_WALK_DIRS)
            for fname in files:
                if fname.endswith(".csproj"):
                    csproj_hits.append(Path(cur) / fname)
                    break
            if csproj_hits:
                break
    if csproj_hits and dotnet_bin and (".", "csharp") not in existing_keys:
        suites.append(
            DiscoveredVerifySuite(
                subproject_root=".",
                language="csharp",
                build_cmds=[[dotnet_bin, "build"]],
                test_cmds=[[dotnet_bin, "test"]],
            )
        )

    check_ps1 = repo_root / "scripts" / "check.ps1"
    if check_ps1.is_file():
        suites.append(
            DiscoveredVerifySuite(
                subproject_root=".",
                language="script",
                test_cmds=[["powershell", "-ExecutionPolicy", "Bypass", "-File", "scripts/check.ps1"]],
            )
        )

    return suites


def _is_polyglot_test_path(rel_posix: str) -> bool:
    low = f"/{rel_posix.lower()}"
    return (
        "/tests/" in low
        or "/test/" in low
        or ".tests/" in low
        or "_test." in low
        or ".test." in low
        or low.endswith("tests.cs")
    )


def _build_polyglot_outline_section(repo_root: Path, *, max_files: int = 36) -> tuple[str, list[str], int]:
    """Extract balanced production outlines for Rust, C#, Go, Protobuf, and SQL files."""
    lines: list[str] = []
    modules: list[str] = []
    sym_count = 0
    prod_files: list[Path] = []
    test_files: list[Path] = []
    for cur, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_WALK_DIRS)
        cur_p = Path(cur)
        for fname in sorted(files):
            p = cur_p / fname
            if p.suffix.lower() not in _EXTRA_LANG_EXTS:
                continue
            rel = p.relative_to(repo_root).as_posix()
            if _is_polyglot_test_path(rel):
                test_files.append(p)
            else:
                prod_files.append(p)

    # Round-robin across top-level subsystem roots (crates/, bins/, apps/, proto/, supabase/, ...)
    # so one alphabetical directory never crowds out other subsystems.
    buckets: dict[str, list[Path]] = {}
    for p in sorted(prod_files, key=lambda item: item.relative_to(repo_root).as_posix()):
        rel = p.relative_to(repo_root).as_posix()
        parts = rel.split("/")
        if len(parts) >= 3 and parts[0] in ("crates", "bins", "apps"):
            bucket = "/".join(parts[:2])
        else:
            bucket = parts[0]
        buckets.setdefault(bucket, []).append(p)

    selected: list[Path] = []
    bucket_keys = sorted(buckets.keys())
    while len(selected) < max_files and bucket_keys:
        next_keys: list[str] = []
        for k in bucket_keys:
            items = buckets[k]
            if items and len(selected) < max_files:
                selected.append(items.pop(0))
            if items:
                next_keys.append(k)
        bucket_keys = next_keys

    if len(selected) < max_files:
        for p in sorted(test_files, key=lambda item: item.relative_to(repo_root).as_posix()):
            if len(selected) >= max_files:
                break
            selected.append(p)

    for fpath in selected:
        rel = fpath.relative_to(repo_root).as_posix()
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")[:120_000]
        except OSError:
            continue
        decls: list[str] = []
        seen_names: set[str] = set()
        for ln in text.splitlines():
            m = _DECL_LINE_RE.match(ln)
            if m:
                sym = m.group(1).strip().rstrip("(")
                if sym and sym not in seen_names:
                    seen_names.add(sym)
                    decls.append(sym[:64])
                    if len(decls) >= 8:
                        break
        if decls:
            sym_count += len(decls)
            modules.append(f"{rel} ({len(decls)} symbols)")
            lines.append(f"- `{rel}`: {', '.join(decls)}")

    return ("\n".join(lines), modules, sym_count)


def flatten_verify_commands(suites: Sequence[VerifySuiteSummary]) -> list[str]:
    """Return deduplicated list of human-readable verification commands from discovered suites."""
    out: list[str] = []
    for s in suites:
        prefix = "" if s.subproject_root == "." else f"[{s.subproject_root}] "
        for grp in (s.lint_cmds, s.type_cmds, s.build_cmds, s.test_cmds, s.security_cmds):
            for cmd in grp:
                item = f"{prefix}{cmd}".strip()
                if item and item not in out:
                    out.append(item)
    return out


def run_code_intelligence(
    repo_root: Path,
    *,
    write_artifacts: bool = False,
    run_tool_audit: bool = False,
) -> CodeIntelSummary:
    """Run Tree-sitter AST CodeMap, PageRank RepoMap, HybridRetriever, and Verify Suite discovery."""
    resolved = repo_root.resolve()
    redactor = get_redactor()

    raw_suites = _discover_extended_suites(resolved)
    suite_summaries = [
        VerifySuiteSummary(
            subproject_root=s.subproject_root,
            language=s.language,
            lint_cmds=[_format_cmd(c, repo_root=resolved) for c in s.lint_cmds if c],
            type_cmds=[_format_cmd(c, repo_root=resolved) for c in s.type_cmds if c],
            test_cmds=[_format_cmd(c, repo_root=resolved) for c in s.test_cmds if c],
            build_cmds=[_format_cmd(c, repo_root=resolved) for c in s.build_cmds if c],
            security_cmds=[_format_cmd(c, repo_root=resolved) for c in s.security_cmds if c],
        )
        for s in raw_suites
    ]

    # 1. Tree-sitter AST CodeGraph (Python + TypeScript/JavaScript)
    code_graph: CodeGraph | None = None
    symbols_count = 0
    edges_count = 0
    provider_name = "builtin-ast"
    try:
        builtin = BuiltinAstProvider()
        with tempfile.TemporaryDirectory(prefix="gladron_ast_") as td:
            out_dir = Path(td)
            summary = builtin.build(resolved, out_dir, commit="0" * 40)
            code_graph = builtin.load(out_dir)
            symbols_count = max(summary.node_count, len(code_graph.symbols) if code_graph else 0)
            edges_count = max(summary.edge_count, len(code_graph.edges) if code_graph else 0)
    except Exception:
        code_graph = None

    # 2. Multi-file PageRank Topology RepoMap + Focused Hub Skeletons + Polyglot Outline
    repomap_text = ""
    repomap_tokens = 0
    repomap_files = 0
    top_modules = top_modules_from_graph(code_graph, (), limit=12)
    try:
        topo = build_topology_repo_map(resolved, graph=code_graph, token_budget=750)
        parts: list[str] = []
        included_set: set[str] = set(topo.files_included)
        if topo.text.strip():
            parts.append(topo.text.strip())
        hub_candidates = [
            m.split(" (", 1)[0].strip() for m in top_modules[:5] if m.strip()
        ] or list(topo.files_included[:4])
        if hub_candidates:
            hubs = build_focus_repo_map(
                resolved,
                focus_files=hub_candidates,
                graph=code_graph,
                token_budget=550,
            )
            if hubs.text.strip():
                parts.append(f"## Core Hub Interfaces\n\n{hubs.text.strip()}")
                included_set.update(hubs.files_included)
        repomap_text = "\n\n".join(parts).strip()
        repomap_tokens = max(topo.tokens, len(repomap_text) // 4) if repomap_text else 0
        repomap_files = len(included_set)
    except Exception:
        repomap_text = ""

    poly_md, poly_mods, poly_syms = _build_polyglot_outline_section(resolved)
    if poly_syms > 0:
        symbols_count += poly_syms
        for mod in poly_mods:
            if mod not in top_modules and len(top_modules) < 16:
                top_modules.append(mod)
        repomap_files += len(poly_mods)
        if poly_md:
            repomap_text = (
                f"{repomap_text}\n\n## Polyglot Outlines (Rust / C# / Go / Proto / SQL)\n\n{poly_md}".strip()
                if repomap_text
                else f"# RepoMap\n\n## Polyglot Outlines (Rust / C# / Go / Proto / SQL)\n\n{poly_md}"
            )
            repomap_tokens = max(repomap_tokens, len(repomap_text) // 4)

    # 3. HybridRetriever (SQLite WAL FTS5 + Git Co-Change Graph) under %LOCALAPPDATA%
    indexed_files = 0
    co_change_edges = 0
    try:
        idx_db = _local_index_dir(resolved) / "retrieval_index.db"
        retriever = HybridRetriever(idx_db, resolved)
        delta = retriever.sync_delta()
        indexed_files = delta.total_indexed_files
        co_change_edges = delta.co_change_edges
    except Exception:
        indexed_files = 0
        co_change_edges = 0

    # 4. Optional Read-Only Baseline Tool Audit (ruff, eslint, gitleaks, semgrep, osv-scanner)
    tool_checks: list[BaselineToolCheck] = []
    if run_tool_audit:
        try:
            raw_checks = _run_tool_audit(resolved, raw_suites)
            tool_checks = [
                BaselineToolCheck(
                    tool_id=c.tool_id,
                    category=c.category,
                    status=c.status,
                    summary=redactor.redact(c.summary),
                    findings_count=c.findings_count,
                    duration_ms=c.duration_ms,
                )
                for c in raw_checks
            ]
        except Exception:
            tool_checks = []

    # 5. Persist portable `.devbrain/REPO_MAP.md` and `.devbrain/VERIFY_SUITES.json`
    repomap_written = False
    suites_written = False
    if write_artifacts:
        devbrain = resolved / ".devbrain"
        if repomap_text:
            clean_rm = redactor.redact(repomap_text) + "\n"
            _atomic_write(devbrain / "REPO_MAP.md", clean_rm)
            repomap_written = True
        if suite_summaries:
            suites_json = (
                json.dumps([s.model_dump(mode="json") for s in suite_summaries], indent=2) + "\n"
            )
            _atomic_write(devbrain / "VERIFY_SUITES.json", redactor.redact(suites_json))
            suites_written = True

    return CodeIntelSummary(
        codemap_provider=provider_name,
        symbols_count=symbols_count,
        edges_count=edges_count,
        repomap_tokens=repomap_tokens,
        repomap_files=repomap_files,
        top_modules=top_modules,
        indexed_files=indexed_files,
        co_change_edges=co_change_edges,
        verify_suites=suite_summaries,
        tool_checks=tool_checks,
        repomap_written=repomap_written,
        verify_suites_written=suites_written,
    )
