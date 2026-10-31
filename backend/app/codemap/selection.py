"""Interface skeleton selector, multi-language renderer, and context section provider."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import tree_sitter
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.builtin_ts import load_parsers
from app.codemap.freshness import MapManager
from app.codemap.provider import CodeGraph
from app.codemap.skeleton import skeletonize_python
from app.codemap.skeleton_ts import skeletonize_ts
from app.core.enums import ModuleStatus
from app.core.types import Section
from app.db.models_core import Module, ModuleDependency, ModuleFile
from app.memory.context_builder import PRIORITY, ContextRequest, estimate_tokens

_MAX_FILE_BYTES: Final[int] = 300_000
_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b")


@dataclass(frozen=True, slots=True)
class SkeletonSelection:
    """Selected files for interface skeleton rendering with provenance reasons."""

    files: tuple[str, ...]
    reasons: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class SkeletonRender:
    """Rendered skeleton text and token measurement statistics."""

    text: str
    tokens: int
    source_tokens: int
    files: tuple[str, ...]
    dropped: tuple[str, ...]


def select_relevant(
    *,
    graph: CodeGraph,
    completed_files: Collection[str],
    target_names: Collection[str],
    depends_on_files: Collection[str],
    max_files: int = 12,
) -> SkeletonSelection:
    """Select up to max_files candidate files for interface skeleton rendering ranked by relevance."""
    completed_set = set(completed_files)
    graph_files_set = set(graph.files())
    eligible_set = completed_set | graph_files_set

    ranked: dict[str, tuple[int, str]] = {}

    # Rank 1: files owned by completed dependency modules
    for f in depends_on_files:
        if f in eligible_set and f not in ranked:
            ranked[f] = (1, "dependency module")

    # Rank 2: files defining target symbols
    target_files: set[str] = set()
    for name in sorted(set(target_names)):
        for sym in graph.find(name):
            target_files.add(sym.file)
            if sym.file in eligible_set and sym.file not in ranked:
                ranked[sym.file] = (2, f"defines {name}")

    # Rank 3: direct neighbors (files imported by target or files that import target)
    import_map = graph.file_import_graph()
    for tf in sorted(target_files):
        for imported_file in sorted(import_map.get(tf, ())):
            if imported_file in eligible_set and imported_file not in ranked:
                ranked[imported_file] = (3, "imported by target")

    for importer, imports in sorted(import_map.items()):
        for tf in target_files:
            if tf in imports and importer in eligible_set and importer not in ranked:
                ranked[importer] = (3, "imports target")

    sorted_candidates = sorted(ranked.keys(), key=lambda f: (ranked[f][0], f))
    selected = sorted_candidates[:max_files]
    reasons_map = {f: ranked[f][1] for f in selected}

    return SkeletonSelection(files=tuple(selected), reasons=reasons_map)


def render_skeleton(
    *,
    repo: Path,
    selection: SkeletonSelection,
    budget_tokens: int,
    parsers: Mapping[str, tree_sitter.Parser] | None = None,
) -> SkeletonRender:
    """Render signature skeletons for selected files respecting budget tokens."""
    rendered_blocks: list[str] = []
    rendered_files: list[str] = []
    dropped_files: list[str] = []
    total_source_tokens = 0

    parsers_map = parsers if parsers is not None else load_parsers()

    for idx, file in enumerate(selection.files):
        path = repo / file
        if not path.is_file():
            dropped_files.append(file)
            continue

        try:
            if path.stat().st_size > _MAX_FILE_BYTES:
                dropped_files.append(file)
                continue
            raw_source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            dropped_files.append(file)
            continue

        if file.endswith(".py"):
            skel = skeletonize_python(raw_source)
        elif file.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
            lang = "typescript" if file.endswith((".ts", ".tsx")) else "javascript"
            skel = skeletonize_ts(raw_source, parsers_map, language=lang)
        else:
            dropped_files.append(file)
            continue

        block = f"### {file}\n{skel.strip()}"
        candidate_text = "\n\n".join([*rendered_blocks, block]) if rendered_blocks else block
        candidate_tokens = estimate_tokens(candidate_text)

        if candidate_tokens > budget_tokens:
            # Adding this file exceeds the budget; drop this and all remaining files
            dropped_files.extend(selection.files[idx:])
            break

        rendered_blocks.append(block)
        rendered_files.append(file)
        total_source_tokens += estimate_tokens(raw_source)

    final_text = "\n\n".join(rendered_blocks)
    final_tokens = estimate_tokens(final_text)

    return SkeletonRender(
        text=final_text,
        tokens=final_tokens,
        source_tokens=total_source_tokens,
        files=tuple(rendered_files),
        dropped=tuple(dropped_files),
    )


class InterfaceSkeletonProvider:
    """Context section provider for dynamic interface skeleton compilation."""

    name: Final[str] = "INTERFACE_SKELETON"
    priority: Final[int] = PRIORITY["INTERFACE_SKELETON"]

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        map_manager: MapManager,
        repo_resolver: Callable[[str], Path],
        parsers: Mapping[str, tree_sitter.Parser] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._map_manager = map_manager
        self._repo_resolver = repo_resolver
        self._parsers = parsers

    def render(self, request: ContextRequest) -> Section | None:
        """Render interface skeleton section for context request or None if unavailable."""
        if request.module_id is None:
            return None

        state = self._map_manager.latest_ok(request.project_id)
        graph = (
            self._map_manager.load_graph(request.project_id, state.commit_sha)
            if state is not None
            else None
        )

        if state is None or graph is None:
            if request.extras.get("explain_missing") is True:
                return Section(
                    name=self.name,
                    priority=self.priority,
                    text="skeleton unavailable: no map",
                    truncatable=True,
                )
            return None

        with self._session_factory() as session:
            module = session.get(Module, request.module_id)
            if module is None:
                return None

            dep_module_ids = session.scalars(
                select(ModuleDependency.depends_on_module_id)
                .where(ModuleDependency.module_id == request.module_id)
            ).all()

            dep_files: list[str] = []
            if dep_module_ids:
                dep_files = list(
                    session.scalars(
                        select(ModuleFile.path).where(ModuleFile.module_id.in_(dep_module_ids))
                    ).all()
                )

            completed_files = list(
                session.scalars(
                    select(ModuleFile.path)
                    .join(Module, Module.id == ModuleFile.module_id)
                    .where(
                        Module.project_id == request.project_id,
                        Module.status == ModuleStatus.PASSED,
                    )
                ).all()
            )

        full_desc = f"{module.description} " + " ".join(str(ac) for ac in module.acceptance_criteria)
        found_tokens = _IDENTIFIER_RE.findall(full_desc)
        target_names = [tok for tok in sorted(set(found_tokens)) if bool(graph.find(tok))]

        budget = min(request.budget_tokens // 4, 6000)
        repo = self._repo_resolver(request.project_id)

        selection = select_relevant(
            graph=graph,
            completed_files=completed_files,
            target_names=target_names,
            depends_on_files=dep_files,
        )

        rendered = render_skeleton(
            repo=repo,
            selection=selection,
            budget_tokens=budget,
            parsers=self._parsers,
        )

        if not rendered.text:
            return None

        summary_line = (
            f"(skeleton: {len(rendered.files)} files, "
            f"{rendered.tokens} tokens from {rendered.source_tokens} source tokens)"
        )
        full_text = f"{rendered.text}\n\n{summary_line}"

        return Section(
            name=self.name,
            priority=self.priority,
            text=full_text,
            truncatable=True,
        )
