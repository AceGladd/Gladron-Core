"""Code graph domain models, in-memory graph representation, and provider protocol."""

from __future__ import annotations

from collections import deque
from collections.abc import Collection, Iterable
from enum import StrEnum
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from pydantic import Field

from app.core.errors import ValidationFailure
from app.core.types import FrozenModel, ProbeResult


class SymbolKind(StrEnum):
    """Categorical classification of source code symbols."""

    FILE = "FILE"
    MODULE = "MODULE"
    CLASS = "CLASS"
    FUNCTION = "FUNCTION"
    METHOD = "METHOD"
    INTERFACE = "INTERFACE"
    TYPE = "TYPE"
    VARIABLE = "VARIABLE"
    OTHER = "OTHER"


class EdgeKind(StrEnum):
    """Types of semantic relationships between symbols."""

    IMPORTS = "IMPORTS"
    CALLS = "CALLS"
    INHERITS = "INHERITS"
    IMPLEMENTS = "IMPLEMENTS"
    REFERENCES = "REFERENCES"
    CONTAINS = "CONTAINS"
    OTHER = "OTHER"


class Confidence(StrEnum):
    """Extraction and resolution certainty level for graph edges."""

    EXTRACTED = "EXTRACTED"
    INFERRED = "INFERRED"
    HEURISTIC = "HEURISTIC"


class Symbol(FrozenModel):
    """A semantic entity in the codebase."""

    id: str
    name: str
    qualified_name: str | None = None
    kind: SymbolKind
    file: str
    line_start: int | None = None
    line_end: int | None = None
    language: str | None = None

    def model_post_init(self, __context: Any) -> None:
        """Validate repo-relative POSIX file path constraints."""
        if not self.file:
            raise ValidationFailure("file path cannot be empty")
        if "\\" in self.file:
            raise ValidationFailure(f"file path must be POSIX: {self.file!r}")
        if ":" in self.file:
            raise ValidationFailure(f"drive letter or colon is forbidden in file path: {self.file!r}")
        if self.file.startswith("/"):
            raise ValidationFailure(f"file path must be repo-relative, not absolute: {self.file!r}")
        segments = self.file.split("/")
        if any(s == ".." for s in segments):
            raise ValidationFailure(f"relative traversal '..' forbidden in file path: {self.file!r}")


class Edge(FrozenModel):
    """A directed dependency edge connecting two symbols."""

    source: str
    target: str
    kind: EdgeKind
    confidence: Confidence
    provenance: str


class GraphSummary(FrozenModel):
    """Metadata summary of a built or loaded code graph."""

    provider: str
    provider_version: str | None = None
    schema_version: str | None = None
    commit: str | None = None
    node_count: int
    edge_count: int
    languages: list[str] = Field(default_factory=list)
    degraded: bool
    notes: list[str] = Field(default_factory=list)


class QueryResult(FrozenModel):
    """Result of an ad-hoc semantic query against a code graph."""

    ok: bool
    text: str
    exit_code: int | None = None
    truncated: bool


