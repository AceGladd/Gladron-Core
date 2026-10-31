"""Code map pointer text and context builder section provider."""

from __future__ import annotations

from typing import Final

from app.codemap.service import CodeMapService
from app.core.types import Section
from app.memory.context_builder import ContextRequest, ContextSectionProvider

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
