"""Code map service: query orchestration, redaction, rate limiting, and status."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from app.codemap.freshness import MapManager, trusted_map_dir
from app.codemap.provider import QueryResult
from app.codemap.registry import ProviderRegistry
from app.core.auth import RateLimiter
from app.core.config import DataDirs
from app.core.errors import ValidationFailure
from app.core.redactor import get_redactor

_MAX_INPUT_LEN: Final[int] = 500
TRUNCATION_SUFFIX: Final[str] = "\n[...truncated...]"


def _validate_str(name: str, value: str) -> None:
    """Validate string input is non-empty, within max length, and free of NUL characters."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > _MAX_INPUT_LEN
        or "\x00" in value
    ):
        msg = (
            f"{name} must be a non-empty string of at most {_MAX_INPUT_LEN} "
            "characters and contain no NUL bytes"
        )
        raise ValidationFailure(msg)


class CodeMapService:
    """Service facade for semantic code map operations, rate limiting, and output redaction."""

    def __init__(
        self,
        *,
        map_manager: MapManager,
        registry: ProviderRegistry,
        limiter: RateLimiter,
        max_output_chars: int = 8000,
    ) -> None:
        if max_output_chars <= 0:
            raise ValidationFailure("max_output_chars must be positive")
        self._map_manager = map_manager
        self._registry = registry
        self._limiter = limiter
        self._max_output_chars = max_output_chars

    def _resolve_trusted_dir(self, project_id: str, commit_sha: str) -> Path:
        """Resolve trusted directory path from map manager configuration."""
        dirs = getattr(self._map_manager, "dirs", getattr(self._map_manager, "_dirs", None))
        if isinstance(dirs, DataDirs):
            return trusted_map_dir(dirs, project_id, commit_sha)
        trusted_attr = getattr(self._map_manager, "trusted_dir", None)
        if trusted_attr is not None:
            return Path(str(trusted_attr))
        return Path(f"projects/{project_id}/codemap/{commit_sha}")

    def _format_result(self, res: QueryResult) -> QueryResult:
        """Redact secrets and cap output text at max_output_chars."""
        clean_text = get_redactor().redact(res.text)
        truncated = res.truncated
        if len(clean_text) > self._max_output_chars:
            clean_text = clean_text[: self._max_output_chars] + TRUNCATION_SUFFIX
            truncated = True
        return QueryResult(
            ok=res.ok,
            text=clean_text,
            exit_code=res.exit_code,
            truncated=truncated,
        )

    def query(self, project_id: str, question: str) -> QueryResult:
        """Query code map with semantic question using the trusted map and registered provider."""
        _validate_str("project_id", project_id)
        _validate_str("question", question)

        if not self._limiter.allow(f"map:{project_id}"):
            return QueryResult(
                ok=False,
                text="rate limited; retry later",
                exit_code=None,
                truncated=False,
            )

        state = self._map_manager.latest_ok(project_id)
        if state is None:
            return QueryResult(
                ok=False,
                text="no code map available; use normal search",
                exit_code=None,
                truncated=False,
            )

        trusted_dir = self._resolve_trusted_dir(project_id, state.commit_sha)
        try:
            provider = self._registry.get(state.provider)
            res = provider.query(trusted_dir, question)
        except Exception as exc:
            return QueryResult(
                ok=False,
                text=exc.__class__.__name__,
                exit_code=None,
                truncated=False,
            )

        return self._format_result(res)

    def path(self, project_id: str, source: str, target: str) -> QueryResult:
        """Find path between source and target symbols using trusted code map."""
        _validate_str("project_id", project_id)
        _validate_str("source", source)
        _validate_str("target", target)

        if not self._limiter.allow(f"map:{project_id}"):
            return QueryResult(
                ok=False,
                text="rate limited; retry later",
                exit_code=None,
                truncated=False,
            )

        state = self._map_manager.latest_ok(project_id)
        if state is None:
            return QueryResult(
                ok=False,
                text="no code map available; use normal search",
                exit_code=None,
                truncated=False,
            )

        trusted_dir = self._resolve_trusted_dir(project_id, state.commit_sha)
        try:
            provider = self._registry.get(state.provider)
            res = provider.path(trusted_dir, source, target)
        except Exception as exc:
            return QueryResult(
                ok=False,
                text=exc.__class__.__name__,
                exit_code=None,
                truncated=False,
            )

        return self._format_result(res)

    def explain(self, project_id: str, symbol: str) -> QueryResult:
        """Explain symbol dependencies and semantics using trusted code map."""
        _validate_str("project_id", project_id)
        _validate_str("symbol", symbol)

        if not self._limiter.allow(f"map:{project_id}"):
            return QueryResult(
                ok=False,
                text="rate limited; retry later",
                exit_code=None,
                truncated=False,
            )

        state = self._map_manager.latest_ok(project_id)
        if state is None:
            return QueryResult(
                ok=False,
                text="no code map available; use normal search",
                exit_code=None,
                truncated=False,
            )

        trusted_dir = self._resolve_trusted_dir(project_id, state.commit_sha)
        try:
            provider = self._registry.get(state.provider)
            res = provider.explain(trusted_dir, symbol)
        except Exception as exc:
            return QueryResult(
                ok=False,
                text=exc.__class__.__name__,
                exit_code=None,
                truncated=False,
            )

        return self._format_result(res)

    def status(self, project_id: str) -> dict[str, object]:
        """Return status metadata for the newest valid code map of the project."""
        _validate_str("project_id", project_id)
        state = self._map_manager.latest_ok(project_id)
        if state is None:
            return {
                "provider": None,
                "version": None,
                "commit": None,
                "built_at": None,
                "state": None,
                "node_count": 0,
                "edge_count": 0,
                "nodes": 0,
                "edges": 0,
                "degraded": False,
                "has_report": False,
            }

        stats = state.stats_json if isinstance(state.stats_json, dict) else {}
        raw_nodes = stats.get("node_count", 0)
        raw_edges = stats.get("edge_count", 0)
        node_count = int(raw_nodes) if isinstance(raw_nodes, (int, str)) else 0
        edge_count = int(raw_edges) if isinstance(raw_edges, (int, str)) else 0
        degraded = bool(stats.get("degraded", state.status == "DEGRADED"))
        has_report = False
        dirs = getattr(self._map_manager, "dirs", getattr(self._map_manager, "_dirs", None))
        if isinstance(dirs, DataDirs):
            trusted_dir = trusted_map_dir(dirs, project_id, state.commit_sha)
            has_report = (trusted_dir / "GRAPH_REPORT.md").is_file() or (
                trusted_dir / "graph.json"
            ).is_file()

        return {
            "provider": state.provider,
            "version": state.provider_version,
            "commit": state.commit_sha,
            "built_at": state.built_at,
            "state": state.status,
            "node_count": node_count,
            "edge_count": edge_count,
            "nodes": node_count,
            "edges": edge_count,
            "degraded": degraded,
            "has_report": has_report,
        }
