"""Code map pointer text and context builder section provider."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

from app.codemap.repomap import build_focus_repo_map, build_repo_map
from app.codemap.service import CodeMapService
from app.core.types import Section
from app.memory.brain_store import BrainStore
from app.memory.context_builder import ContextRequest, ContextSectionProvider

ANTI_EXPLORATION_DIRECTIVE: Final[str] = (
    "Use the provided RepoMap, Interface Skeleton, and `graphify-out/` code map "
    "instead of scanning unrelated files."
)

POINTER_TEXT: Final[str] = (
    "A code map of this repository exists. It is read-only context produced by the Brain; "
    "never edit, commit or regenerate it, and never run graphify install or hook commands.\n"
    'Before reading or grepping many files, ask the map: use the MCP tools gladron_map_query("<question>"), '
    'gladron_map_path("<A>", "<B>") and gladron_map_explain("<symbol>"); if the CLI is available you may run '
    'graphify query "<question>", graphify path "<A>" "<B>", '
    'graphify explain "<symbol>" from the repository root.\n'
    "Edges tagged INFERRED are hints, not facts; confirm them in the source before relying on them.\n"
    "If the map is missing or stale, say so in your handoff and continue with normal search."
)

MIRROR_TEXT: Final[str] = POINTER_TEXT


class CodeMapPointerProvider(ContextSectionProvider):
    """Context section provider supplying code map instructions and freshness status."""

    name: str = "CODE_MAP"
    priority: int = 60
    truncatable: bool = True

    def __init__(self, service: CodeMapService, *, priority: int = 60) -> None:
        self._service = service
        self.name = "CODE_MAP"
        self.priority = priority
        self.truncatable = True

    def render(self, request: ContextRequest) -> Section | None:
        """Render CODE_MAP section for the requested project."""
        stat = self._service.status(request.project_id)
        commit = stat.get("commit")
        if not commit:
            return Section(
                name=self.name,
                priority=self.priority,
                text="No code map is available for this repository; use normal search.",
                truncatable=self.truncatable,
            )

        provider = str(stat.get("provider") or "unknown")
        version = stat.get("version")
        prov_ver = f"{provider} {version}" if version is not None else provider
        first8 = str(commit)[:8]
        raw_nodes = stat.get("node_count", 0)
        raw_edges = stat.get("edge_count", 0)
        nodes = int(raw_nodes) if isinstance(raw_nodes, (int, str)) else 0
        edges = int(raw_edges) if isinstance(raw_edges, (int, str)) else 0
        degraded = bool(stat.get("degraded", False))

        status_line = (
            f"Map: {prov_ver}, commit {first8}, {nodes} nodes / {edges} edges, degraded={degraded}"
        )
        return Section(
            name=self.name,
            priority=self.priority,
            text=f"{POINTER_TEXT}\n{status_line}",
            truncatable=self.truncatable,
        )


class RepoMapSectionProvider(ContextSectionProvider):
    """Context section provider injecting PageRank RepoMap and anti-exploration guardrail."""

    name: str = "REPO_MAP"
    priority: int = 55
    truncatable: bool = True

    def __init__(
        self,
        *,
        brain_for: Callable[[str], BrainStore],
        repo_root_for: Callable[[str], Path | None] | None = None,
        token_budget: int = 1_800,
        priority: int = 55,
    ) -> None:
        self._brain_for = brain_for
        self._repo_root_for = repo_root_for
        self._token_budget = max(300, token_budget)
        self.name = "REPO_MAP"
        self.priority = priority
        self.truncatable = True

    def render(self, request: ContextRequest) -> Section | None:
        """Render REPO_MAP section from cached Brain REPO_MAP.md or live PageRank builder."""
        brain = self._brain_for(request.project_id)
        repo_map_text = ""
        if brain.exists("REPO_MAP.md"):
            repo_map_text = brain.read_text("REPO_MAP.md").strip()

        repo_root = (
            self._repo_root_for(request.project_id) if self._repo_root_for is not None else None
        )
        if not repo_map_text and repo_root is not None and repo_root.is_dir():
            built = build_repo_map(repo_root, token_budget=self._token_budget)
            repo_map_text = built.text.strip()
            if repo_map_text:
                brain.write_text("REPO_MAP.md", repo_map_text + "\n")

        focus_block = ""
        allowed = tuple(getattr(request, "allowed_paths", ()) or ())
        if allowed and repo_root is not None and repo_root.is_dir():
            focus = build_focus_repo_map(
                repo_root,
                focus_files=list(allowed[:8]),
                token_budget=min(700, self._token_budget // 2),
            )
            if focus.text.strip():
                focus_block = f"\n\n### Focused Module Map\n{focus.text.strip()}"

        if not repo_map_text and not focus_block:
            return Section(
                name=self.name,
                priority=self.priority,
                text=ANTI_EXPLORATION_DIRECTIVE,
                truncatable=self.truncatable,
            )

        body = f"{ANTI_EXPLORATION_DIRECTIVE}\n\n{repo_map_text}{focus_block}".strip()
        return Section(
            name=self.name,
            priority=self.priority,
            text=body,
            truncatable=self.truncatable,
        )
