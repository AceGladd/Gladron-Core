"""Authoritative registry fetchers and validation for Gladron Core tech lock."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from spikes._common import utc_iso

ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "pypi.org",
        "registry.npmjs.org",
        "api.github.com",
        "api.osv.dev",
        "endoflife.date",
    }
)

NAME_PATTERN: re.Pattern[str] = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9._/@-]{0,213}$")


class RegistryError(Exception):
    """Raised when registry fetching, host checking, or identifier validation fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


def validate_name(name: str) -> None:
    """Validate package or component identifier against NAME_PATTERN."""
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        raise RegistryError(f"Invalid package or component identifier: {name!r}")


@dataclass(frozen=True)
class Fetched:
    """Immutable result of a registry fetch operation."""

    url: str
    retrieved_at: str
    sha256: str
    status_code: int
    data: object


def _request_json(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    allowed_hosts: frozenset[str],
    json_body: object = None,
    retries: int = 2,
    backoff_factor: float = 0.5,
) -> Fetched:
    """Execute an HTTP request against an allowed host with retries and exponential backoff."""
    parsed = httpx.URL(url)
    host = parsed.host
    if host is None or host not in allowed_hosts:
        raise RegistryError(f"Host {host!r} is not in allowed_hosts: {sorted(allowed_hosts)}")

    attempt = 0
    while True:
        try:
            resp = client.request(
                method,
                url,
                json=json_body,
                follow_redirects=False,
            )
            if 500 <= resp.status_code < 600:
                if attempt < retries:
                    time.sleep(backoff_factor * (2**attempt))
                    attempt += 1
                    continue
                raise RegistryError(
                    f"Server error {resp.status_code} for URL {url} after {retries} retries"
                )

            raw = resp.content
            sha = hashlib.sha256(raw).hexdigest()
            retrieved = utc_iso()

            # 3xx redirect: redirect response is NOT followed (returns status_code 3xx with data None)
            if 300 <= resp.status_code < 400:
                return Fetched(
                    url=url,
                    retrieved_at=retrieved,
                    sha256=sha,
                    status_code=resp.status_code,
                    data=None,
                )

            # 404: status 404 returns Fetched with status_code=404 and data=None
            if resp.status_code == 404:
                return Fetched(
                    url=url,
                    retrieved_at=retrieved,
                    sha256=sha,
                    status_code=404,
                    data=None,
                )

            # Other 4xx client errors
            if 400 <= resp.status_code < 500:
                raise RegistryError(f"Client error {resp.status_code} for URL {url}")

            # 2xx Success: parse JSON
            try:
                data = resp.json()
            except (json.JSONDecodeError, ValueError) as json_err:
                raise RegistryError(f"Failed to parse JSON from {url}: {json_err}") from json_err

            return Fetched(
                url=url,
                retrieved_at=retrieved,
                sha256=sha,
                status_code=resp.status_code,
                data=data,
            )

        except httpx.TimeoutException as exc:
            if attempt < retries:
                time.sleep(backoff_factor * (2**attempt))
                attempt += 1
                continue
            raise RegistryError(
                f"Request to {url} timed out after {retries} retries: {exc}"
            ) from exc
        except httpx.RequestError as exc:
            raise RegistryError(f"Request failed for {url}: {exc}") from exc


def get_json(
    client: httpx.Client,
    url: str,
    *,
    allowed_hosts: frozenset[str],
    retries: int = 2,
    backoff_factor: float = 0.5,
) -> Fetched:
    """Fetch JSON from url with host verification and retry backoff."""
    return _request_json(
        client,
        "GET",
        url,
        allowed_hosts=allowed_hosts,
        retries=retries,
        backoff_factor=backoff_factor,
    )


def fetch_pypi(client: httpx.Client, name: str) -> Fetched:
    """Fetch package metadata from PyPI JSON API."""
    validate_name(name)
    url = f"https://pypi.org/pypi/{name}/json"
    return get_json(client, url, allowed_hosts=ALLOWED_HOSTS)


