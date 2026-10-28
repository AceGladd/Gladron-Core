"""Unit tests for techlock registries using httpx.MockTransport."""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from spikes.techlock.registries import (
    ALLOWED_HOSTS,
    RegistryError,
    fetch_eol,
    fetch_github_latest_release,
    fetch_github_ref_sha,
    fetch_github_releases,
    fetch_npm,
    fetch_osv,
    fetch_pypi,
    get_json,
    make_client,
    validate_name,
)


def test_success_with_hash_check() -> None:
    raw_payload = b'{"info": {"name": "sample", "version": "1.0.0"}}'
    expected_hash = hashlib.sha256(raw_payload).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == "https://pypi.org/pypi/sample/json"
        return httpx.Response(200, content=raw_payload, headers={"Content-Type": "application/json"})

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetched = fetch_pypi(client, "sample")

    assert fetched.status_code == 200
    assert fetched.url == "https://pypi.org/pypi/sample/json"
    assert fetched.sha256 == expected_hash
    assert fetched.data == {"info": {"name": "sample", "version": "1.0.0"}}
    assert fetched.retrieved_at.endswith("Z")


def test_status_404() -> None:
    raw_payload = b'{"message": "Not Found"}'
    expected_hash = hashlib.sha256(raw_payload).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=raw_payload)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetched = fetch_pypi(client, "nonexistent-pkg")

    assert fetched.status_code == 404
    assert fetched.data is None
    assert fetched.sha256 == expected_hash


def test_retry_503_then_200(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return httpx.Response(503, content=b"Unavailable")
        return httpx.Response(200, content=b'{"status": "ok"}')

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetched = get_json(client, "https://pypi.org/pypi/retry-pkg/json", allowed_hosts=ALLOWED_HOSTS, retries=2)

    assert call_count == 2
    assert fetched.status_code == 200
    assert fetched.data == {"status": "ok"}
    assert len(slept) == 1
    assert slept[0] == 0.5  # 0.5 * 2^0


def test_host_not_allowed() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200)), follow_redirects=False)
    with pytest.raises(RegistryError) as exc_info:
        get_json(client, "https://evil-untrusted.org/pkg.json", allowed_hosts=ALLOWED_HOSTS)
    assert "Host 'evil-untrusted.org' is not in allowed_hosts" in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "package with spaces",
        "-starts-with-hyphen",
        "/starts-with-slash",
        ".starts-with-dot",
        "has$illegal#chars",
        "a" * 215,
    ],
)
def test_invalid_name(bad_name: str) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200)), follow_redirects=False)
    with pytest.raises(RegistryError):
        validate_name(bad_name)
    with pytest.raises(RegistryError):
        fetch_pypi(client, bad_name)


def test_scoped_npm_url_encoding() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=b'{"name": "@gladron/core"}')

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetched = fetch_npm(client, "@gladron/core")

    assert fetched.status_code == 200
    assert len(requested_urls) == 1
    assert requested_urls[0] == "https://registry.npmjs.org/@gladron%2Fcore"


def test_post_body_for_osv() -> None:
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, content=b'{"vulns": []}')

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetched = fetch_osv(client, ecosystem="PyPI", name="urllib3", version="1.26.5")

    assert fetched.status_code == 200
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.method == "POST"
    assert str(req.url) == "https://api.osv.dev/v1/query"
    body = json.loads(req.content.decode("utf-8"))
    assert body == {
        "package": {
            "name": "urllib3",
            "ecosystem": "PyPI",
        },
        "version": "1.26.5",
    }


def test_redirect_response_not_followed() -> None:
    call_count = 0
    raw_payload = b"<html>Redirecting</html>"
    expected_hash = hashlib.sha256(raw_payload).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(
            301,
            headers={"Location": "https://pypi.org/pypi/target/json"},
            content=raw_payload,
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetched = fetch_pypi(client, "redirect-pkg")

    assert call_count == 1
    assert fetched.status_code == 301
    assert fetched.data is None
    assert fetched.sha256 == expected_hash


def test_github_ref_sha_annotated_tag() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        requested_urls.append(url_str)
        if url_str == "https://api.github.com/repos/actions/checkout/git/ref/tags/v4.1.0":
            return httpx.Response(
                200,
                content=json.dumps({
                    "ref": "refs/tags/v4.1.0",
                    "object": {
                        "sha": "tagsha0001",
                        "type": "tag",
                    },
                }).encode("utf-8"),
            )
        if url_str == "https://api.github.com/repos/actions/checkout/git/tags/tagsha0001":
            return httpx.Response(
                200,
                content=json.dumps({
                    "sha": "tagsha0001",
                    "object": {
                        "sha": "commitsha9999",
                        "type": "commit",
                    },
                }).encode("utf-8"),
            )
        return httpx.Response(404, content=b"{}")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetched = fetch_github_ref_sha(client, "actions", "checkout", "v4.1.0")

    assert fetched.status_code == 200
    assert len(requested_urls) == 2
    assert isinstance(fetched.data, dict)
    assert fetched.data["object"]["sha"] == "commitsha9999"


def test_github_ref_sha_direct_commit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps({
                "ref": "refs/tags/v1.0.0",
                "object": {
                    "sha": "directcommit1234",
                    "type": "commit",
                },
            }).encode("utf-8"),
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    fetched = fetch_github_ref_sha(client, "actions", "checkout", "v1.0.0")

    assert fetched.status_code == 200
    assert isinstance(fetched.data, dict)
    assert fetched.data["object"]["sha"] == "directcommit1234"


def test_github_releases_and_eol() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://api.github.com/repos/pallets/click/releases/latest":
            return httpx.Response(200, content=b'{"tag_name": "8.1.7"}')
        if url == "https://api.github.com/repos/pallets/click/releases?per_page=5":
            return httpx.Response(200, content=b'[{"tag_name": "8.1.7"}]')
        if url == "https://endoflife.date/api/python.json":
            return httpx.Response(200, content=b'[{"cycle": "3.11", "eol": "2027-10-24"}]')
        return httpx.Response(404, content=b"{}")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)

    rel_latest = fetch_github_latest_release(client, "pallets", "click")
    assert rel_latest.status_code == 200
    assert rel_latest.data == {"tag_name": "8.1.7"}

    releases = fetch_github_releases(client, "pallets", "click", per_page=5)
    assert releases.status_code == 200
    assert isinstance(releases.data, list)
    assert len(releases.data) == 1

    eol = fetch_eol(client, "python")
    assert eol.status_code == 200
    assert isinstance(eol.data, list)
    assert eol.data[0]["cycle"] == "3.11"


def test_retries_exhausted_raises_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"Internal Server Error")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    with pytest.raises(RegistryError) as exc_info:
        fetch_pypi(client, "failing-pkg")
    assert "Server error 500" in str(exc_info.value)


def test_timeout_retry_and_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise httpx.ReadTimeout("timed out waiting for bytes")
        return httpx.Response(200, content=b'{"ok": true}')

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    res = fetch_pypi(client, "timeout-pkg")
    assert call_count == 2
    assert res.status_code == 200

    def timeout_always(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connection timed out")

    client_timeout = httpx.Client(transport=httpx.MockTransport(timeout_always), follow_redirects=False)
    with pytest.raises(RegistryError) as exc_info:
        fetch_pypi(client_timeout, "always-timeout")
    assert "timed out after 2 retries" in str(exc_info.value)


def test_make_client_defaults() -> None:
    client = make_client()
    assert client.timeout.connect == 20.0
    assert client.follow_redirects is False
    client.close()
