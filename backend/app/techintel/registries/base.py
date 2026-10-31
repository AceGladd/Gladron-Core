"""Base HTTP registry client with caching, rate limiting, and retry handling."""

from __future__ import annotations

import hashlib
import json
import re
import time
import types
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Self
from urllib.parse import urlparse

import httpx

from app.core.errors import GladronError, ValidationFailure
from app.core.ids import new_id, to_iso_z, utcnow
from app.core.redactor import get_redactor

DEFAULT_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "pypi.org",
        "registry.npmjs.org",
        "api.github.com",
        "api.osv.dev",
        "endoflife.date",
    }
)
MAX_BODY_BYTES: Final[int] = 5_000_000
NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9._/@-]{0,213}$")


def validate_name(name: str) -> str:
    """Validate a package, repository, or ecosystem entity name."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or ".." in name:
        raise ValidationFailure(f"Invalid package or entity name: {name!r}")
    return name


class RegistryError(GladronError):
    """Raised when an external package registry or API request fails."""

    code: str = "REGISTRY_ERROR"


@dataclass(frozen=True, slots=True)
class Fetched:
    """Represents the response of a registry request, fresh or cached."""

    url: str
    retrieved_at: str
    sha256: str
    status_code: int
    data: object
    from_cache: bool
    stale: bool


class RegistryClient:
    """Resilient client for querying upstream registries with local caching."""

    def __init__(
        self,
        *,
        cache_dir: Path,
        transport: httpx.BaseTransport | None = None,
        allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_HOSTS,
        ttl_s: float = 3600.0,
        offline: bool = False,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 20.0,
        max_retries: int = 2,
        github_token: str | None = None,
    ) -> None:
        self._cache_dir = cache_dir
        self._transport = transport
        self._allowed_hosts = allowed_hosts
        self._ttl_s = ttl_s
        self._offline = offline
        self._clock = clock
        self._sleep = sleep
        self._timeout_s = timeout_s
        self._max_retries = max_retries
        self._github_token = github_token
        if github_token:
            get_redactor().register(github_token)

        self._client = httpx.Client(
            transport=self._transport,
            timeout=self._timeout_s,
        )

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        self.close()

    def _clean_error(self, message: str) -> str:
        cleaned = message
        if self._github_token and self._github_token in cleaned:
            cleaned = cleaned.replace(self._github_token, "[REDACTED]")
        return get_redactor().redact(cleaned)

    def get_json(
        self,
        url: str,
        *,
        method: Literal["GET", "POST"] = "GET",
        json_body: Mapping[str, object] | None = None,
        use_cache: bool = True,
    ) -> Fetched:
        """Fetch JSON data from a registry with caching, retries, and rate limiting."""
        # 1. Validate URL, scheme, host, and method
        parsed = urlparse(url)
        if parsed.scheme != "https":
            raise RegistryError(f"scheme must be https, got {parsed.scheme!r}")
        host = parsed.hostname
        if not host or host not in self._allowed_hosts:
            raise RegistryError("host not allowed")
        if method == "POST" and host != "api.osv.dev":
            raise RegistryError("POST only allowed for api.osv.dev")
        if method not in ("GET", "POST"):
            raise RegistryError(f"unsupported method {method!r}")

        # 2. Compute cache key and cache path
        canonical_body = (
            json.dumps(json_body, sort_keys=True, separators=(",", ":"))
            if json_body is not None
            else ""
        )
        cache_key_raw = f"{method}|{url}|{canonical_body}"
        cache_key = hashlib.sha256(cache_key_raw.encode("utf-8")).hexdigest()
        cache_file = self._cache_dir / f"{cache_key}.json"

        cache_data = self._read_cache(cache_file)

        # 3. offline mode
        if self._offline:
            if cache_data is not None:
                return self._from_cached_entry(url, cache_data, stale=True)
            raise RegistryError("offline and not cached")

        # 4. Fresh cache short-circuit (if use_cache is True)
        if use_cache and cache_data is not None:
            raw_fetched = cache_data.get("fetched_at")
            fetched_ts = float(raw_fetched) if isinstance(raw_fetched, (int, float, str)) else 0.0
            age = self._clock() - fetched_ts
            if age < self._ttl_s:
                return self._from_cached_entry(url, cache_data, stale=False)

        # 5. Make network request with retry loop
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "gladron-core",
        }
        if cache_data is not None and cache_data.get("etag"):
            headers["If-None-Match"] = str(cache_data["etag"])
        if host == "api.github.com" and self._github_token:
            headers["Authorization"] = f"Bearer {self._github_token}"
        if method == "POST" and json_body is not None:
            headers["Content-Type"] = "application/json"

        content = canonical_body.encode("utf-8") if method == "POST" and json_body is not None else None

        last_error: Exception | None = None
        last_response: httpx.Response | None = None

        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.request(
                    method=method,
                    url=url,
                    headers=headers,
                    content=content,
                    follow_redirects=False,
                )
            except httpx.TimeoutException as exc:
                last_error = exc
                if attempt < self._max_retries:
                    self._sleep(0.5 * (2**attempt))
                    continue
                break
            except (httpx.NetworkError, httpx.TransportError) as exc:
                last_error = exc
                if attempt < self._max_retries:
                    self._sleep(0.5 * (2**attempt))
                    continue
                break

            # Check 5xx for retry
            if 500 <= response.status_code < 600:
                last_response = response
                if attempt < self._max_retries:
                    self._sleep(0.5 * (2**attempt))
                    continue
                break

            # Handle non-5xx response immediately
            return self._handle_response(url, response, cache_file, cache_data)

        # Exhaustion of retries (5xx or timeouts/network errors)
        if cache_data is not None:
            return self._from_cached_entry(url, cache_data, stale=True)
        if last_response is not None:
            raise RegistryError(
                f"Server error {last_response.status_code} after {self._max_retries} retries",
                details={"status_code": last_response.status_code},
            )
        err_msg = self._clean_error(str(last_error) if last_error else "request failed")
        raise RegistryError(
            f"Request failed after {self._max_retries} retries: {err_msg}"
        )

    def _handle_response(
        self,
        url: str,
        response: httpx.Response,
        cache_file: Path,
        cache_data: Mapping[str, object] | None,
    ) -> Fetched:
        status = response.status_code

        # 304 Not Modified -> refresh timestamp in cache and return cached entry
        if status == 304:
            if cache_data is not None:
                new_etag = response.headers.get("etag") or cache_data.get("etag")
                updated_record = {
                    "etag": new_etag,
                    "fetched_at": self._clock(),
                    "status": cache_data["status"],
                    "body": cache_data["body"],
                }
                self._write_cache_atomic(cache_file, updated_record)
                return self._from_cached_entry(url, updated_record, stale=False)
            raise RegistryError("304 received without existing cache")

        # 3xx redirect -> Fetched(status_code=3xx, data=None) (never followed)
        if 300 <= status < 400:
            raw_bytes = response.content
            return Fetched(
                url=url,
                retrieved_at=to_iso_z(utcnow()),
                sha256=hashlib.sha256(raw_bytes).hexdigest(),
                status_code=status,
                data=None,
                from_cache=False,
                stale=False,
            )

        # 404 Not Found -> Fetched(status_code=404, data=None) (cached for ttl_s)
        if status == 404:
            cache_record = {
                "etag": response.headers.get("etag"),
                "fetched_at": self._clock(),
                "status": 404,
                "body": response.text,
            }
            self._write_cache_atomic(cache_file, cache_record)
            raw_bytes = response.content
            return Fetched(
                url=url,
                retrieved_at=to_iso_z(utcnow()),
                sha256=hashlib.sha256(raw_bytes).hexdigest(),
                status_code=404,
                data=None,
                from_cache=False,
                stale=False,
            )

        # 429 Too Many Requests -> RegistryError with details={"retry_after": <header or None>}
        if status == 429:
            retry_after = response.headers.get("retry-after")
            raise RegistryError("rate limited", details={"retry_after": retry_after})

        # Other 4xx client errors
        if 400 <= status < 500:
            raise RegistryError(
                f"HTTP {status} client error",
                details={"status_code": status},
            )

        # 2xx Success (or any other 200-299)
        raw_bytes = response.content
        if len(raw_bytes) > MAX_BODY_BYTES:
            raise RegistryError(
                f"response body {len(raw_bytes)} bytes exceeds limit {MAX_BODY_BYTES}"
            )

        try:
            data: object = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            raise RegistryError("invalid JSON") from None

        body_text = raw_bytes.decode("utf-8")
        cache_record = {
            "etag": response.headers.get("etag"),
            "fetched_at": self._clock(),
            "status": status,
            "body": body_text,
        }
        self._write_cache_atomic(cache_file, cache_record)
        return Fetched(
            url=url,
            retrieved_at=to_iso_z(utcnow()),
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            status_code=status,
            data=data,
            from_cache=False,
            stale=False,
        )

    def _read_cache(self, path: Path) -> dict[str, object] | None:
        if not path.is_file():
            return None
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "fetched_at" in data and "status" in data and "body" in data:
                return data
        except Exception:
            return None
        return None

    def _write_cache_atomic(self, path: Path, record: Mapping[str, object]) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        temp_path = self._cache_dir / f".tmp_{new_id()}.json"
        content = json.dumps(record, ensure_ascii=False)
        try:
            with temp_path.open("w", encoding="utf-8", newline="\n") as f:
                f.write(content)
            temp_path.replace(path)
        except Exception:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError as err:
                    _ = err
            raise

    def _from_cached_entry(
        self,
        url: str,
        cache_data: Mapping[str, object],
        *,
        stale: bool,
    ) -> Fetched:
        raw_status = cache_data.get("status")
        status = int(raw_status) if isinstance(raw_status, (int, str)) else 200
        body_text = str(cache_data.get("body", ""))
        raw_bytes = body_text.encode("utf-8")
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        if status == 404:
            data: object = None
        else:
            try:
                data = json.loads(body_text)
            except Exception:
                raise RegistryError("invalid JSON in cache") from None
        return Fetched(
            url=url,
            retrieved_at=to_iso_z(utcnow()),
            sha256=sha256,
            status_code=status,
            data=data,
            from_cache=True,
            stale=stale,
        )
