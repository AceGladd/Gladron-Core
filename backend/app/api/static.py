"""Static frontend asset serving router with UI Content Security Policy (M12.4)."""

from __future__ import annotations

from pathlib import Path
from typing import Final
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Response

from app.core.errors import PathEscapeError
from app.core.paths import resolve_within

UI_CSP: Final[str] = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "worker-src 'self' blob:; "
    "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)

STATIC_CONTENT_TYPES: Final[dict[str, str]] = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".map": "application/json",
}

_NOT_BUILT_MESSAGE: Final[str] = "frontend not built: run npm run build"


def build_static_router(dist: Path | None) -> APIRouter:
    """Build FastAPI router serving pre-built frontend distribution and static assets."""
    router = APIRouter(tags=["static"])

    def _serve_index() -> Response:
        if dist is None or not dist.is_dir():
            return Response(content=_NOT_BUILT_MESSAGE, status_code=503, media_type="text/plain")

        index_file = dist / "index.html"
        if not index_file.is_file():
            return Response(content=_NOT_BUILT_MESSAGE, status_code=503, media_type="text/plain")

        content = index_file.read_bytes()
        return Response(
            content=content,
            status_code=200,
            media_type="text/html; charset=utf-8",
            headers={"Content-Security-Policy": UI_CSP},
        )

    @router.get("/", include_in_schema=False)
    def get_index() -> Response:
        return _serve_index()

    @router.get("/mini", include_in_schema=False)
    def get_mini() -> Response:
        return _serve_index()

    @router.get("/assets/{path:path}", include_in_schema=False)
    def get_asset(path: str) -> Response:
        if dist is None or not dist.is_dir():
            raise HTTPException(status_code=404, detail="Not Found")

        if not path or not path.strip():
            raise HTTPException(status_code=404, detail="Not Found")

        # Reject path traversal markers and absolute / device paths
        raw_unquoted = unquote(path)
        if ".." in raw_unquoted or ".." in path:
            raise HTTPException(status_code=404, detail="Not Found")
        if "%2e" in path.lower() or "%2f" in path.lower() or "%5c" in path.lower():
            raise HTTPException(status_code=404, detail="Not Found")
        if "\\" in raw_unquoted or "\\" in path:
            raise HTTPException(status_code=404, detail="Not Found")
        if raw_unquoted.startswith("/") or ":" in raw_unquoted:
            raise HTTPException(status_code=404, detail="Not Found")

        # Disallow dotfiles in any path segment
        segments = [s for s in raw_unquoted.replace("\\", "/").split("/") if s]
        if any(s.startswith(".") for s in segments):
            raise HTTPException(status_code=404, detail="Not Found")

        # Resolve asset file within dist root
        target_path: Path
        try:
            candidate_assets = dist / "assets" / path
            candidate_direct = dist / path
            if (dist / "assets").is_dir() and candidate_assets.is_file():
                target_path = resolve_within(candidate_assets, [dist], must_exist=True)
            else:
                target_path = resolve_within(candidate_direct, [dist], must_exist=True)
        except (PathEscapeError, OSError, ValueError):
            raise HTTPException(status_code=404, detail="Not Found") from None

        if target_path.is_dir():
            raise HTTPException(status_code=404, detail="Not Found")

        ext = target_path.suffix.lower()
        media_type = STATIC_CONTENT_TYPES.get(ext)
        if media_type is None:
            raise HTTPException(status_code=404, detail="Not Found")

        headers: dict[str, str] = {}
        if ext == ".html":
            headers["Content-Security-Policy"] = UI_CSP

        content = target_path.read_bytes()
        return Response(content=content, status_code=200, media_type=media_type, headers=headers)

    return router
