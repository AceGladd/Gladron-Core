"""Tests for GitHub API, OSV advisories, and EOL cycle adapters."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from app.core.enums import Severity
from app.core.errors import ValidationFailure
from app.techintel.registries.advisories import (
    EolCycle,
    fetch_eol,
    map_osv_severity,
    newest_supported_cycle,
    query_osv,
)
from app.techintel.registries.base import RegistryClient, RegistryError
from app.techintel.registries.github import (
    fetch_latest_release,
    fetch_releases,
    fetch_repo,
    resolve_tag_sha,
)


def test_fetch_repo_info_incl_archived(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.github.com/repos/pallets/click"
        return httpx.Response(
            200,
            json={
                "full_name": "pallets/click",
                "archived": True,
                "pushed_at": "2024-03-01T12:00:00Z",
                "stargazers_count": 14200,
                "default_branch": "main",
                "license": {"spdx_id": "BSD-3-Clause"},
            },
        )

    client = RegistryClient(cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler))
    try:
        repo = fetch_repo(client, "pallets", "click")
        assert repo is not None
        assert repo.full_name == "pallets/click"
        assert repo.archived is True
        assert repo.pushed_at == datetime(2024, 3, 1, 12, 0, 0, tzinfo=UTC)
        assert repo.stars == 14200
        assert repo.default_branch == "main"
        assert repo.license_spdx == "BSD-3-Clause"
    finally:
        client.close()


def test_fetch_latest_release_404(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not Found")

    client = RegistryClient(cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler))
    try:
        rel = fetch_latest_release(client, "pallets", "no-releases")
        assert rel is None
    finally:
        client.close()


def test_fetch_releases_flags(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "per_page=5" in str(request.url)
        return httpx.Response(
            200,
            json=[
                {
                    "tag_name": "v1.0.0-rc1",
                    "published_at": "2024-01-01T10:00:00Z",
                    "prerelease": True,
                    "draft": False,
                },
                {
                    "tag_name": "v0.9.0-draft",
                    "published_at": None,
                    "prerelease": False,
                    "draft": True,
                },
                {
                    "tag_name": "v1.0.0",
                    "published_at": "2024-01-10T12:00:00Z",
                    "prerelease": False,
                    "draft": False,
                },
            ],
        )

    client = RegistryClient(cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler))
    try:
        releases = fetch_releases(client, "org", "repo", limit=5)
        assert len(releases) == 3

        r0 = releases[0]
        assert r0.tag == "v1.0.0-rc1"
        assert r0.prerelease is True
        assert r0.draft is False

        r1 = releases[1]
        assert r1.tag == "v0.9.0-draft"
        assert r1.prerelease is False
        assert r1.draft is True

        r2 = releases[2]
        assert r2.tag == "v1.0.0"
        assert r2.prerelease is False
        assert r2.draft is False
    finally:
        client.close()


def test_resolve_tag_sha_lightweight(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert str(request.url) == "https://api.github.com/repos/org/repo/git/ref/tags/v1.0"
        return httpx.Response(
            200,
            json={
                "ref": "refs/tags/v1.0",
                "object": {
                    "sha": "c1a011a68759556d10db9da2b412bc4fbe61fa5b",
                    "type": "commit",
                },
            },
        )

    client = RegistryClient(cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler))
    try:
        sha = resolve_tag_sha(client, "org", "repo", "v1.0")
        assert sha == "c1a011a68759556d10db9da2b412bc4fbe61fa5b"
        assert calls == 1
    finally:
        client.close()


def test_resolve_tag_sha_annotated_two_requests(tmp_path: Path) -> None:
    calls = 0
    tag_sha = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
    commit_sha = "1234567890abcdef1234567890abcdef12345678"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        url_str = str(request.url)
        if url_str == "https://api.github.com/repos/org/repo/git/ref/tags/v2.0":
            return httpx.Response(
                200,
                json={
                    "ref": "refs/tags/v2.0",
                    "object": {"sha": tag_sha, "type": "tag"},
                },
            )
        if url_str == f"https://api.github.com/repos/org/repo/git/tags/{tag_sha}":
            return httpx.Response(
                200,
                json={
                    "tag": "v2.0",
                    "object": {"sha": commit_sha, "type": "commit"},
                },
            )
        return httpx.Response(404, text="Not Found")

    client = RegistryClient(cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler))
    try:
        sha = resolve_tag_sha(client, "org", "repo", "v2.0")
        assert sha == commit_sha
        assert calls == 2
    finally:
        client.close()


def test_resolve_tag_sha_malformed_raises(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "object": {"sha": "short-sha", "type": "commit"},
            },
        )

    client = RegistryClient(cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(RegistryError) as exc_info:
            resolve_tag_sha(client, "org", "repo", "v1.0")
        assert "malformed" in str(exc_info.value)
    finally:
        client.close()


def test_resolve_tag_sha_spaces_rejected(tmp_path: Path) -> None:
    client = RegistryClient(cache_dir=tmp_path / "cache")
    try:
        with pytest.raises(ValidationFailure):
            resolve_tag_sha(client, "org", "repo", "tag with spaces")
    finally:
        client.close()


def test_map_osv_severity_database_specific() -> None:
    assert map_osv_severity({"database_specific": {"severity": "LOW"}}) == Severity.LOW
    assert map_osv_severity({"database_specific": {"severity": "MODERATE"}}) == Severity.MEDIUM
    assert map_osv_severity({"database_specific": {"severity": "MEDIUM"}}) == Severity.MEDIUM
    assert map_osv_severity({"database_specific": {"severity": "HIGH"}}) == Severity.HIGH
    assert map_osv_severity({"database_specific": {"severity": "CRITICAL"}}) == Severity.CRITICAL


def test_map_osv_severity_cvss_fallbacks_and_default() -> None:
    # >= 9.0 -> CRITICAL
    assert (
        map_osv_severity({"severity": [{"type": "CVSS_V3", "score": 9.5}]})
        == Severity.CRITICAL
    )
    assert (
        map_osv_severity({"severity": [{"type": "CVSS_V3", "score": "9.0"}]})
        == Severity.CRITICAL
    )

    # >= 7.0 -> HIGH
    assert (
        map_osv_severity({"severity": [{"type": "CVSS_V3", "score": 8.1}]})
        == Severity.HIGH
    )
    assert (
        map_osv_severity({"severity": [{"type": "CVSS_V3", "score": 7.0}]})
        == Severity.HIGH
    )

    # >= 4.0 -> MEDIUM
    assert (
        map_osv_severity({"severity": [{"type": "CVSS_V3", "score": 5.4}]})
        == Severity.MEDIUM
    )
    assert (
        map_osv_severity({"severity": [{"type": "CVSS_V3", "score": 4.0}]})
        == Severity.MEDIUM
    )

    # < 4.0 -> LOW
    assert (
        map_osv_severity({"severity": [{"type": "CVSS_V3", "score": 3.9}]})
        == Severity.LOW
    )

    # Default when no severity present -> MEDIUM
    assert map_osv_severity({}) == Severity.MEDIUM


def test_query_osv_fixed_in_extraction_and_empty(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(
            200,
            json={
                "vulns": [
                    {
                        "id": "GHSA-1234-5678",
                        "summary": "Flaw in authentication",
                        "database_specific": {"severity": "HIGH"},
                        "affected": [
                            {
                                "ranges": [
                                    {
                                        "type": "ECOSYSTEM",
                                        "events": [
                                            {"introduced": "0"},
                                            {"fixed": "1.2.3"},
                                        ],
                                    },
                                    {
                                        "type": "GIT",
                                        "events": [
                                            {"fixed": "2.0.0"},
                                        ],
                                    },
                                ]
                            }
                        ],
                    }
                ]
            },
        )

    client = RegistryClient(cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler))
    try:
        vulns = query_osv(client, "PyPI", "requests", "1.0.0")
        assert len(vulns) == 1
        assert vulns[0].id == "GHSA-1234-5678"
        assert vulns[0].severity == Severity.HIGH
        assert vulns[0].fixed_in == ["1.2.3", "2.0.0"]
        assert vulns[0].summary == "Flaw in authentication"
    finally:
        client.close()

    # Empty vulns response
    client_empty = RegistryClient(
        cache_dir=tmp_path / "cache_empty",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    try:
        assert query_osv(client_empty, "npm", "express", "4.17.1") == []
    finally:
        client_empty.close()


def test_fetch_eol_and_newest_supported_cycle(tmp_path: Path) -> None:
    today = date(2026, 11, 1)

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://endoflife.date/api/python.json"
        return httpx.Response(
            200,
            json=[
                {
                    "cycle": "3.14",
                    "eol": False,  # never / active development
                    "latest": "3.14.0a1",
                    "releaseDate": "2025-10-01",
                },
                {
                    "cycle": "3.13",
                    "eol": "2029-10-31",  # future date -> not passed
                    "latest": "3.13.2",
                    "releaseDate": "2024-10-07",
                },
                {
                    "cycle": "3.8",
                    "eol": "2024-10-07",  # past date -> passed
                    "latest": "3.8.20",
                    "releaseDate": "2019-10-14",
                },
                {
                    "cycle": "2.7",
                    "eol": True,  # ended -> passed
                    "latest": "2.7.18",
                    "releaseDate": "2010-07-03",
                },
            ],
        )

    client = RegistryClient(cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler))
    try:
        cycles = fetch_eol(client, "python", today)
        assert len(cycles) == 4

        # 3.14: eol False -> eol is None, eol_passed is False
        c_314 = cycles[0]
        assert isinstance(c_314, EolCycle)
        assert c_314.cycle == "3.14"
        assert c_314.eol is None
        assert c_314.eol_passed is False

        # 3.13: future date -> eol_passed False
        c_313 = cycles[1]
        assert c_313.cycle == "3.13"
        assert c_313.eol == date(2029, 10, 31)
        assert c_313.eol_passed is False

        # 3.8: past date -> eol_passed True
        c_38 = cycles[2]
        assert c_38.cycle == "3.8"
        assert c_38.eol == date(2024, 10, 7)
        assert c_38.eol_passed is True

        # 2.7: eol True -> eol is None, eol_passed True
        c_27 = cycles[3]
        assert c_27.cycle == "2.7"
        assert c_27.eol is None
        assert c_27.eol_passed is True

        # newest_supported_cycle picks 3.14 (releaseDate 2025-10-01 > 2024-10-07)
        newest = newest_supported_cycle(cycles)
        assert newest is not None
        assert newest.cycle == "3.14"
    finally:
        client.close()


def test_fetch_eol_product_validation(tmp_path: Path) -> None:
    client = RegistryClient(cache_dir=tmp_path / "cache")
    try:
        for invalid in ("Bad/Product", "UPPERCASE", "with spaces", "", "a" * 60):
            with pytest.raises(ValidationFailure):
                fetch_eol(client, invalid, date.today())
    finally:
        client.close()