class CodeGraph:
    """In-memory representation of repository symbol graph and dependency edges."""

    def __init__(
        self,
        symbols: Iterable[Symbol],
        edges: Iterable[Edge],
        *,
        notes: Iterable[str] = (),
    ) -> None:
        self.symbols: dict[str, Symbol] = {s.id: s for s in symbols}
        self.notes: list[str] = list(notes)

        seen_edges: set[Edge] = set()
        valid_edges: list[Edge] = []
        dropped_count = 0

        for edge in edges:
            if edge in seen_edges:
                continue
            seen_edges.add(edge)
            if edge.source not in self.symbols or edge.target not in self.symbols:
                dropped_count += 1
                continue
            valid_edges.append(edge)

        self.edges: tuple[Edge, ...] = tuple(valid_edges)
        self.dropped_edges: int = dropped_count

        self._outgoing: dict[str, list[Edge]] = {}
        self._incoming: dict[str, list[Edge]] = {}
        for edge in self.edges:
            self._outgoing.setdefault(edge.source, []).append(edge)
            self._incoming.setdefault(edge.target, []).append(edge)

    def symbols_in_file(self, file: str) -> list[Symbol]:
        """Return symbols declared within file, sorted by line start and end."""
        syms = [s for s in self.symbols.values() if s.file == file]
        return sorted(
            syms,
            key=lambda s: (
                s.line_start if s.line_start is not None else 0,
                s.line_end if s.line_end is not None else 0,
                s.name,
            ),
        )

    def files(self) -> frozenset[str]:
        """Return all unique repository-relative file paths present in symbol graph."""
        return frozenset(s.file for s in self.symbols.values())

    def outgoing(
        self,
        symbol_id: str,
        kinds: Collection[EdgeKind] | None = None,
    ) -> list[Edge]:
        """Return list of outgoing edges from symbol_id, optionally filtered by edge kind."""
        edges = self._outgoing.get(symbol_id, [])
        if kinds is None:
            return list(edges)
        kind_set = set(kinds)
        return [e for e in edges if e.kind in kind_set]

    def incoming(
        self,
        symbol_id: str,
        kinds: Collection[EdgeKind] | None = None,
    ) -> list[Edge]:
        """Return list of incoming edges to symbol_id, optionally filtered by edge kind."""
        edges = self._incoming.get(symbol_id, [])
        if kinds is None:
            return list(edges)
        kind_set = set(kinds)
        return [e for e in edges if e.kind in kind_set]

    def file_import_graph(self) -> dict[str, frozenset[str]]:
        """Compute file-level import dependency mapping."""
        res: dict[str, set[str]] = {f: set() for f in self.files()}
        for edge in self.edges:
            if edge.kind == EdgeKind.IMPORTS:
                src_sym = self.symbols.get(edge.source)
                tgt_sym = self.symbols.get(edge.target)
                if src_sym is not None and tgt_sym is not None and src_sym.file != tgt_sym.file:
                    res.setdefault(src_sym.file, set()).add(tgt_sym.file)
        return {f: frozenset(imports) for f, imports in res.items()}

    def dependents(
        self,
        symbol_ids: Collection[str],
        depth: int,
        *,
        kinds: Collection[EdgeKind] | None = None,
    ) -> dict[str, int]:
        """Compute reverse closure of dependent symbols up to specified depth via BFS."""
        if not isinstance(depth, int) or depth < 0 or depth > 10:
            raise ValidationFailure(f"depth must be between 0 and 10, got {depth}")

        start_set = set(symbol_ids)
        distances: dict[str, int] = {}
        visited: set[str] = set(start_set)
        queue: deque[tuple[str, int]] = deque((sid, 0) for sid in start_set if sid in self.symbols)

        while queue:
            curr_id, dist = queue.popleft()
            if dist >= depth:
                continue
            next_dist = dist + 1
            for edge in self.incoming(curr_id, kinds=kinds):
                dep_id = edge.source
                if dep_id not in visited:
                    visited.add(dep_id)
                    distances[dep_id] = next_dist
                    queue.append((dep_id, next_dist))

        return distances

    def find(self, name: str) -> list[Symbol]:
        """Find symbols matching name exactly or by qualified-name suffix, sorted by file/line."""
        matches: list[Symbol] = []
        for s in self.symbols.values():
            is_match = s.name == name or (
                s.qualified_name is not None
                and (
                    s.qualified_name == name
                    or s.qualified_name.endswith("." + name)
                    or s.qualified_name.endswith("::" + name)
                )
            )
            if is_match:
                matches.append(s)

        return sorted(
            matches,
            key=lambda s: (
                s.file,
                s.line_start if s.line_start is not None else 0,
                s.name,
            ),
        )

    def low_confidence_share(self) -> float:
        """Return proportion of edges whose confidence is not EXTRACTED (0.0 to 1.0)."""
        if not self.edges:
            return 0.0
        low_conf_count = sum(1 for e in self.edges if e.confidence != Confidence.EXTRACTED)
        return float(low_conf_count / len(self.edges))


class ProbeResultTuple(NamedTuple):
    """Named tuple representing probe outcome, compatible with both tuples and objects with .ok."""

    ok: bool
    detail: str


class CodeGraphProvider(Protocol):
    """Protocol implemented by code graph indexers and providers."""

    name: str

    def probe(self) -> ProbeResult | ProbeResultTuple: ...

    def build(
        self,
        repo: Path,
        out_dir: Path,
        *,
        commit: str | None,
    ) -> GraphSummary: ...

    def update(
        self,
        repo: Path,
        out_dir: Path,
        *,
        commit: str | None,
    ) -> GraphSummary: ...

    def load(self, out_dir: Path) -> CodeGraph: ...

    def query(
        self,
        out_dir: Path,
        question: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult: ...

    def path(
        self,
        out_dir: Path,
        source: str,
        target: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult: ...

    def explain(
        self,
        out_dir: Path,
        symbol: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult: ...
