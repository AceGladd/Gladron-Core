"""Zero-token Prompt Studio compiler, 1-call Master Prompt synthesizer, and optional verifier."""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, Literal

import tree_sitter
from pydantic import ConfigDict, Field

from app.codemap.builtin_ts import load_parsers
from app.codemap.context_packer import pack_task_context
from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB, HybridRetriever
from app.codemap.provider import CodeGraph
from app.codemap.repomap import build_topology_repo_map
from app.codemap.skeleton import skeletonize_python
from app.codemap.skeleton_ts import skeletonize_ts
from app.core.dual_gear import select_execution_gear
from app.core.errors import ConfigError, ExecError, NotFoundError, PathEscapeError
from app.core.paths import resolve_within
from app.core.redactor import get_redactor
from app.core.safe_exec import safe_run, safe_run_async
from app.core.tier0_autofix import run_tier0_autofix
from app.core.types import FrozenModel
from app.core.verify_hardening import detect_reward_hacking, scan_diff_secrets
from app.llm.router import LLMRouter
from app.llm.types import CompletionRequest, LLMMessage, ProviderClient
from app.memory.context_builder import (
    compile_zone_a,
    estimate_tokens,
    fence_untrusted,
    lint_zone_a_prefix,
)
from app.memory.global_rules import merge_global_and_project_rules, read_rules_file
from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever
from app.pipeline.log_slicer import slice_verification_log
from app.pipeline.stubs import stub_check_files

__all__ = [
    "CompiledStudioPrompt",
    "FileIncludeMode",
    "PromptCompileOptions",
    "PromptEconomics",
    "PromptFileCandidate",
    "PromptMode",
    "ResolvedFileMode",
    "StudioVerifyFinding",
    "StudioVerifyResult",
    "SynthesizePromptResult",
    "compile_studio_prompt",
    "synthesize_master_prompt",
    "verify_studio_workspace",
]

PromptMode = Literal["task", "architecture", "refactor"]
FileIncludeMode = Literal["auto", "full", "skeleton", "exclude"]
ResolvedFileMode = Literal["full", "skeleton", "excluded"]

_MAX_SOURCE_BYTES: Final[int] = 250_000
_MULTI_BLANK_RE: Final[re.Pattern[str]] = re.compile(r"\n{3,}")
_TURKISH_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"[\u00e7\u011f\u0131\u00f6\u015f\u00fc\u00c7\u011e\u0130\u00d6\u015e\u00dc]"
    r"|\b(?:yap|ekle|duzenle|mimari|proje|hata|coz|temizle|optimize|lutfen|istiyorum)\b",
    re.IGNORECASE,
)
_OUTLINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:#{1,4}\s+.+|\[[^\]]+\]|(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl|type|func|interface|class)\s+.+)$"
)
_SKIP_GIT_PREFIXES: Final[tuple[str, ...]] = (
    ".gladron/",
    ".gladron_brain/",
    "graphify-out/",
    "node_modules/",
    ".venv/",
)


class PromptFileCandidate(FrozenModel):
    """Ranked repository file candidate with resolution mode and token telemetry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    mode: ResolvedFileMode
    reason: str
    rrf_score: float = 0.0
    raw_tokens: int = Field(default=0, ge=0)
    included_tokens: int = Field(default=0, ge=0)
    is_dirty: bool = False
    is_blast_radius: bool = False
    symbols: list[str] = Field(default_factory=list)


class PromptCompileOptions(FrozenModel):
    """Input configuration for 0-token Prompt Studio compilation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    goal: str = Field(min_length=1, max_length=16_000)
    mode: PromptMode = "task"
    token_budget: int = Field(default=16_000, ge=2_000, le=128_000)
    include_dirty_git: bool = True
    include_rules: bool = True
    include_anti_stub: bool = True
    include_security_checklist: bool = False
    file_overrides: dict[str, FileIncludeMode] = Field(default_factory=dict)
    max_files: int = Field(default=16, ge=1, le=40)


