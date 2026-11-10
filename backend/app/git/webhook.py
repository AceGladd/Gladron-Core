"""Git webhook endpoint: HMAC verification, replay cache, and event dispatch."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.errors import AuthError, ValidationFailure

logger = logging.getLogger(__name__)

_PROJECT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{32}$")
_SIG_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$")
_BRANCH_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")


class ReplayCache:
    """Thread-safe bounded in-memory cache for webhook replay protection."""

    def __init__(
        self,
        *,
        ttl_s: float = 900.0,
        clock: Callable[[], float] = time.time,
        max_entries: int = 10_000,
    ) -> None:
        self._ttl_s = ttl_s
        self._clock = clock
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: dict[str, float] = {}

    def seen(self, key: str) -> bool:
        """Return True if key was already recorded within ttl_s, else record and return False."""
        now = self._clock()
        with self._lock:
            cutoff = now - self._ttl_s
            expired = [k for k, t in self._entries.items() if t < cutoff]
            for k in expired:
                del self._entries[k]

            if key in self._entries:
                return True

            if len(self._entries) >= self._max_entries:
                oldest_key = min(self._entries, key=self._entries.get)  # type: ignore[arg-type]  # type check workaround
                del self._entries[oldest_key]

            self._entries[key] = now
            return False


@dataclass(frozen=True, slots=True)
class GitEvent:
    project_id: str
    sha: str
    branch: str
    ts: int


def verify_webhook(
    *,
    secret: str,
    body: bytes,
    signature: str,
    project_header: str,
    now: float,
    replay: ReplayCache,
    max_age_s: float = 300.0,
) -> GitEvent:
    """Verify webhook HMAC signature, freshness, replay protection, and payload schema."""
    if not _PROJECT_ID_RE.fullmatch(project_header):
        raise ValidationFailure(f"Invalid project header: {project_header!r}")

    if not _SIG_RE.fullmatch(signature):
        raise AuthError("bad signature")

    secret_bytes = secret.encode("utf-8")
    expected = hmac.new(secret_bytes, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise AuthError("bad signature")

    if replay.seen(signature):
        raise AuthError("replay")

    try:
        data = json.loads(body.decode("utf-8"))
    except Exception as err:
        raise ValidationFailure("Invalid JSON body") from err

    if not isinstance(data, dict):
        raise ValidationFailure("Body must be a JSON object")

    if set(data.keys()) != {"sha", "branch", "ts"}:
        raise ValidationFailure("Body must contain exactly sha, branch, ts")

    sha = data.get("sha")
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise ValidationFailure("Invalid sha in body")

    branch = data.get("branch")
    if not isinstance(branch, str) or not _BRANCH_RE.fullmatch(branch):
        raise ValidationFailure("Invalid branch in body")

    ts = data.get("ts")
    if not isinstance(ts, int) or isinstance(ts, bool):
        raise ValidationFailure("Invalid ts in body")

    if abs(now - ts) > max_age_s:
        raise AuthError("stale")

    return GitEvent(project_id=project_header, sha=sha, branch=branch, ts=ts)


def build_webhook_router(
    *,
    secret_for: Callable[[str], str | None],
    on_event: Callable[[GitEvent], None],
    replay: ReplayCache | None = None,
    clock: Callable[[], float] = time.time,
) -> APIRouter:
    """Build FastAPI router handling incoming Git post-commit webhook events."""
    router = APIRouter()
    replay_cache = replay if replay is not None else ReplayCache(clock=clock)

    auth_error_content: Final[dict[str, Any]] = {
        "error": {
            "code": "AUTH_ERROR",
            "message": "rejected",
        }
    }

    @router.post("/api/webhooks/git-event")
    async def handle_git_event(request: Request) -> JSONResponse:
        body = await request.body()
        if len(body) > 4096:
            return JSONResponse(
                status_code=400,
                content={"error": {"code": "PAYLOAD_TOO_LARGE", "message": "payload exceeds 4 KB"}},
            )

        signature = request.headers.get("X-Gladron-Signature")
        project_id = request.headers.get("X-Gladron-Project")

        if not signature or not project_id:
            return JSONResponse(status_code=401, content=auth_error_content)

        secret = secret_for(project_id)
        if secret is None:
            return JSONResponse(status_code=401, content=auth_error_content)

        try:
            event = verify_webhook(
                secret=secret,
                body=body,
                signature=signature,
                project_header=project_id,
                now=clock(),
                replay=replay_cache,
            )
        except (AuthError, ValidationFailure, Exception):
            return JSONResponse(status_code=401, content=auth_error_content)

        try:
            on_event(event)
        except Exception as exc:
            logger.warning("Error in webhook event handler: %s", exc)

        return JSONResponse(status_code=200, content={"accepted": True})

    return router
