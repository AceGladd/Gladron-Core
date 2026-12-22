"""Multi-stage, self-verifying Deep Analysis engine for existing and new projects (V6-P2)."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
import tomllib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, Protocol

from pydantic import Field

from app.codemap.builtin_python import BuiltinAstProvider
from app.codemap.freshness import (
    MapResult,
    publish_worker_map,
    trusted_map_dir,
    write_graph_ignore,
)
from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB, HybridRetriever
from app.codemap.provider import CodeGraph
from app.codemap.registry import ProviderRegistry
from app.codemap.repomap import (
    DEFAULT_GLOBAL_MAP_BUDGET,
    DEFAULT_TOPOLOGY_MAP_BUDGET,
    build_repo_map,
    build_topology_repo_map,
)
from app.core.config import DataDirs
from app.core.errors import GladronError
from app.core.ids import to_iso_z
from app.core.safe_exec import ExecResult, safe_run
from app.core.types import FrozenModel
from app.core.workspace import FolderInspection, inspect_folder, is_skipped_dir
from app.llm.types import LLMMessage, Purpose
from app.memory.actor import analyzer_actor
from app.memory.brain_store import BrainStore
from app.memory.context_builder import estimate_tokens

logger = logging.getLogger(__name__)

__all__ = [
    "ANALYSIS_REPORT_FILE",
    "REPO_MAP_FILE",
    "STACK_INVENTORY_FILE",
    "TOOL_AUDIT_FILE",
    "VERIFY_SUITES_FILE",
    "BrainSynthesisPayload",
    "DeepAnalysisReport",
    "DeepAnalyzer",
    "DiscoveredVerifySuite",
    "FastStartReport",
    "ToolCheckRecord",
    "discover_project_suites",
    "top_modules_from_graph",
    "write_graph_ignore",
]

VERIFY_SUITES_FILE: Final[str] = "VERIFY_SUITES.json"
TOOL_AUDIT_FILE: Final[str] = "TOOL_AUDIT.json"
REPO_MAP_FILE: Final[str] = "REPO_MAP.md"
STACK_INVENTORY_FILE: Final[str] = "STACK_INVENTORY.md"
ANALYSIS_REPORT_FILE: Final[str] = "DEEP_ANALYSIS_REPORT.json"
_SNAPSHOT_COMMIT_SHA: Final[str] = "0" * 40
_TOOL_TIMEOUT_S: Final[float] = 45.0


class AnalysisMapBuilder(Protocol):
    """Minimal subset of MapManager needed by DeepAnalyzer."""

    async def build_trusted(
        self,
        project_id: str,
        checkout: Path,
        commit: str,
        *,
        incremental: bool = True,
    ) -> MapResult: ...


class SynthesisLLMRouter(Protocol):
    """Minimal subset of LLMRouter used for optional Stage-5 Brain synthesis."""

    async def complete_structured(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        schema_model: type[BrainSynthesisPayload],
        **kwargs: object,
    ) -> BrainSynthesisPayload: ...


StageProgressCallback = Callable[[str, str], Awaitable[None] | None]


class ToolCheckRecord(FrozenModel):
    """Structured audit record of one open-source tool run during Deep Analysis."""

    tool_id: str
    category: Literal["codemap", "lint", "typecheck", "test", "security", "deps"]
    status: Literal["passed", "repaired", "warnings", "degraded", "not_installed", "skipped"]
    summary: str
    findings_count: int = Field(default=0, ge=0)
    repair_attempted: bool = False
    repair_note: str | None = None
    duration_ms: int = Field(default=0, ge=0)
    command_preview: str | None = None


class DiscoveredVerifySuite(FrozenModel):
    """Zero-config verification command suite discovered for one repo or monorepo subproject."""

    subproject_root: str
    language: str
    lint_cmds: list[list[str]] = Field(default_factory=list)
    type_cmds: list[list[str]] = Field(default_factory=list)
    test_cmds: list[list[str]] = Field(default_factory=list)
    build_cmds: list[list[str]] = Field(default_factory=list)
    security_cmds: list[list[str]] = Field(default_factory=list)


class DeepAnalysisReport(FrozenModel):
    """Complete self-verified Deep Analysis report persisted in project Brain."""

    project_id: str
    analyzed_at: str
    commit_sha: str | None = None
    codemap_provider: str = "none"
    codemap_nodes: int = Field(default=0, ge=0)
    codemap_edges: int = Field(default=0, ge=0)
    repomap_tokens: int = Field(default=0, ge=0)
    repomap_files: int = Field(default=0, ge=0)
    verify_suites: list[DiscoveredVerifySuite] = Field(default_factory=list)
    tool_checks: list[ToolCheckRecord] = Field(default_factory=list)
    brain_artifacts_verified: dict[str, bool] = Field(default_factory=dict)
    brain_llm_synthesized: bool = False
    self_check_passed: bool = False
    self_check_notes: list[str] = Field(default_factory=list)


class FastStartReport(FrozenModel):
    """Sub-10s zero-LLM Fast-Start analysis summary enabling immediate coding."""

    project_id: str
    analyzed_at: str
    commit_sha: str
    retrieval_indexed_files: int = 0
    co_change_edges: int = 0
    repomap_tokens: int = 0
    repomap_files: int = 0
    verify_suites: list[DiscoveredVerifySuite] = Field(default_factory=list)
    duration_ms: int = 0
    ready_for_coding: bool = True


class BrainSynthesisPayload(FrozenModel):
    """Structured LLM output for Stage-5 Brain synthesis."""

    core_invariants_md: str = Field(min_length=10, max_length=6_000)
    architecture_concept_md: str = Field(min_length=10, max_length=8_000)
    conventions_md: str = Field(min_length=10, max_length=4_000)
    extracted_rules: list[str] = Field(default_factory=list)


def _cap_to_tokens(text: str, max_tokens: int) -> str:
    if estimate_tokens(text) <= max_tokens:
        return text.strip()
    max_chars = max(64, max_tokens * 4 - 32)
    return text[:max_chars].rstrip() + "\n[... trimmed to budget ...]"


def _read_text_safe(path: Path, *, max_bytes: int = 120_000) -> str:
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")[:max_bytes]
    except OSError:
        return ""


def _candidate_subprojects(repo: Path) -> list[tuple[str, Path]]:
    roots: list[tuple[str, Path]] = [(".", repo)]
    try:
        children = sorted(repo.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return roots
    roots.extend(
        (child.name, child)
        for child in children
        if child.is_dir() and not is_skipped_dir(child.name) and not child.name.startswith(".")
    )
    return roots


def _resolve_venv_bin(sub: Path, name: str) -> str | None:
    for venv_name in (".venv", "venv"):
        for rel in (
            Path(venv_name) / "Scripts" / f"{name}.exe",
            Path(venv_name) / "Scripts" / name,
            Path(venv_name) / "bin" / name,
        ):
            candidate = sub / rel
            if candidate.is_file():
                return str(candidate)
    found = shutil.which(name)
    return str(Path(found)) if found else None


def _resolve_node_bin(sub: Path, name: str) -> str | None:
    for rel in (
        Path("node_modules") / ".bin" / f"{name}.cmd",
        Path("node_modules") / ".bin" / f"{name}.exe",
        Path("node_modules") / ".bin" / name,
    ):
        candidate = sub / rel
        if candidate.is_file():
            return str(candidate)
    return None


def _resolve_js_pm(name: str) -> str | None:
    for candidate in (f"{name}.cmd", name):
        found = shutil.which(candidate)
        if found:
            p = Path(found)
            if p.suffix.lower() == ".ps1":
                cmd_sib = p.with_suffix(".cmd")
                if cmd_sib.is_file():
                    return str(cmd_sib)
            return str(p)
    return None


def _resolve_npm() -> str | None:
    return _resolve_js_pm("npm")


def _detect_js_runner(repo: Path, sub: Path, pkg_data: Mapping[str, object]) -> tuple[str, str | None]:
    """Detect workspace JS/TS package manager (`pnpm` > `yarn` > `npm`) from lockfiles and manifests."""
    pm_field = str(pkg_data.get("packageManager") or "").lower()
    if (
        pm_field.startswith("pnpm")
        or (sub / "pnpm-workspace.yaml").is_file()
        or (sub / "pnpm-lock.yaml").is_file()
        or (repo / "pnpm-workspace.yaml").is_file()
        or (repo / "pnpm-lock.yaml").is_file()
    ):
        pnpm_bin = _resolve_js_pm("pnpm")
        if pnpm_bin:
            return "pnpm", pnpm_bin
    if pm_field.startswith("yarn") or (sub / "yarn.lock").is_file() or (repo / "yarn.lock").is_file():
        yarn_bin = _resolve_js_pm("yarn")
        if yarn_bin:
            return "yarn", yarn_bin
    return "npm", _resolve_npm()


def discover_project_suites(repo: Path) -> list[DiscoveredVerifySuite]:
    """Discover runnable lint, type, test, build, and security commands across root and monorepo subdirs."""
    suites: list[DiscoveredVerifySuite] = []
    npm_bin = _resolve_npm()

    for rel_name, sub in _candidate_subprojects(repo):
        pyproject = sub / "pyproject.toml"
        has_py = (
            pyproject.is_file()
            or (sub / "pytest.ini").is_file()
            or bool(list(sub.glob("requirements*.txt")))
        )
        if has_py:
            py_text = _read_text_safe(pyproject).lower()
            lint_cmds: list[list[str]] = []
            type_cmds: list[list[str]] = []
            test_cmds: list[list[str]] = []
            sec_cmds: list[list[str]] = []

            ruff_bin = _resolve_venv_bin(sub, "ruff")
            if ruff_bin and ("ruff" in py_text or (sub / "ruff.toml").is_file() or (sub / "app").is_dir()):
                targets = [d for d in ("app", "src", "tests") if (sub / d).is_dir()] or ["."]
                lint_cmds.append([ruff_bin, "check", *targets])

            mypy_bin = _resolve_venv_bin(sub, "mypy")
            if mypy_bin and ("mypy" in py_text or (sub / "mypy.ini").is_file()):
                targets = [d for d in ("app", "src") if (sub / d).is_dir()] or ["."]
                strict_flag = ["--strict"] if "strict = true" in py_text else []
                type_cmds.append([mypy_bin, *strict_flag, *targets])

            pytest_bin = _resolve_venv_bin(sub, "pytest")
            if pytest_bin and (
                "pytest" in py_text or (sub / "tests").is_dir() or (sub / "pytest.ini").is_file()
            ):
                test_cmds.append([pytest_bin, "-q"])

            bandit_bin = _resolve_venv_bin(sub, "bandit")
            if bandit_bin:
                sec_targets = [d for d in ("app", "src") if (sub / d).is_dir()] or ["."]
                sec_cmds.append([bandit_bin, "-q", "-r", *sec_targets, "-ll"])

            if lint_cmds or type_cmds or test_cmds or sec_cmds:
                suites.append(
                    DiscoveredVerifySuite(
                        subproject_root=rel_name,
                        language="python",
                        lint_cmds=lint_cmds,
                        type_cmds=type_cmds,
                        test_cmds=test_cmds,
                        security_cmds=sec_cmds,
                    )
                )

        pkg_json = sub / "package.json"
        if pkg_json.is_file():
            try:
                pkg_data = json.loads(_read_text_safe(pkg_json))
            except json.JSONDecodeError:
                pkg_data = {}
            pkg_map = pkg_data if isinstance(pkg_data, Mapping) else {}
            scripts = pkg_map.get("scripts", {})
            if not isinstance(scripts, Mapping):
                scripts = {}

            pm_name, pm_bin = _detect_js_runner(repo, sub, pkg_map)
            runner_bin = pm_bin or npm_bin

            node_lint: list[list[str]] = []
            node_type: list[list[str]] = []
            node_test: list[list[str]] = []
            node_build: list[list[str]] = []

            tsc_bin = _resolve_node_bin(sub, "tsc")
            if runner_bin and "typecheck" in scripts:
                node_type.append([runner_bin, "run", "typecheck"])
            elif tsc_bin and (sub / "tsconfig.json").is_file():
                node_type.append([tsc_bin, "--noEmit"])

            if runner_bin and "lint" in scripts:
                node_lint.append([runner_bin, "run", "lint"])

            if runner_bin and "test" in scripts:
                node_test.append([runner_bin, "run", "test"])
                if "test:functions" in scripts:
                    node_test.append([runner_bin, "run", "test:functions"])
            else:
                vitest_bin = _resolve_node_bin(sub, "vitest")
                if vitest_bin:
                    node_test.append([vitest_bin, "run"])

            if runner_bin and "build" in scripts:
                node_build.append([runner_bin, "run", "build"])
            elif runner_bin:
                node_build.extend(
                    [runner_bin, "run", b_script]
                    for b_script in sorted(
                        k for k in scripts if isinstance(k, str) and k.startswith("build:")
                    )
                )

            dev_deps = pkg_map.get("devDependencies", {})
            deps = pkg_map.get("dependencies", {})
            has_ts = (
                (sub / "tsconfig.json").is_file()
                or (sub / "tsconfig.base.json").is_file()
                or (isinstance(dev_deps, Mapping) and "typescript" in dev_deps)
                or (isinstance(deps, Mapping) and "typescript" in deps)
            )

            _ = pm_name
            if node_lint or node_type or node_test or node_build:
                suites.append(
                    DiscoveredVerifySuite(
                        subproject_root=rel_name,
                        language="typescript" if has_ts else "javascript",
                        lint_cmds=node_lint,
                        type_cmds=node_type,
                        test_cmds=node_test,
                        build_cmds=node_build,
                    )
                )

        if (sub / "Cargo.toml").is_file():
            cargo_bin = shutil.which("cargo")
            if not cargo_bin:
                home_cargo = Path.home() / ".cargo" / "bin" / "cargo.exe"
                if home_cargo.is_file():
                    cargo_bin = str(home_cargo)
            if cargo_bin:
                suites.append(
                    DiscoveredVerifySuite(
                        subproject_root=rel_name,
                        language="rust",
                        type_cmds=[[cargo_bin, "check"]],
                        test_cmds=[[cargo_bin, "test"]],
                    )
                )

        if (sub / "go.mod").is_file():
            go_bin = shutil.which("go")
            if go_bin:
                suites.append(
                    DiscoveredVerifySuite(
                        subproject_root=rel_name,
                        language="go",
                        test_cmds=[[go_bin, "test", "./..."]],
                    )
                )

    return suites


def top_modules_from_graph(
    graph: CodeGraph | None,
    entry_points: Sequence[str],
    *,
    limit: int = 12,
) -> list[str]:
    """Compute top architectural modules from normalized CodeGraph (works for Graphify & Builtin)."""
    if graph is None or not graph.symbols:
        return list(entry_points[:limit])

    symbols_by_file: dict[str, int] = {}
    file_of_symbol: dict[str, str] = {}
    raw_syms = graph.symbols.values() if isinstance(graph.symbols, Mapping) else graph.symbols
    for sym in raw_syms:
        fpath = sym.file.replace("\\", "/").strip()
        if not fpath:
            continue
        symbols_by_file[fpath] = symbols_by_file.get(fpath, 0) + 1
        file_of_symbol[sym.id] = fpath

    degree_by_file: dict[str, int] = {}
    for edge in graph.edges:
        src = file_of_symbol.get(edge.source)
        dst = file_of_symbol.get(edge.target)
        if src and dst and src != dst:
            degree_by_file[dst] = degree_by_file.get(dst, 0) + 2
            degree_by_file[src] = degree_by_file.get(src, 0) + 1

    ranked: list[tuple[int, int, str]] = []
    for fpath, sym_count in symbols_by_file.items():
        lowered = fpath.lower()
        if "/tests/" in lowered or lowered.startswith("tests/") or ".test." in lowered:
            continue
        ranked.append((degree_by_file.get(fpath, 0) + sym_count, sym_count, fpath))

    ranked.sort(key=lambda item: (-item[0], -item[1], item[2]))

    selected: list[str] = []
    seen: set[str] = set()
    for entry in entry_points:
        if entry not in seen and len(selected) < limit:
            seen.add(entry)
            syms = symbols_by_file.get(entry, 0)
            selected.append(f"{entry} ({syms} symbols)" if syms else entry)
    for _score, sym_count, fpath in ranked:
        if fpath not in seen and len(selected) < limit:
            seen.add(fpath)
            selected.append(f"{fpath} ({sym_count} symbols)")
    return selected


def _build_stack_inventory(repo: Path) -> str:
    """Deterministically extract dependency/stack inventory from manifests (<= 600 tokens)."""
    lines: list[str] = ["# Stack Inventory", ""]
    for rel_name, sub in _candidate_subprojects(repo):
        prefix = "" if rel_name == "." else f"{rel_name}/"
        pyproject = sub / "pyproject.toml"
        if pyproject.is_file():
            try:
                data = tomllib.loads(_read_text_safe(pyproject))
            except Exception:
                data = {}
            proj = data.get("project", {}) if isinstance(data, Mapping) else {}
            if isinstance(proj, Mapping):
                req_py = proj.get("requires-python")
                deps = proj.get("dependencies", [])
                dep_names = (
                    [str(d).split(">=")[0].split("==")[0].strip() for d in deps[:15]]
                    if isinstance(deps, list)
                    else []
                )
                lines.append(
                    f"- {prefix}pyproject.toml: python={req_py or 'unspecified'}"
                    + (f", deps=[{', '.join(dep_names)}]" if dep_names else "")
                )

        pkg_json = sub / "package.json"
        if pkg_json.is_file():
            try:
                pkg = json.loads(_read_text_safe(pkg_json))
            except json.JSONDecodeError:
                pkg = {}
            if isinstance(pkg, Mapping):
                deps_map = pkg.get("dependencies", {})
                dev_map = pkg.get("devDependencies", {})
                dep_keys = sorted(deps_map.keys())[:12] if isinstance(deps_map, Mapping) else []
                dev_keys = sorted(dev_map.keys())[:8] if isinstance(dev_map, Mapping) else []
                lines.append(
                    f"- {prefix}package.json: deps=[{', '.join(dep_keys)}]"
                    + (f", dev=[{', '.join(dev_keys)}]" if dev_keys else "")
                )

        cargo_toml = sub / "Cargo.toml"
        if cargo_toml.is_file():
            lines.append(f"- {prefix}Cargo.toml: Rust crate detected")

    if (repo / "tech-lock.json").is_file():
        lines.append("- tech-lock.json: authoritative version lock present")

    if len(lines) <= 2:
        lines.append("- No standard dependency manifest detected.")
    return _cap_to_tokens("\n".join(lines), 600)


def _count_output_lines(res: ExecResult) -> int:
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    return sum(1 for ln in combined.splitlines() if ln.strip())


def _run_tool_audit(repo: Path, suites: Sequence[DiscoveredVerifySuite]) -> list[ToolCheckRecord]:
    """Run installed open-source quality and security tools in read-only baseline mode."""
    records: list[ToolCheckRecord] = []

    # 1. Subproject lint & type baselines (fast read-only)
    for suite in suites:
        sub_cwd = repo if suite.subproject_root == "." else (repo / suite.subproject_root)
        if not sub_cwd.is_dir():
            continue
        for cmd in suite.lint_cmds[:1]:
            tool_name = Path(cmd[0]).stem.lower()
            t0 = time.monotonic()
            try:
                res = safe_run(cmd, cwd=sub_cwd, timeout_s=_TOOL_TIMEOUT_S)
                dur = int((time.monotonic() - t0) * 1000)
                if res.returncode == 0:
                    records.append(
                        ToolCheckRecord(
                            tool_id=f"{tool_name}:{suite.subproject_root}",
                            category="lint",
                            status="passed",
                            summary="0 lint issues",
                            findings_count=0,
                            duration_ms=dur,
                            command_preview=" ".join(cmd[:4]),
                        )
                    )
                else:
                    cnt = max(1, _count_output_lines(res))
                    records.append(
                        ToolCheckRecord(
                            tool_id=f"{tool_name}:{suite.subproject_root}",
                            category="lint",
                            status="warnings",
                            summary=f"Baseline reported issues (exit={res.returncode})",
                            findings_count=cnt,
                            duration_ms=dur,
                            command_preview=" ".join(cmd[:4]),
                        )
                    )
            except Exception as exc:
                records.append(
                    ToolCheckRecord(
                        tool_id=f"{tool_name}:{suite.subproject_root}",
                        category="lint",
                        status="degraded",
                        summary=f"Invocation error: {exc}",
                        command_preview=" ".join(cmd[:4]),
                    )
                )

    # 2. Global security / supply-chain open-source tools
    has_git = (repo / ".git").exists()
    sec_tools: list[tuple[str, list[str], list[str] | None]] = [
        (
            "gitleaks",
            ["detect", "--source", ".", "--no-banner", "--redact"] + ([] if has_git else ["--no-git"]),
            ["detect", "--source", ".", "--no-banner", "--redact", "--no-git"],
        ),
        ("semgrep", ["--config", "auto", "--quiet", "--error", "."], None),
        ("osv-scanner", ["--recursive", "."], None),
    ]
    for bin_name, args, repair_args in sec_tools:
        found = shutil.which(bin_name)
        if not found:
            records.append(
                ToolCheckRecord(
                    tool_id=bin_name,
                    category="security",
                    status="not_installed",
                    summary=f"{bin_name} not installed on PATH",
                )
            )
            continue
        t0 = time.monotonic()
        repaired = False
        repair_note: str | None = None
        try:
            res = safe_run([found, *args], cwd=repo, timeout_s=_TOOL_TIMEOUT_S)
            if res.returncode not in (0, 1) and repair_args is not None and repair_args != args:
                res = safe_run([found, *repair_args], cwd=repo, timeout_s=_TOOL_TIMEOUT_S)
                repaired = True
                repair_note = "Retried with --no-git safe fallback"
            dur = int((time.monotonic() - t0) * 1000)
            if res.returncode == 0:
                records.append(
                    ToolCheckRecord(
                        tool_id=bin_name,
                        category="security",
                        status="repaired" if repaired else "passed",
                        summary="0 findings",
                        findings_count=0,
                        repair_attempted=repaired,
                        repair_note=repair_note,
                        duration_ms=dur,
                        command_preview=f"{bin_name} {' '.join(args[:3])}",
                    )
                )
            else:
                records.append(
                    ToolCheckRecord(
                        tool_id=bin_name,
                        category="security",
                        status="warnings",
                        summary=f"Baseline findings reported (exit={res.returncode})",
                        findings_count=max(1, _count_output_lines(res)),
                        repair_attempted=repaired,
                        repair_note=repair_note,
                        duration_ms=dur,
                        command_preview=f"{bin_name} {' '.join(args[:3])}",
                    )
                )
        except Exception as exc:
            records.append(
                ToolCheckRecord(
                    tool_id=bin_name,
                    category="security",
                    status="degraded",
                    summary=f"Execution error: {exc}",
                )
            )

    return records


def _has_real_content(text: str, empty_headers: frozenset[str]) -> bool:
    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("#") and s.lstrip("#").strip().lower() in empty_headers:
            continue
        return True
    return False


def _merge_rules_preserving_user(
    existing: str,
    additions: Sequence[str],
    verify_cmds: Sequence[str],
) -> str:
    """Merge newly extracted rules and verification commands without wiping user-curated Rules.md."""
    has_rules = _has_real_content(existing, frozenset({"rules", "active rules"}))
    base_lines = [ln.rstrip() for ln in existing.splitlines()] if has_rules else ["# Rules", ""]
    seen = {" ".join(ln.strip().split()).lower() for ln in base_lines if ln.strip()}
    for item in additions:
        bullet = item.strip()
        if not bullet:
            continue
        if not bullet.startswith("- "):
            bullet = f"- {bullet}"
        key = " ".join(bullet.split()).lower()
        if key not in seen:
            seen.add(key)
            base_lines.append(bullet)

    if verify_cmds and "## verification commands" not in "\n".join(base_lines).lower():
        base_lines.extend(["", "## Verification commands", *[f"- `{cmd}`" for cmd in verify_cmds]])

    if len([ln for ln in base_lines if ln.strip() and not ln.strip().startswith("#")]) == 0:
        base_lines.append(
            "- Keep all edits surgical, strictly typed, tested, and free of stubs or placeholders."
        )

    return _cap_to_tokens("\n".join(base_lines).strip() + "\n", 1_000)


class DeepAnalyzer:
    """Orchestrates 5-stage Deep Analysis with self-healing tool checks and Brain synthesis."""

    def __init__(
        self,
        *,
        map_manager: AnalysisMapBuilder,
        brain_for: Callable[[str], BrainStore],
        codemap_registry: ProviderRegistry | None = None,
        llm_router: SynthesisLLMRouter | None = None,
    ) -> None:
        self._map_manager = map_manager
        self._brain_for = brain_for
        self._codemap_registry = codemap_registry
        self._llm_router = llm_router

    async def _notify(
        self,
        cb: StageProgressCallback | None,
        stage: str,
        detail: str,
    ) -> None:
        if cb is None:
            return
        res = cb(stage, detail)
        if asyncio.iscoroutine(res):
            await res

    def _load_graph_from_result(self, result: MapResult | None) -> CodeGraph | None:
        if result is None or not result.ok or result.out_dir is None:
            return None
        if self._codemap_registry is not None:
            try:
                provider = self._codemap_registry.get(result.provider)
                return provider.load(result.out_dir)
            except Exception as exc:
                logger.debug("Provider load failed for %s: %s", result.provider, exc)
        # Fallback: try BuiltinAstProvider loader
        try:
            return BuiltinAstProvider().load(result.out_dir)
        except Exception:
            return None

    async def _run_codemap_with_self_heal(
        self,
        *,
        project_id: str,
        repo: Path,
        commit_sha: str,
        has_source_files: bool,
    ) -> tuple[MapResult | None, CodeGraph | None, ToolCheckRecord]:
        t0 = time.monotonic()
        await asyncio.to_thread(write_graph_ignore, repo)

        map_result: MapResult | None = None
        code_graph: CodeGraph | None = None
        repair_attempted = False
        repair_note: str | None = None

        try:
            map_result = await self._map_manager.build_trusted(
                project_id, repo, commit_sha, incremental=False
            )
            code_graph = await asyncio.to_thread(self._load_graph_from_result, map_result)
        except (GladronError, OSError) as exc:
            logger.warning("Primary CodeMap build failed for %s: %s", project_id, exc)
            map_result = None
            code_graph = None

        reported_nodes = (
            map_result.summary.node_count
            if (map_result is not None and map_result.summary is not None)
            else 0
        )
        loaded_nodes = len(code_graph.symbols) if code_graph is not None else 0
        effective_nodes = max(reported_nodes, loaded_nodes)

        needs_heal = (
            map_result is None
            or not map_result.ok
            or (has_source_files and effective_nodes == 0)
        )
        if needs_heal:
            repair_attempted = True
            # Rewrite clean .graphifyignore and fall back to BuiltinAstProvider if primary failed
            await asyncio.to_thread(write_graph_ignore, repo)
            try:
                builtin = BuiltinAstProvider()
                dirs = getattr(self._map_manager, "dirs", getattr(self._map_manager, "_dirs", None))
                if map_result is not None and map_result.out_dir is not None:
                    fallback_out = map_result.out_dir
                elif isinstance(dirs, DataDirs):
                    fallback_out = trusted_map_dir(dirs, project_id, commit_sha)
                else:
                    fallback_out = self._brain_for(project_id).root / "codemap_fallback"
                fallback_out.mkdir(parents=True, exist_ok=True)
                summary = await asyncio.to_thread(builtin.build, repo, fallback_out, commit=commit_sha)
                code_graph = await asyncio.to_thread(builtin.load, fallback_out)
                record_state = getattr(self._map_manager, "record_state", None)
                if callable(record_state):
                    record_state(
                        project_id=project_id,
                        commit_sha=commit_sha,
                        provider=builtin.name,
                        summary=summary,
                        status="DEGRADED" if summary.degraded else "OK",
                    )
                map_result = MapResult(
                    ok=True,
                    provider=builtin.name,
                    degraded=summary.degraded,
                    commit=commit_sha,
                    out_dir=fallback_out,
                    summary=summary,
                    message="repaired via builtin multi-language AST provider",
                )
                repair_note = "Primary CodeMap failed or returned empty; healed via BuiltinAstProvider"
            except Exception as heal_exc:
                repair_note = f"CodeMap self-heal failed: {heal_exc}"

        # Publish graphify-out/ into repository so workers & chat have immediate local access
        if map_result is not None and map_result.ok and map_result.out_dir is not None:
            try:
                await asyncio.to_thread(publish_worker_map, map_result.out_dir, repo)
            except Exception as pub_exc:
                logger.debug("publish_worker_map skipped for %s: %s", project_id, pub_exc)

        dur = int((time.monotonic() - t0) * 1000)
        nodes = len(code_graph.symbols) if code_graph is not None else 0
        edges = len(code_graph.edges) if code_graph is not None else 0
        if map_result is not None and map_result.ok:
            status: Literal["passed", "repaired", "degraded"] = "repaired" if repair_attempted else "passed"
            summary_txt = f"{map_result.provider}: {nodes} symbols, {edges} edges"
        else:
            status = "degraded"
            summary_txt = repair_note or "CodeMap unavailable"

        return (
            map_result,
            code_graph,
            ToolCheckRecord(
                tool_id=map_result.provider if map_result else "codemap",
                category="codemap",
                status=status,
                summary=summary_txt,
                findings_count=0,
                repair_attempted=repair_attempted,
                repair_note=repair_note,
                duration_ms=dur,
            ),
        )

    async def _synthesize_brain_with_llm(
        self,
        *,
        project_id: str,
        repo: Path,
        inspection: FolderInspection,
        repomap_text: str,
        stack_inventory: str,
        top_modules: Sequence[str],
        verify_cmds: Sequence[str],
    ) -> BrainSynthesisPayload | None:
        if self._llm_router is None or inspection.file_count == 0:
            return None

        readme_excerpt = _read_text_safe(repo / "README.md", max_bytes=2_000)
        agents_excerpt = _read_text_safe(repo / "AGENTS.md", max_bytes=2_000)
        prompt_parts = [
            f"Repository: {repo.name} ({inspection.file_count} files)",
            f"Languages: {', '.join(f'{k}:{v}' for k, v in inspection.languages.items()) or 'unknown'}",
            f"Top modules: {', '.join(top_modules[:10]) or 'none'}",
            f"Verification commands: {', '.join(verify_cmds) or 'none'}",
            f"### Stack Inventory\n{stack_inventory}",
            f"### PageRank RepoMap\n{_cap_to_tokens(repomap_text, 1_500)}",
        ]
        if agents_excerpt:
            prompt_parts.append(f"### AGENTS.md excerpt\n{agents_excerpt[:1200]}")
        elif readme_excerpt:
            prompt_parts.append(f"### README.md excerpt\n{readme_excerpt[:1200]}")

        messages = [
            LLMMessage(
                role="system",
                content=(
                    "You are Gladron Core's Project Brain Architect. Produce dense, token-compact, "
                    "factual markdown memory files from the verified repository signals below. "
                    "Never invent files or libraries not present in the input."
                ),
            ),
            LLMMessage(role="user", content=_cap_to_tokens("\n\n".join(prompt_parts), 3_500)),
        ]
        for purpose in ("summarize", "research", "chat"):
            try:
                return await self._llm_router.complete_structured(
                    project_id,
                    purpose,
                    messages,
                    BrainSynthesisPayload,
                    max_tokens=1_500,
                    temperature=0.1,
                )
            except GladronError:
                continue
            except Exception as exc:
                logger.debug("Stage-5 LLM Brain synthesis skipped (%s): %s", purpose, exc)
                break
        return None

    async def analyze(
        self,
        *,
        project_id: str,
        repo: Path,
        commit_sha: str | None,
        entry_points: Sequence[str],
        frameworks: Sequence[str],
        base_rules_bullets: Sequence[str],
        on_stage: StageProgressCallback | None = None,
    ) -> tuple[DeepAnalysisReport, MapResult | None, CodeGraph | None, list[str]]:
        """Execute all 5 Deep Analysis stages + self-verification gate."""
        now = datetime.now(UTC)
        brain = self._brain_for(project_id)
        repo_brain = BrainStore(repo / ".gladron_brain")
        for store in (brain, repo_brain):
            await asyncio.to_thread(store.scaffold)

        # Stage 1: Inspection & Monorepo Verify Suite Discovery
        await self._notify(
            on_stage,
            "stack_discovery",
            "Discovering monorepo stacks, entry points, and verification suites...",
        )
        inspection = await asyncio.to_thread(inspect_folder, repo)
        suites = await asyncio.to_thread(discover_project_suites, repo)
        suites_json = json.dumps([s.model_dump(mode="json") for s in suites], indent=2) + "\n"
        for store in (brain, repo_brain):
            await asyncio.to_thread(store.write_text, VERIFY_SUITES_FILE, suites_json)

        verify_cmds: list[str] = []
        for s in suites:
            prefix = "" if s.subproject_root == "." else f"[{s.subproject_root}] "
            for grp in (s.lint_cmds, s.type_cmds, s.test_cmds):
                verify_cmds.extend(
                    f"{prefix}{Path(cmd[0]).name} {' '.join(cmd[1:])}".strip() for cmd in grp
                )
        verify_cmds = list(dict.fromkeys(verify_cmds))

        # Stage 2: CodeMap (Graphify + Self-Heal + Publish) + PageRank RepoMap
        await self._notify(
            on_stage,
            "indexing_codemap",
            "Running Graphify CodeMap, self-check, and PageRank RepoMap...",
        )
        effective_commit = commit_sha or _SNAPSHOT_COMMIT_SHA
        has_source = bool(inspection.languages)
        map_result, code_graph, codemap_check = await self._run_codemap_with_self_heal(
            project_id=project_id,
            repo=repo,
            commit_sha=effective_commit,
            has_source_files=has_source,
        )
        top_modules = top_modules_from_graph(code_graph, entry_points)

        t_rm = time.monotonic()
        repomap = await asyncio.to_thread(
            build_repo_map,
            repo,
            graph=code_graph,
            commit_sha=commit_sha,
            token_budget=DEFAULT_GLOBAL_MAP_BUDGET,
        )
        repomap_text = repomap.text or "# RepoMap\n\n(no supported source files indexed)\n"
        for store in (brain, repo_brain):
            await asyncio.to_thread(store.write_text, REPO_MAP_FILE, repomap_text)
        repomap_check = ToolCheckRecord(
            tool_id="repomap_pagerank",
            category="codemap",
            status="passed",
            summary=f"{len(repomap.files_included)} ranked files ({repomap.tokens} tokens)",
            duration_ms=int((time.monotonic() - t_rm) * 1000),
        )

        # Stage 3: Open-Source Quality & Security Baseline Audit
        await self._notify(
            on_stage,
            "tool_audit",
            "Running installed open-source lint & security baseline tools...",
        )
        audit_checks = await asyncio.to_thread(_run_tool_audit, repo, suites)
        all_checks = [codemap_check, repomap_check, *audit_checks]
        audit_json = json.dumps([c.model_dump(mode="json") for c in all_checks], indent=2) + "\n"
        for store in (brain, repo_brain):
            await asyncio.to_thread(store.write_text, TOOL_AUDIT_FILE, audit_json)

        # Stage 4: Stack & Dependency Inventory
        stack_inventory = await asyncio.to_thread(_build_stack_inventory, repo)
        for store in (brain, repo_brain):
            await asyncio.to_thread(store.write_text, STACK_INVENTORY_FILE, stack_inventory + "\n")

        # Stage 5: Deep Brain Synthesis (LLM + Deterministic Fallback)
        await self._notify(
            on_stage,
            "synthesizing_brain",
            "Synthesizing Brain Core.md, Rules.md, Conventions, and Knowledge...",
        )
        synth = await self._synthesize_brain_with_llm(
            project_id=project_id,
            repo=repo,
            inspection=inspection,
            repomap_text=repomap_text,
            stack_inventory=stack_inventory,
            top_modules=top_modules,
            verify_cmds=verify_cmds,
        )
        llm_synthesized = synth is not None

        if synth is not None:
            core_md = _cap_to_tokens(synth.core_invariants_md, 800) + "\n"
            arch_md = _cap_to_tokens(synth.architecture_concept_md, 1_200) + "\n"
            conv_md = _cap_to_tokens(synth.conventions_md, 500) + "\n"
            extra_rules = [*base_rules_bullets, *synth.extracted_rules[:8]]
        else:
            langs = ", ".join(f"{k} ({v})" for k, v in inspection.languages.items()) or "unknown"
            core_md = _cap_to_tokens(
                "\n".join(
                    [
                        f"# Core Invariants — {repo.name}",
                        "",
                        f"- Languages: {langs}",
                        f"- Entry points: {', '.join(entry_points[:8]) or 'none detected'}",
                        f"- Key modules: {', '.join(top_modules[:8]) or 'none detected'}",
                        f"- Test frameworks: {', '.join(frameworks) or 'none detected'}",
                        "- Keep edits surgical, strictly typed, tested, and free of stubs/placeholders.",
                    ]
                ),
                800,
            ) + "\n"
            arch_md = _cap_to_tokens(
                "\n".join(
                    [
                        f"# Architecture Overview — {repo.name}",
                        "",
                        "## Key Modules",
                        *([f"- {m}" for m in top_modules] or ["- none detected"]),
                        "",
                        "## Stack Inventory",
                        stack_inventory,
                    ]
                ),
                1_200,
            ) + "\n"
            conv_md = _cap_to_tokens(
                "\n".join(
                    [
                        "# Conventions",
                        "",
                        f"- Languages: {langs}",
                        f"- Manifests: {', '.join(inspection.manifests[:10]) or 'none'}",
                        f"- Verify commands: {', '.join(verify_cmds[:8]) or 'none'}",
                    ]
                ),
                500,
            ) + "\n"
            extra_rules = list(base_rules_bullets)

        actor = analyzer_actor("deep-analyzer")
        for store in (brain, repo_brain):
            existing_rules = store.read_text("Rules.md") if store.exists("Rules.md") else ""
            merged_rules = _merge_rules_preserving_user(existing_rules, extra_rules, verify_cmds)
            await asyncio.to_thread(store.write_protected, "Rules.md", merged_rules, actor=actor)
            await asyncio.to_thread(store.write_protected, "Core.md", core_md, actor=actor)
            await asyncio.to_thread(store.write_text, "CONVENTIONS.md", conv_md)
            await asyncio.to_thread(store.write_text, "knowledge/concepts/architecture.md", arch_md)
            index_md = (
                "# Knowledge Index\n\n"
                "- [Architecture Overview](concepts/architecture.md)\n"
                f"- Updated: {to_iso_z(now)}\n"
            )
            await asyncio.to_thread(store.write_text, "knowledge/index.md", index_md)

        # Stage 5b: Mandatory Self-Verification Gate
        await self._notify(
            on_stage,
            "self_verifying",
            "Verifying all Brain artifacts, CodeMap outputs, and token budgets...",
        )
        # Stage 3b (V8): Lightweight Retrieval Eval, CacheLint, Hooks/MCP, and Brain Self-Test badges
        v8_checks: list[ToolCheckRecord] = []
        try:
            from app.memory.context_builder import lint_zone_a_prefix

            cache_report = lint_zone_a_prefix(core_md + "\n" + conv_md)
            v8_checks.append(
                ToolCheckRecord(
                    tool_id="v8-cachelint",
                    category="lint",
                    status="passed" if cache_report.ok else "warnings",
                    summary=(
                        "Static prefix cache-clean"
                        if cache_report.ok
                        else f"{len(cache_report.warnings)} volatile token(s) in Brain Core/Conventions"
                    ),
                    findings_count=len(cache_report.warnings),
                )
            )
        except Exception as exc:
            logger.debug("Stage 3b CacheLint skipped: %s", exc)

        hooks_ok = (repo / ".agents" / "hooks.json").is_file()
        mcp_ok = (repo / ".agents" / "mcp_config.json").is_file()
        hooks_state = "present" if hooks_ok else "missing"
        mcp_state = "present" if mcp_ok else "missing"
        v8_checks.append(
            ToolCheckRecord(
                tool_id="v8-hooks-mcp",
                category="security",
                status="passed" if (hooks_ok and mcp_ok) else "warnings",
                summary=f"hooks.json={hooks_state}, mcp_config.json={mcp_state}",
                findings_count=int(not hooks_ok) + int(not mcp_ok),
            )
        )

        try:
            from app.memory.brain_selftest import run_brain_selftest

            st_res = await asyncio.to_thread(
                run_brain_selftest, brain=brain, repo_root=repo
            )
            v8_checks.append(
                ToolCheckRecord(
                    tool_id="v8-brain-selftest",
                    category="test",
                    status="passed" if st_res.passed else "warnings",
                    summary=(
                        f"Brain self-test: {st_res.passed_cases}/{st_res.total_cases} passed, "
                        f"{st_res.controls_missed} missed"
                    ),
                    findings_count=st_res.controls_missed,
                )
            )
        except Exception as exc:
            logger.debug("Stage 3b Brain self-test skipped: %s", exc)

        all_checks.extend(v8_checks)
        required_artifacts = (
            "Core.md",
            "Rules.md",
            "CONVENTIONS.md",
            REPO_MAP_FILE,
            STACK_INVENTORY_FILE,
            VERIFY_SUITES_FILE,
            TOOL_AUDIT_FILE,
            "knowledge/concepts/architecture.md",
        )
        verified_map: dict[str, bool] = {}
        self_notes: list[str] = []

        def _artifact_valid(store: BrainStore, rel_path: str) -> bool:
            if not store.exists(rel_path):
                return False
            content = store.read_text(rel_path).strip()
            if rel_path.endswith(".json"):
                try:
                    json.loads(content)
                    return True
                except ValueError:
                    return False
            return len(content) > 10

        for rel in required_artifacts:
            ok = _artifact_valid(brain, rel)
            if not ok and _artifact_valid(repo_brain, rel):
                # Auto-repair internal brain from repo_brain mirror
                mirror_text = repo_brain.read_text(rel)
                if rel in {"Core.md", "Rules.md"}:
                    await asyncio.to_thread(brain.write_protected, rel, mirror_text, actor=actor)
                else:
                    await asyncio.to_thread(brain.write_text, rel, mirror_text)
                ok = _artifact_valid(brain, rel)
                if ok:
                    self_notes.append(f"Auto-repaired missing artifact {rel}")
            verified_map[rel] = ok
            if not ok:
                self_notes.append(f"Artifact verification failed: {rel}")

        self_check_passed = all(verified_map.values())
        report = DeepAnalysisReport(
            project_id=project_id,
            analyzed_at=to_iso_z(now),
            commit_sha=commit_sha,
            codemap_provider=map_result.provider if map_result else "none",
            codemap_nodes=max(
                len(code_graph.symbols) if code_graph else 0,
                map_result.summary.node_count
                if (map_result is not None and map_result.summary is not None)
                else 0,
            ),
            codemap_edges=max(
                len(code_graph.edges) if code_graph else 0,
                map_result.summary.edge_count
                if (map_result is not None and map_result.summary is not None)
                else 0,
            ),
            repomap_tokens=repomap.tokens,
            repomap_files=len(repomap.files_included),
            verify_suites=suites,
            tool_checks=all_checks,
            brain_artifacts_verified=verified_map,
            brain_llm_synthesized=llm_synthesized,
            self_check_passed=self_check_passed,
            self_check_notes=self_notes,
        )
        report_json = json.dumps(report.model_dump(mode="json"), indent=2) + "\n"
        for store in (brain, repo_brain):
            await asyncio.to_thread(store.write_text, ANALYSIS_REPORT_FILE, report_json)

        return report, map_result, code_graph, top_modules

    async def fast_start_analyze(
        self,
        *,
        project_id: str,
        repo: Path,
        commit_sha: str,
        entry_points: Sequence[str] = (),
        frameworks: Sequence[str] = (),
        base_rules_bullets: Sequence[str] = (),
    ) -> FastStartReport:
        """Execute <10s zero-LLM Fast-Start Tier: suites + SQLite Hybrid RRF + <=600-tok topology map."""
        t0 = time.monotonic()
        now = datetime.now(UTC)
        brain = self._brain_for(project_id)
        repo_brain = BrainStore(repo / ".gladron_brain")
        await asyncio.to_thread(brain.scaffold)
        await asyncio.to_thread(repo_brain.scaffold)
        await asyncio.to_thread(write_graph_ignore, repo)

        suites = await asyncio.to_thread(discover_project_suites, repo)
        suites_json = json.dumps([s.model_dump(mode="json") for s in suites], indent=2) + "\n"
        verify_cmds = [
            " ".join(cmd[:3])
            for s in suites
            for grp in (s.lint_cmds, s.type_cmds, s.test_cmds)
            for cmd in grp[:1]
        ]

        retriever = HybridRetriever(brain.root / RETRIEVAL_INDEX_DB, repo)
        delta = await asyncio.to_thread(retriever.sync_delta)

        topo = await asyncio.to_thread(
            build_topology_repo_map,
            repo,
            token_budget=DEFAULT_TOPOLOGY_MAP_BUDGET,
            commit_sha=commit_sha,
        )
        repomap_text = topo.text.strip() or "# Repo Map\n\n_No source files indexed yet._"

        actor = analyzer_actor("deep-analyzer-fast")
        core_md = (
            f"# Core Invariants — {repo.name}\n\n"
            f"- Entry points: {', '.join(entry_points[:6]) or 'auto-discovered'}\n"
            f"- Test frameworks: {', '.join(frameworks) or 'auto-discovered'}\n"
            "- Keep edits surgical, strictly typed, tested, and free of stubs.\n"
        )
        for store in (brain, repo_brain):
            await asyncio.to_thread(store.write_text, VERIFY_SUITES_FILE, suites_json)
            await asyncio.to_thread(store.write_text, REPO_MAP_FILE, repomap_text + "\n")
            existing_rules = store.read_text("Rules.md") if store.exists("Rules.md") else ""
            merged = _merge_rules_preserving_user(existing_rules, base_rules_bullets, verify_cmds)
            await asyncio.to_thread(store.write_protected, "Rules.md", merged, actor=actor)
            if not store.exists("Core.md") or len(store.read_text("Core.md").strip()) <= 20:
                await asyncio.to_thread(store.write_protected, "Core.md", core_md, actor=actor)

        # Ensure an initial CodeMap state exists so CodeMap endpoints work immediately after Fast-Start
        effective_commit = commit_sha if (commit_sha and len(commit_sha) >= 7) else _SNAPSHOT_COMMIT_SHA
        latest_ok_fn = getattr(self._map_manager, "latest_ok", None)
        dirs = getattr(self._map_manager, "dirs", getattr(self._map_manager, "_dirs", None))
        has_valid_map = False
        if callable(latest_ok_fn):
            existing_state = latest_ok_fn(project_id)
            if existing_state is not None and isinstance(dirs, DataDirs):
                existing_commit = getattr(existing_state, "commit_sha", None)
                if isinstance(existing_commit, str):
                    try:
                        has_valid_map = (
                            trusted_map_dir(dirs, project_id, existing_commit) / "graph.json"
                        ).is_file()
                    except GladronError:
                        has_valid_map = False
        if not has_valid_map:
            try:
                await self._run_codemap_with_self_heal(
                    project_id=project_id,
                    repo=repo,
                    commit_sha=effective_commit,
                    has_source_files=delta.total_indexed_files > 0,
                )
            except Exception as exc:
                logger.warning("Fast-Start initial CodeMap build skipped for %s: %s", project_id, exc)

        dur = int((time.monotonic() - t0) * 1000)
        return FastStartReport(
            project_id=project_id,
            analyzed_at=to_iso_z(now),
            commit_sha=commit_sha,
            retrieval_indexed_files=delta.total_indexed_files,
            co_change_edges=delta.co_change_edges,
            repomap_tokens=topo.tokens,
            repomap_files=len(topo.files_included),
            verify_suites=suites,
            duration_ms=dur,
            ready_for_coding=True,
        )