class PromptEconomics(FrozenModel):
    """Measured token savings, prompt-cache stability, and complexity telemetry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    raw_naive_tokens: int = Field(default=0, ge=0)
    compiled_tokens: int = Field(default=0, ge=0)
    tokens_saved: int = Field(default=0, ge=0)
    compression_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    zone_a_tokens: int = Field(default=0, ge=0)
    zone_b_tokens: int = Field(default=0, ge=0)
    zone_c_tokens: int = Field(default=0, ge=0)
    zone_a_sha256: str = ""
    cache_lint_clean: bool = True
    cache_lint_warnings: list[str] = Field(default_factory=list)
    complexity_tier: str = "tier2_coder"
    entropy_score: float = Field(default=0.0, ge=0.0, le=1.0)
    reasoning_effort: str = "medium"
    engines_used: list[str] = Field(default_factory=list)
    index_duration_ms: int = Field(default=0, ge=0)


class CompiledStudioPrompt(FrozenModel):
    """Complete 3-zone cache-stable compiled prompt and interactive context report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt_markdown: str
    zone_a: str
    zone_b: str
    zone_c: str
    files: list[PromptFileCandidate] = Field(default_factory=list)
    blast_radius_files: list[str] = Field(default_factory=list)
    matched_docs: list[str] = Field(default_factory=list)
    economics: PromptEconomics


class SynthesizePromptResult(FrozenModel):
    """Result of 1-call strongest-model Master Prompt synthesis."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    synthesized_prompt: str
    provider: str
    model: str
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    compiled: CompiledStudioPrompt


class StudioVerifyFinding(FrozenModel):
    """Single deterministic finding from optional Prompt Studio verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate: str
    severity: str
    file: str
    line: int | None = None
    rule_id: str
    message: str


class StudioVerifyResult(FrozenModel):
    """Result of optional 0-token security, anti-stub, and lint verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    checked_files: list[str] = Field(default_factory=list)
    tier0_autofix_applied: bool = False
    tier0_modified_files: list[str] = Field(default_factory=list)
    findings: list[StudioVerifyFinding] = Field(default_factory=list)
    fix_prompt_markdown: str | None = None
    raw_log_tokens: int = Field(default=0, ge=0)
    sliced_log_tokens: int = Field(default=0, ge=0)
    reduction_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    tools_run: list[str] = Field(default_factory=list)


def _is_turkish_goal(goal: str) -> bool:
    return bool(_TURKISH_HINT_RE.search(goal))


def _compact_source(text: str) -> str:
    """Normalize line endings and collapse excessive blank runs without altering code semantics."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    trimmed_lines = [line.rstrip() for line in normalized.splitlines()]
    joined = "\n".join(trimmed_lines).strip()
    return _MULTI_BLANK_RE.sub("\n\n", joined)


def _render_smart_skeleton(
    rel_path: str,
    source: str,
    parsers: Mapping[str, tree_sitter.Parser],
) -> str:
    """Render an AST/Tree-sitter interface skeleton or lightweight structural outline."""
    lower = rel_path.lower()
    if lower.endswith((".py", ".pyi")):
        skel = skeletonize_python(source).strip()
        if skel:
            return _compact_source(skel)
    elif lower.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
        lang = "tsx" if lower.endswith((".tsx", ".jsx")) else "typescript"
        skel = skeletonize_ts(source, parsers, language=lang).strip()
        if skel:
            return _compact_source(skel)

    outline_lines = [
        line.rstrip()
        for line in source.replace("\r\n", "\n").splitlines()
        if _OUTLINE_RE.match(line)
    ]
    if outline_lines:
        return "\n".join(outline_lines[:60])
    head_lines = [line.rstrip() for line in source.replace("\r\n", "\n").splitlines()[:35]]
    return _compact_source("\n".join(head_lines))


def _git_dirty_paths(repo_root: Path) -> list[str]:
    """Return sorted repository-relative dirty/untracked source paths if git is present."""
    if not (repo_root / ".git").exists():
        return []
    try:
        res = safe_run(["git", "status", "--porcelain"], cwd=repo_root, timeout_s=10.0)
    except (ExecError, OSError):
        return []
    if res.returncode != 0:
        return []
    dirty: list[str] = []
    for raw in res.stdout.splitlines():
        if len(raw) < 4:
            continue
        rel = raw[3:].strip().strip('"').replace("\\", "/")
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if not rel or rel.startswith(_SKIP_GIT_PREFIXES):
            continue
        if (repo_root / rel).is_file():
            dirty.append(rel)
    return sorted(set(dirty))


def _compute_blast_radius_neighbors(
    target_paths: Sequence[str],
    graph: CodeGraph | None,
) -> list[str]:
    """Return 1-hop reverse callers and importers of target_paths using CodeGraph."""
    if graph is None or not target_paths:
        return []
    target_set = set(target_paths)
    impacted: set[str] = set()

    target_sym_ids: set[str] = set()
    for rel in target_paths:
        for sym in graph.symbols_in_file(rel):
            target_sym_ids.add(sym.id)

    if target_sym_ids:
        for dep_id in graph.dependents(target_sym_ids, depth=1):
            dep_sym = graph.symbols.get(dep_id)
            if dep_sym is not None and dep_sym.file and dep_sym.file not in target_set:
                impacted.add(dep_sym.file)

    import_graph = graph.file_import_graph()
    for importer, imported in import_graph.items():
        if importer not in target_set and (imported & target_set):
            impacted.add(importer)

    return sorted(impacted)


