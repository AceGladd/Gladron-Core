"""Tests for base HTTP registry client, caching, retries, and validation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

import httpx
import pytest

from app.core.errors import ValidationFailure
from app.techintel.registries.base import (
    DEFAULT_ALLOWED_HOSTS,
    MAX_BODY_BYTES,
    Fetched,
    RegistryClient,
    RegistryError,
    validate_name,
)


def test_default_allowed_hosts() -> None:
    expected = {"pypi.org", "registry.npmjs.org", "api.github.com", "api.osv.dev", "endoflife.date"}
    assert frozenset(expected) == DEFAULT_ALLOWED_HOSTS


class FakeClock:
    """Controllable clock for deterministic TTL testing."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.current = start

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


class FakeSleep:
    """Recorder for sleep intervals without wall-clock delay."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def test_validate_name_accepts_valid() -> None:
    assert validate_name("@scope/pkg") == "@scope/pkg"
    assert validate_name("requests") == "requests"
    assert validate_name("urllib3") == "urllib3"
    assert validate_name("@types/node") == "@types/node"
    assert validate_name("pkg-name.version_1") == "pkg-name.version_1"


def test_validate_name_rejects_invalid() -> None:
    for invalid in ("../x", " ", "", "pkg name", "a/../b", "x" * 250):
        with pytest.raises(ValidationFailure):
            validate_name(invalid)


def test_host_not_allowed(tmp_path: Path) -> None:
    client = RegistryClient(cache_dir=tmp_path)
    try:
        with pytest.raises(RegistryError) as exc_info:
            client.get_json("https://unauthorized.domain.org/package")
        assert exc_info.value.code == "REGISTRY_ERROR"
        assert "host not allowed" in str(exc_info.value)
    finally:
        client.close()


def test_http_scheme_rejected(tmp_path: Path) -> None:
    client = RegistryClient(cache_dir=tmp_path)
    try:
        with pytest.raises(RegistryError) as exc_info:
            client.get_json("http://pypi.org/pypi/requests/json")
        assert "scheme must be https" in str(exc_info.value)
    finally:
        client.close()


def test_post_to_non_osv_host_rejected(tmp_path: Path) -> None:
    client = RegistryClient(cache_dir=tmp_path)
    try:
        with pytest.raises(RegistryError) as exc_info:
            client.get_json(
                "https://pypi.org/pypi/requests/json",
                method="POST",
                json_body={"query": "test"},
            )
        assert "POST only allowed for api.osv.dev" in str(exc_info.value)
    finally:
        client.close()


def test_success_returns_hash_timestamp_and_parsed_data(tmp_path: Path) -> None:
    payload = b'{"name": "demo-pkg", "version": "1.0.0"}'

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.headers.get("accept") == "application/json"
        assert request.headers.get("user-agent") == "gladron-core"
        return httpx.Response(200, content=payload, headers={"content-type": "application/json"})

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport)
    try:
        res = client.get_json("https://pypi.org/pypi/demo-pkg/json")
        assert isinstance(res, Fetched)
        assert res.status_code == 200
        assert res.data == {"name": "demo-pkg", "version": "1.0.0"}
        assert res.from_cache is False
        assert res.stale is False
        assert res.sha256 == hashlib.sha256(payload).hexdigest()
        assert res.retrieved_at.endswith("Z")
    finally:
        client.close()


def test_cache_hit_within_ttl_makes_no_second_request(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"count": calls})

    clock = FakeClock(100.0)
    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport, clock=clock, ttl_s=3600.0)
    try:
        res1 = client.get_json("https://pypi.org/pypi/pkg/json")
        assert calls == 1
        assert res1.from_cache is False
        assert res1.data == {"count": 1}

        # Second call 60 seconds later (well within 3600s TTL)
        clock.advance(60.0)
        res2 = client.get_json("https://pypi.org/pypi/pkg/json")
        assert calls == 1
        assert res2.from_cache is True
        assert res2.stale is False
        assert res2.data == {"count": 1}
        assert res2.sha256 == res1.sha256
    finally:
        client.close()


def test_expired_ttl_revalidates_with_if_none_match_and_304_reuses_cache(
    tmp_path: Path,
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={"version": "1.0.0"},
                headers={"etag": '"etag-v1"'},
            )
        assert request.headers.get("if-none-match") == '"etag-v1"'
        return httpx.Response(304, headers={"etag": '"etag-v1"'})

    clock = FakeClock(1000.0)
    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport, clock=clock, ttl_s=1800.0)
    try:
        res1 = client.get_json("https://pypi.org/pypi/pkg/json")
        assert calls == 1
        assert res1.from_cache is False
        assert res1.data == {"version": "1.0.0"}

        # Advance beyond 1800s TTL
        clock.advance(2000.0)
        res2 = client.get_json("https://pypi.org/pypi/pkg/json")
        assert calls == 2
        assert res2.from_cache is True
        assert res2.stale is False
        assert res2.data == {"version": "1.0.0"}
    finally:
        client.close()


def test_404_returned_and_cached(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(404, text="Not Found")

    clock = FakeClock(500.0)
    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport, clock=clock, ttl_s=600.0)
    try:
        res1 = client.get_json("https://pypi.org/pypi/nonexistent/json")
        assert calls == 1
        assert res1.status_code == 404
        assert res1.data is None
        assert res1.from_cache is False

        # Second call within TTL returns cached 404 without hitting network
        clock.advance(100.0)
        res2 = client.get_json("https://pypi.org/pypi/nonexistent/json")
        assert calls == 1
        assert res2.status_code == 404
        assert res2.data is None
        assert res2.from_cache is True
        assert res2.stale is False
    finally:
        client.close()


def test_redirect_not_followed(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://pypi.org/redirect"
        return httpx.Response(301, headers={"Location": "https://pypi.org/target"})

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport)
    try:
        res = client.get_json("https://pypi.org/redirect")
        assert res.status_code == 301
        assert res.data is None
        assert res.from_cache is False
    finally:
        client.close()


def test_429_error_with_retry_after(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "45"}, text="Too Many Requests")

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport)
    try:
        with pytest.raises(RegistryError) as exc_info:
            client.get_json("https://pypi.org/rate-limited")
        assert exc_info.value.code == "REGISTRY_ERROR"
        assert exc_info.value.details.get("retry_after") == "45"
    finally:
        client.close()


def test_503_retries_with_exact_sleep_sequence(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls in (1, 2):
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json={"ok": True})

    fake_sleep = FakeSleep()
    transport = httpx.MockTransport(handler)
    client = RegistryClient(
        cache_dir=tmp_path,
        transport=transport,
        sleep=fake_sleep,
        max_retries=2,
    )
    try:
        res = client.get_json("https://pypi.org/flakey")
        assert calls == 3
        assert res.status_code == 200
        assert res.data == {"ok": True}
        assert res.from_cache is False
        assert fake_sleep.calls == [0.5, 1.0]
    finally:
        client.close()


def test_503_exhaustion_with_stale_cache_returns_stale(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json={"version": "1.0.0"})
        return httpx.Response(503, text="Degraded Server")

    clock = FakeClock(100.0)
    fake_sleep = FakeSleep()
    transport = httpx.MockTransport(handler)
    client = RegistryClient(
        cache_dir=tmp_path,
        transport=transport,
        clock=clock,
        sleep=fake_sleep,
        ttl_s=300.0,
        max_retries=2,
    )
    try:
        res1 = client.get_json("https://pypi.org/service")
        assert calls == 1
        assert res1.data == {"version": "1.0.0"}

        # Advance past TTL so revalidation triggers
        clock.advance(1000.0)
        res2 = client.get_json("https://pypi.org/service")
        # 1 initial + 3 calls in the second attempt (1 + 2 retries) = 4 calls total
        assert calls == 4
        assert res2.from_cache is True
        assert res2.stale is True
        assert res2.data == {"version": "1.0.0"}
        assert fake_sleep.calls == [0.5, 1.0]
    finally:
        client.close()


def test_503_exhaustion_without_cache_raises(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Down")

    fake_sleep = FakeSleep()
    transport = httpx.MockTransport(handler)
    client = RegistryClient(
        cache_dir=tmp_path,
        transport=transport,
        sleep=fake_sleep,
        max_retries=2,
    )
    try:
        with pytest.raises(RegistryError) as exc_info:
            client.get_json("https://pypi.org/down")
        assert exc_info.value.code == "REGISTRY_ERROR"
        assert exc_info.value.details.get("status_code") == 503
        assert fake_sleep.calls == [0.5, 1.0]
    finally:
        client.close()


def test_offline_modes(tmp_path: Path) -> None:
    # 1. Without cache: offline raises
    client_offline = RegistryClient(cache_dir=tmp_path, offline=True)
    try:
        with pytest.raises(RegistryError) as exc_info:
            client_offline.get_json("https://pypi.org/uncached")
        assert "offline and not cached" in str(exc_info.value)
    finally:
        client_offline.close()

    # 2. Populate cache online
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"cached": True})

    client_online = RegistryClient(cache_dir=tmp_path, transport=httpx.MockTransport(handler))
    try:
        client_online.get_json("https://pypi.org/cached")
    finally:
        client_online.close()

    # 3. With cache: offline returns stale=True without touching network
    client_offline2 = RegistryClient(cache_dir=tmp_path, offline=True)
    try:
        res = client_offline2.get_json("https://pypi.org/cached")
        assert res.from_cache is True
        assert res.stale is True
        assert res.data == {"cached": True}
    finally:
        client_offline2.close()


def test_body_too_large(tmp_path: Path) -> None:
    big_body = b"x" * (MAX_BODY_BYTES + 10)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=big_body)

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport)
    try:
        with pytest.raises(RegistryError) as exc_info:
            client.get_json("https://pypi.org/huge")
        assert "exceeds limit" in str(exc_info.value)
    finally:
        client.close()


def test_invalid_json(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<!doctype html><html>not json</html>")

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport)
    try:
        with pytest.raises(RegistryError) as exc_info:
            client.get_json("https://pypi.org/html")
        assert str(exc_info.value) == "invalid JSON"
    finally:
        client.close()


def test_authorization_header_only_for_github_and_never_leaked(tmp_path: Path) -> None:
    token = "ghp_SECRET_TOKEN_XYZ_12345"
    recorded_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded_headers.append(dict(request.headers))
        if request.url.path == "/error":
            raise httpx.ConnectError(f"connection to api.github.com failed with {token}")
        return httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport, github_token=token)
    try:
        # Call GitHub -> auth header is present
        client.get_json("https://api.github.com/user")
        assert recorded_headers[-1].get("authorization") == f"Bearer {token}"

        # Call PyPI -> auth header is NOT present
        client.get_json("https://pypi.org/pypi/foo/json")
        assert "authorization" not in recorded_headers[-1]

        # Call failing GitHub endpoint -> secret token never leaked in error
        with pytest.raises(RegistryError) as exc_info:
            client.get_json("https://api.github.com/error")
        err_msg = str(exc_info.value)
        assert token not in err_msg
        assert "[REDACTED]" in err_msg or token not in str(exc_info.value.details)
    finally:
        client.close()


def test_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"key": "val"})

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=cache_dir, transport=transport)
    try:
        client.get_json("https://pypi.org/pypi/one/json")
        client.get_json("https://pypi.org/pypi/two/json")

        files = list(cache_dir.iterdir())
        assert len(files) == 2
        for f in files:
            assert not f.name.startswith(".tmp")
            assert f.suffix == ".json"
            assert len(f.stem) == 64
    finally:
        client.close()


def test_post_to_osv_success_and_caching(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        assert request.headers.get("content-type") == "application/json"
        body_obj: Mapping[str, object] = json.loads(request.content)
        assert body_obj.get("commit") == "6879e92"
        return httpx.Response(200, json={"vulns": []})

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport)
    try:
        res1 = client.get_json(
            "https://api.osv.dev/v1/query",
            method="POST",
            json_body={"commit": "6879e92"},
        )
        assert calls == 1
        assert res1.status_code == 200
        assert res1.data == {"vulns": []}
        assert res1.from_cache is False

        # Identical POST hits cache
        res2 = client.get_json(
            "https://api.osv.dev/v1/query",
            method="POST",
            json_body={"commit": "6879e92"},
        )
        assert calls == 1
        assert res2.from_cache is True
    finally:
        client.close()


def test_use_cache_false_bypasses_fresh_cache(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"version": calls})

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path, transport=transport, ttl_s=3600.0)
    try:
        res1 = client.get_json("https://pypi.org/pypi/pkg/json", use_cache=True)
        assert calls == 1
        assert res1.data == {"version": 1}

        # use_cache=False forces network call even though cache is fresh
        res2 = client.get_json("https://pypi.org/pypi/pkg/json", use_cache=False)
        assert calls == 2
        assert res2.data == {"version": 2}
        assert res2.from_cache is False
    finally:
        client.close()