def fetch_npm(client: httpx.Client, name: str) -> Fetched:
    """Fetch package metadata from npm registry (scoped packages URL-encoded as @scope%2Fname)."""
    validate_name(name)
    encoded_name = quote(name, safe="@")
    url = f"https://registry.npmjs.org/{encoded_name}"
    return get_json(client, url, allowed_hosts=ALLOWED_HOSTS)


def fetch_github_latest_release(client: httpx.Client, owner: str, repo: str) -> Fetched:
    """Fetch the latest release object from GitHub REST API."""
    validate_name(owner)
    validate_name(repo)
    url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    return get_json(client, url, allowed_hosts=ALLOWED_HOSTS)


def fetch_github_releases(client: httpx.Client, owner: str, repo: str, per_page: int = 15) -> Fetched:
    """Fetch release list from GitHub REST API."""
    validate_name(owner)
    validate_name(repo)
    if not isinstance(per_page, int) or per_page < 1:
        raise RegistryError(f"Invalid per_page: {per_page!r}")
    url = f"https://api.github.com/repos/{owner}/{repo}/releases?per_page={per_page}"
    return get_json(client, url, allowed_hosts=ALLOWED_HOSTS)


def fetch_github_ref_sha(client: httpx.Client, owner: str, repo: str, tag: str) -> Fetched:
    """Fetch ref tag and resolve commit SHA even for annotated tag objects."""
    validate_name(owner)
    validate_name(repo)
    validate_name(tag)
    url = f"https://api.github.com/repos/{owner}/{repo}/git/ref/tags/{tag}"
    fetched = get_json(client, url, allowed_hosts=ALLOWED_HOSTS)
    if fetched.status_code != 200 or not isinstance(fetched.data, dict):
        return fetched

    obj = fetched.data.get("object")
    if isinstance(obj, dict) and obj.get("type") == "tag":
        tag_sha = obj.get("sha")
        if not isinstance(tag_sha, str):
            raise RegistryError(f"Annotated tag ref {url} missing object sha")
        validate_name(tag_sha)
        tag_url = f"https://api.github.com/repos/{owner}/{repo}/git/tags/{tag_sha}"
        tag_fetched = get_json(client, tag_url, allowed_hosts=ALLOWED_HOSTS)
        if tag_fetched.status_code != 200 or not isinstance(tag_fetched.data, dict):
            raise RegistryError(
                f"Failed to fetch tag object from {tag_url}: status {tag_fetched.status_code}"
            )
        commit_obj = tag_fetched.data.get("object")
        if not isinstance(commit_obj, dict) or "sha" not in commit_obj:
            raise RegistryError(f"Tag object from {tag_url} missing commit object sha")
        commit_sha = commit_obj["sha"]
        new_data = dict(fetched.data)
        new_obj = dict(obj)
        new_obj["sha"] = commit_sha
        new_data["object"] = new_obj
        return Fetched(
            url=fetched.url,
            retrieved_at=fetched.retrieved_at,
            sha256=fetched.sha256,
            status_code=fetched.status_code,
            data=new_data,
        )

    return fetched


def fetch_osv(client: httpx.Client, ecosystem: str, name: str, version: str) -> Fetched:
    """Query OSV database for package vulnerabilities via POST query endpoint."""
    validate_name(ecosystem)
    validate_name(name)
    validate_name(version)
    payload = {
        "package": {
            "name": name,
            "ecosystem": ecosystem,
        },
        "version": version,
    }
    url = "https://api.osv.dev/v1/query"
    return _request_json(
        client,
        "POST",
        url,
        allowed_hosts=ALLOWED_HOSTS,
        json_body=payload,
    )


def fetch_eol(client: httpx.Client, product: str) -> Fetched:
    """Fetch product life-cycle and end-of-life cycles from endoflife.date API."""
    validate_name(product)
    url = f"https://endoflife.date/api/{product}.json"
    return get_json(client, url, allowed_hosts=ALLOWED_HOSTS)


def make_client(*, timeout: float = 20.0, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """Create a configured sync httpx.Client instance with follow_redirects=False."""
    return httpx.Client(timeout=timeout, follow_redirects=False, transport=transport)