def _read_safe_text(repo_root: Path, rel_path: str) -> str | None:
    try:
        full = resolve_within(rel_path, [repo_root], must_exist=True)
    except (PathEscapeError, NotFoundError):
        return None
    if not full.is_file():
        return None
    try:
        if full.stat().st_size > _MAX_SOURCE_BYTES:
            return None
        return full.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _build_zone_c(options: PromptCompileOptions, *, is_tr: bool) -> str:
    """Build Zone C goal & quality/security directives tailored to prompt mode and language."""
    parts: list[str] = []
    if is_tr:
        mode_headers: dict[PromptMode, str] = {
            "task": (
                "## Gorev ve Uygulama Talimati (Turkce yanitla)\n"
                "Yukaridaki optimize edilmis kod baglamini kullanarak asagidaki istegi eksiksiz, "
                "uretime hazir ve mevcut arayuz sozlesmelerini bozmadan uygula."
            ),
            "architecture": (
                "## Mimari Tasarim ve Uygulama Plani Talebi (Turkce yanitla)\n"
                "Yukaridaki proje topolojisi, modul iskeletleri ve kurallar isiginda kapsamli bir "
                "mimari tasarim, dosya bazli degisiklik plani, arayuz sozlesmeleri, riskler ve "
                "dogrulama adimlari uret."
            ),
            "refactor": (
                "## Guvenli Refactoring Talimati (Turkce yanitla)\n"
                "Yukaridaki etki alani (Blast Radius) ve cagiran (caller) imzalarini koruyarak "
                "davranis degisikligi yaratmadan adim adim temiz refactoring uygula."
            ),
        }
        parts.append(mode_headers[options.mode])
        parts.append(f"### Kullanici Istegi\n{options.goal.strip()}")
        if options.include_anti_stub:
            parts.append(
                "### Kalite ve Anti-Stub Kurallari\n"
                "- Yarim kod, `TODO`, `FIXME`, `pass`, `...` veya `NotImplementedError` birakma.\n"
                "- Mevcut testleri veya tip kontrollerini zayiflatma; yeni davranis icin test ekle.\n"
                "- Mevcut arayuz ve dosya yapisina sadik kal; gereksiz bagimlilik ekleme."
            )
        if options.include_security_checklist:
            parts.append(
                "### Guvenlik ve Dogrulama Kontrol Listesi\n"
                "- Kod veya log icine hicbir API anahtari / gizli bilgi (secret) yazma.\n"
                "- Dosya yolu sinirlarini ve dis cagri zaman asimlarini (timeout) dogrula.\n"
                "- `shell=True` kullanma; linter, typecheck ve test komutlarini dogrula."
            )
    else:
        mode_headers_en: dict[PromptMode, str] = {
            "task": (
                "## Task & Implementation Directive\n"
                "Using the optimized repository context above, implement the request below completely, "
                "production-ready, and without breaking existing interface contracts."
            ),
            "architecture": (
                "## Architecture Blueprint & Master Plan Request\n"
                "Using the repository topology, module skeletons, and active rules above, produce a "
                "comprehensive architectural design, file-level plan, interface contracts, risks, and "
                "verification steps."
            ),
            "refactor": (
                "## Safe Refactoring Directive\n"
                "Preserve external behavior and respect all Blast Radius callers/importers listed above "
                "while executing a clean, incremental refactor."
            ),
        }
        parts.append(mode_headers_en[options.mode])
        parts.append(f"### Goal\n{options.goal.strip()}")
        if options.include_anti_stub:
            parts.append(
                "### Quality & Anti-Stub Rules\n"
                "- Ship complete code: no `TODO`, `FIXME`, `pass`-only bodies, or `NotImplementedError`.\n"
                "- Never weaken tests, linters, or strict types; add deterministic tests for new code.\n"
                "- Respect existing interfaces and avoid unnecessary dependencies."
            )
        if options.include_security_checklist:
            parts.append(
                "### Security & Verification Checklist\n"
                "- Never hardcode or log secrets, tokens, or credentials.\n"
                "- Enforce path containment, explicit UTF-8 encoding, and timeouts on external calls.\n"
                "- Never use `shell=True`; run lint, strict typecheck, and unit tests to verify."
            )
    return "\n\n".join(parts).strip()


def compile_studio_prompt(
    repo_root: Path,
    options: PromptCompileOptions,
    *,
    cache_dir: Path,
    graph: CodeGraph | None = None,
    global_rules_path: Path | None = None,
) -> CompiledStudioPrompt:
    """Compile a 0-token, 3-zone cache-stable, anti-over-pruning prompt for any repository."""
    t0 = time.monotonic()
    resolved_root = repo_root.resolve()
    if not resolved_root.is_dir():
        raise NotFoundError(f"Repository directory not found: {resolved_root}")

    cache_dir.mkdir(parents=True, exist_ok=True)
    engines_used: list[str] = []
    parsers = load_parsers()

    # 1. Zero-token Hybrid RRF retrieval (BM25 + Git Co-Change + Seeded 2-Hop PPR)
    retriever = HybridRetriever(cache_dir / RETRIEVAL_INDEX_DB, resolved_root)
    retriever.sync_delta()
    retrieved = retriever.retrieve(options.goal, top_k=options.max_files, graph=graph)
    engines_used.append("Hybrid RRF (BM25 + Git Co-Change + PPR)")

    # 2. Global PageRank Topology Map (Zone A)
    topo_budget = min(600, max(250, options.token_budget // 16))
    topology = build_topology_repo_map(resolved_root, graph=graph, token_budget=topo_budget)
    if topology.text:
        engines_used.append("PageRank RepoMap")

    # 3. Zone A (Static Cache-Stable Prefix: Topology + Rules + Invariants)
    zone_a_sections: dict[str, str] = {}
    if topology.text:
        zone_a_sections["REPO_MAP"] = topology.text
    if options.include_rules:
        g_rules = read_rules_file(global_rules_path)
        repo_rules = read_rules_file(resolved_root / ".gladron_brain" / "Rules.md")
        merged_rules = merge_global_and_project_rules(g_rules, repo_rules)
        if merged_rules:
            zone_a_sections["ACTIVE_RULES"] = merged_rules
        core_md = _read_safe_text(resolved_root, ".gladron_brain/Core.md")
        if core_md and core_md.strip():
            zone_a_sections["INVARIANTS"] = _compact_source(core_md)[:2_400]

    zone_a_text, zone_a_sha = compile_zone_a(zone_a_sections, strict=False)
    cache_lint = lint_zone_a_prefix(zone_a_text) if zone_a_text else None
    cache_lint_clean = cache_lint.ok if cache_lint is not None else True
    cache_lint_warnings = list(cache_lint.warnings) if cache_lint is not None else []
    if zone_a_text:
        engines_used.append("Zone-A Cache-Stable Prefix")

    # 4. Assemble ranked candidate pool (RRF + Dirty Git + Architecture Top Files + Overrides)
    dirty_set = set(_git_dirty_paths(resolved_root)) if options.include_dirty_git else set()
    candidate_map: dict[str, tuple[float, str, list[str]]] = {}
    for hit in retrieved:
        candidate_map[hit.path] = (hit.rrf_score, "Hybrid RRF", list(hit.matched_symbols))

    if options.mode == "architecture" or not candidate_map:
        for rel, score in topology.ranked_scores[: options.max_files]:
            if rel not in candidate_map:
                candidate_map[rel] = (round(score, 6), "PageRank Hub", [])

    for dpath in sorted(dirty_set):
        if dpath in candidate_map:
            sc, reason, syms = candidate_map[dpath]
            candidate_map[dpath] = (sc + 0.02, f"{reason} + Git Dirty", syms)
        else:
            candidate_map[dpath] = (0.02, "Git Dirty", [])

    for ov_path in sorted(options.file_overrides.keys()):
        norm_ov = ov_path.replace("\\", "/").lstrip("./")
        if norm_ov not in candidate_map and _read_safe_text(resolved_root, norm_ov) is not None:
            candidate_map[norm_ov] = (0.03, "User Selected", [])

    # 5. Blast Radius neighbors from CodeGraph
    primary_seed_paths = [
        p
        for p, _ in sorted(candidate_map.items(), key=lambda kv: (-kv[1][0], kv[0]))[:6]
    ]
    blast_files = _compute_blast_radius_neighbors(primary_seed_paths, graph)
    blast_set = set(blast_files)
    if blast_files:
        engines_used.append("CodeGraph Blast Radius")
        for bpath in blast_files[:6]:
            if bpath not in candidate_map and _read_safe_text(resolved_root, bpath) is not None:
                candidate_map[bpath] = (0.005, "Blast Radius (1-hop)", [])

    ordered_paths = [
        p
        for p, _ in sorted(candidate_map.items(), key=lambda kv: (-kv[1][0], kv[0]))[: options.max_files]
    ]

    # 6. TR/EN Bilingual Documentation & ADR Passage Retrieval
    doc_roots: list[Path] = []
    for sub in ("docs", ".gladron_brain"):
        sub_path = resolved_root / sub
        if sub_path.is_dir():
            doc_roots.append(sub_path)
    doc_passages_text = ""
    matched_docs: list[str] = []
    raw_doc_tokens = 0
    if doc_roots:
        p_retriever = PassageRetriever(cache_dir / PASSAGE_INDEX_DB, doc_roots)
        p_retriever.ensure_fresh_index()
        p_res = p_retriever.retrieve(
            options.goal,
            max_passages=4,
            token_budget=min(1_200, max(400, options.token_budget // 10)),
            auto_reindex_stale=True,
            strip_fillers=True,
            share="balanced",
        )
        if p_res.passages:
            engines_used.append("TR/EN Passage Retriever")
            doc_blocks: list[str] = []
            for p_hit in p_res.passages:
                if p_hit.source_path not in matched_docs:
                    matched_docs.append(p_hit.source_path)
                doc_blocks.append(
                    f"#### `{p_hit.source_path}` — {p_hit.heading} (L{p_hit.start_line}-L{p_hit.end_line})\n"
                    f"{p_hit.text.strip()}"
                )
            doc_passages_text = "\n\n".join(doc_blocks)
            raw_doc_tokens = p_res.estimated_tokens * 2

    # 7. Zone C (Goal + Directives)
    is_tr = _is_turkish_goal(options.goal)
    zone_c_text = _build_zone_c(options, is_tr=is_tr)

    # 8. Budget-Aware Adaptive Tiering for Zone B (Zero Duplicates!)
    zone_a_tokens = estimate_tokens(zone_a_text)
    zone_c_tokens = estimate_tokens(zone_c_text)
    doc_tokens = estimate_tokens(doc_passages_text)
    zone_b_budget = max(1_000, options.token_budget - zone_a_tokens - zone_c_tokens - doc_tokens)
    per_full_file_cap = max(1_200, zone_b_budget // 3)
    full_slot_limit = 2 if options.mode == "architecture" else 4

    full_blocks: list[str] = []
    skeleton_blocks: list[str] = []
    included_full_paths: set[str] = set()
    included_skel_paths: set[str] = set()
    candidates_out: list[PromptFileCandidate] = []
    used_b_tokens = 0
    raw_naive_tokens = raw_doc_tokens + zone_a_tokens + zone_c_tokens
    used_skeleton_engine = False

    norm_overrides = {
        k.replace("\\", "/").lstrip("./"): v for k, v in options.file_overrides.items()
    }

    for idx, rel in enumerate(ordered_paths):
        raw_src = _read_safe_text(resolved_root, rel)
        if raw_src is None:
            continue
        raw_tok = estimate_tokens(raw_src)
        raw_naive_tokens += raw_tok
        score, reason, syms = candidate_map[rel]
        override = norm_overrides.get(rel, "auto")

        if override == "exclude":
            candidates_out.append(
                PromptFileCandidate(
                    path=rel,
                    mode="excluded",
                    reason=reason,
                    rrf_score=score,
                    raw_tokens=raw_tok,
                    included_tokens=0,
                    is_dirty=rel in dirty_set,
                    is_blast_radius=rel in blast_set,
                    symbols=syms,
                )
            )
            continue

        want_full = override == "full" or (
            override == "auto"
            and len(included_full_paths) < full_slot_limit
            and (idx < full_slot_limit or rel in dirty_set)
            and rel not in blast_set
        )

        compact = _compact_source(raw_src)
        compact_tok = estimate_tokens(compact)
        if want_full and compact_tok <= per_full_file_cap and used_b_tokens + compact_tok <= zone_b_budget:
            block = f"### `{rel}` (Full)\n```\n{compact}\n```"
            b_tok = estimate_tokens(block)
            full_blocks.append(block)
            included_full_paths.add(rel)
            used_b_tokens += b_tok
            candidates_out.append(
                PromptFileCandidate(
                    path=rel,
                    mode="full",
                    reason=reason,
                    rrf_score=score,
                    raw_tokens=raw_tok,
                    included_tokens=b_tok,
                    is_dirty=rel in dirty_set,
                    is_blast_radius=rel in blast_set,
                    symbols=syms,
                )
            )
            continue

        skel = _render_smart_skeleton(rel, raw_src, parsers)
        skel_block = f"### `{rel}` (Interface Skeleton)\n```\n{skel}\n```"
        skel_tok = estimate_tokens(skel_block)
        if used_b_tokens + skel_tok <= zone_b_budget:
            skeleton_blocks.append(skel_block)
            included_skel_paths.add(rel)
            used_b_tokens += skel_tok
            used_skeleton_engine = True
            candidates_out.append(
                PromptFileCandidate(
                    path=rel,
                    mode="skeleton",
                    reason=reason,
                    rrf_score=score,
                    raw_tokens=raw_tok,
                    included_tokens=skel_tok,
                    is_dirty=rel in dirty_set,
                    is_blast_radius=rel in blast_set,
                    symbols=syms,
                )
            )
        else:
            candidates_out.append(
                PromptFileCandidate(
                    path=rel,
                    mode="excluded",
                    reason=f"{reason} (budget cap)",
                    rrf_score=score,
                    raw_tokens=raw_tok,
                    included_tokens=0,
                    is_dirty=rel in dirty_set,
                    is_blast_radius=rel in blast_set,
                    symbols=syms,
                )
            )

    if used_skeleton_engine:
        engines_used.append("AST/Tree-sitter Skeletonizer")

    # 9. Anti-Over-Pruning Auto-Expanded Dependencies (local helpers, imported types, 1-hop callers)
    remaining_b_budget = zone_b_budget - used_b_tokens
    anti_over_prune_text = ""
    pack_targets = [(p, None) for p in sorted(included_full_paths)[:3]]
    if pack_targets and remaining_b_budget >= 300:
        pack_report = pack_task_context(
            resolved_root,
            targets=pack_targets,
            graph=graph,
            token_budget=min(2_400, remaining_b_budget),
            parsers=parsers,
        )
        dedup_slices = [
            slc.content
            for slc in pack_report.included_slices
            if slc.kind != "target_symbol" and slc.file not in included_full_paths
        ]
        if dedup_slices:
            anti_over_prune_text = "\n\n".join(dedup_slices)
            engines_used.append("Anti-Over-Pruning Context Packer")

    # Assemble Zone B
    zone_b_parts: list[str] = []
    if full_blocks:
        zone_b_parts.append("## Primary Target Files\n\n" + "\n\n".join(full_blocks))
    if skeleton_blocks:
        zone_b_parts.append(
            "## Neighbor & Architecture Skeletons (Signatures Only)\n\n"
            + "\n\n".join(skeleton_blocks)
        )
    if anti_over_prune_text:
        zone_b_parts.append(
            "## Auto-Expanded Types, Helpers & 1-Hop Callers\n\n" + anti_over_prune_text
        )
    if blast_files:
        blast_lines = "\n".join(f"- `{bf}`" for bf in blast_files[:12])
        zone_b_parts.append(f"## Blast Radius (Impacted Files)\n{blast_lines}")
    if doc_passages_text:
        zone_b_parts.append(
            "## Relevant Docs & ADRs\n\n"
            + fence_untrusted("project-docs", doc_passages_text, max_chars=8_000)
        )

    zone_b_text = "\n\n".join(zone_b_parts).strip()

    # Combine 3 Zones & redact secrets
    assembled = "\n\n---\n\n".join(p for p in (zone_a_text, zone_b_text, zone_c_text) if p)
    redacted_prompt = get_redactor().redact(assembled)
    redacted_a = get_redactor().redact(zone_a_text)
    redacted_b = get_redactor().redact(zone_b_text)
    redacted_c = get_redactor().redact(zone_c_text)

    compiled_tokens = estimate_tokens(redacted_prompt)
    effective_raw = max(raw_naive_tokens, compiled_tokens)
    tokens_saved = max(0, effective_raw - compiled_tokens)
    compression_pct = round((tokens_saved / effective_raw) * 100.0, 1) if effective_raw > 0 else 0.0

    selected_paths = [c.path for c in candidates_out if c.mode != "excluded"]
    gear = select_execution_gear(prompt=options.goal, target_files=selected_paths)
    engines_used.append("Zero-Token Complexity Scorer")
    dur_ms = int((time.monotonic() - t0) * 1000)

    return CompiledStudioPrompt(
        prompt_markdown=redacted_prompt,
        zone_a=redacted_a,
        zone_b=redacted_b,
        zone_c=redacted_c,
        files=candidates_out,
        blast_radius_files=blast_files,
        matched_docs=matched_docs,
        economics=PromptEconomics(
            raw_naive_tokens=effective_raw,
            compiled_tokens=compiled_tokens,
            tokens_saved=tokens_saved,
            compression_pct=compression_pct,
            zone_a_tokens=estimate_tokens(redacted_a),
            zone_b_tokens=estimate_tokens(redacted_b),
            zone_c_tokens=estimate_tokens(redacted_c),
            zone_a_sha256=zone_a_sha,
            cache_lint_clean=cache_lint_clean,
            cache_lint_warnings=cache_lint_warnings,
            complexity_tier=gear.active_tier,
            entropy_score=gear.entropy_score,
            reasoning_effort=gear.reasoning_effort,
            engines_used=engines_used,
            index_duration_ms=dur_ms,
        ),
    )


async def synthesize_master_prompt(
    *,
    project_id: str,
    repo_root: Path,
    options: PromptCompileOptions,
    cache_dir: Path,
    llm_router: LLMRouter,
    llm_providers: Mapping[str, ProviderClient] | None = None,
    graph: CodeGraph | None = None,
    global_rules_path: Path | None = None,
    provider: str | None = None,
    model: str | None = None,
) -> SynthesizePromptResult:
    """Compile 0-token context and make 1 single call to synthesize a Master Prompt."""
    compiled = await asyncio.to_thread(
        compile_studio_prompt,
        repo_root,
        options,
        cache_dir=cache_dir,
        graph=graph,
        global_rules_path=global_rules_path,
    )
    _ = _is_turkish_goal(options.goal)
    system_msg = (
        "You are a principal software architect and prompt engineer. "
        "The user's goal may be written in Turkish or English; always write the final MASTER PROMPT "
        "in crisp, unambiguous technical English ready to paste directly into a coding model. "
        "Using the compressed repository context and user goal below, synthesize a single, "
        "self-contained, copy-paste-ready MASTER PROMPT for a frontier coding model. "
        "Include exact file paths, interface contracts, ordered implementation steps, edge cases, "
        "and verification commands. Output only the ready-to-paste Master Prompt with no chatter."
    )

    messages = [
        LLMMessage(role="system", content=system_msg),
        LLMMessage(role="user", content=compiled.prompt_markdown),
    ]

    norm_provider = (provider or "").strip()
    norm_model = (model or "").strip()
    if norm_provider == "antigravity":
        norm_provider = "antigravity_cli"

    if norm_provider and norm_model and llm_providers and norm_provider in llm_providers:
        client = llm_providers[norm_provider]
        req = CompletionRequest(
            model=norm_model,
            messages=messages,
            max_tokens=4_096,
            timeout_s=120.0,
            cwd=repo_root,
            execution_mode="plan",
        )
        resp = await client.complete(req)
        used_provider = norm_provider
        used_model = resp.model or norm_model
    else:
        try:
            resp = await llm_router.complete(
                project_id,
                "inception",
                messages,
                max_tokens=4_096,
                timeout_s=120.0,
                cwd=repo_root,
                execution_mode="plan",
            )
        except ConfigError:
            resp = await llm_router.complete(
                project_id,
                "chat",
                messages,
                max_tokens=4_096,
                timeout_s=120.0,
                cwd=repo_root,
                execution_mode="plan",
            )
        used_provider = resp.provider
        used_model = resp.model

    synthesized = get_redactor().redact(resp.text.strip())
    return SynthesizePromptResult(
        synthesized_prompt=synthesized,
        provider=used_provider,
        model=used_model,
        tokens_in=resp.usage.tokens_in,
        tokens_out=resp.usage.tokens_out,
        compiled=compiled,
    )


async def verify_studio_workspace(
    repo_root: Path,
    *,
    files: Sequence[str] = (),
    run_autofix: bool = False,
    include_security_scan: bool = True,
) -> StudioVerifyResult:
    """Run optional 0-token anti-stub, secret scan, reward-hacking, and lint verification."""
    resolved_root = await asyncio.to_thread(repo_root.resolve)
    if not await asyncio.to_thread(resolved_root.is_dir):
        raise NotFoundError(f"Repository directory not found: {resolved_root}")

    if files:
        checked = await asyncio.to_thread(
            lambda: sorted(
                {
                    f.replace("\\", "/").lstrip("./")
                    for f in files
                    if (resolved_root / f).is_file()
                }
            )
        )
    else:
        checked = await asyncio.to_thread(_git_dirty_paths, resolved_root)

    tools_run: list[str] = []
    tier0_applied = False
    tier0_modified: list[str] = []
    if run_autofix and checked:
        t0_res = await run_tier0_autofix(resolved_root, checked)
        tier0_applied = t0_res.applied
        tier0_modified = list(t0_res.files_modified)
        tools_run.extend(t0_res.tools_run)

    findings: list[StudioVerifyFinding] = []
    raw_logs: list[str] = []

    # 1. Completeness & body check (0 tokens)
    if checked:
        tools_run.append("anti_stub")
        file_sources = await asyncio.to_thread(
            lambda: {
                rel: text
                for rel in checked
                if (text := _read_safe_text(resolved_root, rel)) is not None
            }
        )
        stub_findings = await asyncio.to_thread(stub_check_files, file_sources)
        for sf in stub_findings:
            findings.append(
                StudioVerifyFinding(
                    gate="anti_stub",
                    severity=sf.severity.value,
                    file=sf.file or "",
                    line=sf.line,
                    rule_id=sf.rule_id,
                    message=sf.message,
                )
            )
            raw_logs.append(f"{sf.file}:{sf.line or 1}: error: [{sf.rule_id}] {sf.message}")

    # 2. Git diff secret scan + anti-reward-hacking (0 tokens)
    unified_diff = ""
    if (resolved_root / ".git").exists():
        try:
            diff_res = await safe_run_async(["git", "diff", "HEAD"], cwd=resolved_root, timeout_s=15.0)
            if diff_res.returncode == 0:
                unified_diff = diff_res.stdout
        except (ExecError, OSError):
            unified_diff = ""

    if unified_diff and include_security_scan:
        tools_run.append("secret_scan")
        sec = scan_diff_secrets(unified_diff, changed_files=checked)
        for item in sec.hard_findings:
            findings.append(
                StudioVerifyFinding(
                    gate="security_secrets",
                    severity="CRITICAL",
                    file=item.file,
                    line=item.line_number,
                    rule_id=item.rule,
                    message=item.detail,
                )
            )
            raw_logs.append(f"{item.file}:{item.line_number}: error: [{item.rule}] {item.detail}")

        tools_run.append("anti_reward_hacking")
        for tamper in detect_reward_hacking(unified_diff, checked):
            findings.append(
                StudioVerifyFinding(
                    gate="anti_reward_hacking",
                    severity="HIGH",
                    file=tamper.file,
                    line=None,
                    rule_id=tamper.code,
                    message=tamper.detail,
                )
            )
            raw_logs.append(f"{tamper.file}:1: error: [{tamper.code}] {tamper.detail}")

    # 3. Optional ruff check on changed Python files
    py_files = [f for f in checked if f.endswith(".py")]
    ruff_bin = shutil.which("ruff")
    if py_files and ruff_bin is not None:
        tools_run.append("ruff")
        ruff_res = await safe_run_async(
            [ruff_bin, "check", "--output-format", "concise", *py_files],
            cwd=resolved_root,
            timeout_s=20.0,
        )
        if ruff_res.returncode != 0 and ruff_res.stdout.strip():
            raw_logs.append(ruff_res.stdout.strip())
            findings.extend(
                StudioVerifyFinding(
                    gate="ruff",
                    severity="MEDIUM",
                    file=line.split(":", 1)[0],
                    line=None,
                    rule_id="RUFF",
                    message=line.strip(),
                )
                for line in ruff_res.stdout.splitlines()[:25]
                if ": " in line
            )

    passed = len(findings) == 0
    combined_raw = "\n".join(raw_logs).strip()
    if not passed and combined_raw:
        sliced = slice_verification_log(
            combined_raw,
            repo_root=resolved_root,
            tool="auto",
            max_tokens=800,
        )
        bullet_lines = "\n".join(
            f"- `[{f.gate}] {f.file}:{f.line or 1}` ({f.rule_id}): {f.message}"
            for f in findings[:20]
        )
        fix_prompt = get_redactor().redact(
            "## Surgical Fix Prompt (0-Token Verification Findings)\n\n"
            "Fix ONLY the verified issues below without weakening tests, types, or security checks:\n\n"
            f"{bullet_lines}\n\n"
            f"### Sliced Diagnostics\n```\n{sliced.rendered}\n```"
        )
        return StudioVerifyResult(
            passed=False,
            checked_files=checked,
            tier0_autofix_applied=tier0_applied,
            tier0_modified_files=tier0_modified,
            findings=findings,
            fix_prompt_markdown=fix_prompt,
            raw_log_tokens=sliced.raw_tokens,
            sliced_log_tokens=sliced.sliced_tokens,
            reduction_pct=max(0.0, min(100.0, sliced.reduction_pct)),
            tools_run=tools_run,
        )

    return StudioVerifyResult(
        passed=passed,
        checked_files=checked,
        tier0_autofix_applied=tier0_applied,
        tier0_modified_files=tier0_modified,
        findings=findings,
        fix_prompt_markdown=None,
        raw_log_tokens=0,
        sliced_log_tokens=0,
        reduction_pct=0.0,
        tools_run=tools_run,
    )
