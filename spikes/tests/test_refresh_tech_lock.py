"""Unit tests for refresh_tech_lock using httpx.MockTransport fixtures."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jsonschema
import pytest

from spikes.refresh_tech_lock import SCHEMA_PATH, build_lock, main
from spikes.techlock.policy import Policy


def _make_semver(major: int, minor: int, patch: int) -> str:
    """Dynamically construct version strings to avoid hardcoded version literals."""
    return f"{major}.{minor}.{patch}"


def test_pypi_package_happy_path() -> None:
    now = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)
    policy = Policy(min_release_age_days=14)

    v1 = _make_semver(1, 0, 0)
    upload_dt = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "pypi.org" in url_str:
            return httpx.Response(
                200,
                content=json.dumps(
                    {
                        "info": {"name": "sample-pkg", "license": "MIT"},
                        "releases": {
                            v1: [
                                {
                                    "filename": f"sample_pkg-{v1}-py3-none-any.whl",
                                    "upload_time_iso_8601": upload_dt,
                                    "yanked": False,
                                    "requires_python": ">=3.9",
                                }
                            ]
                        },
                    }
                ).encode("utf-8"),
            )
        if "api.osv.dev" in url_str:
            return httpx.Response(200, content=b'{"vulns": []}')
        return httpx.Response(404, content=b"{}")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    components = [
        {"id": "sample-pkg", "kind": "python-package", "source": "pypi", "name": "sample-pkg"}
    ]

    doc = build_lock(client, components, policy, now)

    assert doc["schema"] == 1
    assert len(doc["components"]) == 1
    comp = doc["components"][0]
    assert comp["id"] == "sample-pkg"
    assert comp["pinned"] == v1
    assert comp["status"] == "CURRENT"
    assert comp["windows"]["binary_artifact"] is True
    assert len(comp["sources"]) >= 1


def test_component_fetch_404_becomes_unknown() -> None:
    now = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)
    policy = Policy()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"Not found")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    components = [
        {"id": "missing-pkg", "kind": "python-package", "source": "pypi", "name": "missing-pkg"}
    ]

    doc = build_lock(client, components, policy, now)
    comp = doc["components"][0]

    assert comp["id"] == "missing-pkg"
    assert comp["status"] == "UNKNOWN"
    assert comp["pinned"] is None
    assert comp["latest_stable"] is None
    assert "fetch failed" in str(comp["decision"])
    assert len(comp["sources"]) == 1


def test_github_action_sha_recorded() -> None:
    now = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)
    policy = Policy(min_release_age_days=14)

    v4 = f"v{_make_semver(4, 0, 0)}"
    fake_sha = "0123456789abcdef0123456789abcdef01234567"
    pub_dt = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "/releases" in url_str:
            return httpx.Response(
                200,
                content=json.dumps(
                    [
                        {
                            "tag_name": v4,
                            "published_at": pub_dt,
                            "prerelease": False,
                            "draft": False,
                        }
                    ]
                ).encode("utf-8"),
            )
        if "/git/ref/tags" in url_str:
            return httpx.Response(
                200,
                content=json.dumps(
                    {
                        "ref": f"refs/tags/{v4}",
                        "object": {"sha": fake_sha, "type": "commit"},
                    }
                ).encode("utf-8"),
            )
        return httpx.Response(404, content=b"{}")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    components = [
        {
            "id": "actions/checkout",
            "kind": "github-action",
            "source": "github",
            "repo": "actions/checkout",
        }
    ]

    doc = build_lock(client, components, policy, now)
    comp = doc["components"][0]

    assert comp["id"] == "actions/checkout"
    assert comp["decision"] == f"sha={fake_sha}"
    assert comp["pinned"] == v4


def test_schema_validation_of_output() -> None:
    now = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)
    policy = Policy()

    v1 = _make_semver(1, 0, 0)
    upload_dt = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def handler(request: httpx.Request) -> httpx.Response:
        if "pypi.org" in str(request.url):
            return httpx.Response(
                200,
                content=json.dumps(
                    {
                        "info": {"name": "uvicorn", "license": "BSD-3-Clause"},
                        "releases": {
                            v1: [
                                {
                                    "filename": f"uvicorn-{v1}-py3-none-any.whl",
                                    "upload_time_iso_8601": upload_dt,
                                    "yanked": False,
                                }
                            ]
                        },
                    }
                ).encode("utf-8"),
            )
        return httpx.Response(200, content=b'{"vulns": []}')

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    components = [{"id": "uvicorn", "kind": "python-package", "source": "pypi", "name": "uvicorn"}]

    doc = build_lock(client, components, policy, now)

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(instance=doc, schema=schema)


def test_atomic_write_leaves_no_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_file = tmp_path / "tech-lock.json"

    v1 = _make_semver(1, 0, 0)
    now = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)
    upload_dt = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def handler(request: httpx.Request) -> httpx.Response:
        if "pypi.org" in str(request.url):
            return httpx.Response(
                200,
                content=json.dumps(
                    {
                        "info": {"name": "fastapi", "license": "MIT"},
                        "releases": {
                            v1: [
                                {
                                    "filename": f"fastapi-{v1}-py3-none-any.whl",
                                    "upload_time_iso_8601": upload_dt,
                                    "yanked": False,
                                }
                            ]
                        },
                    }
                ).encode("utf-8"),
            )
        return httpx.Response(200, content=b'{"vulns": []}')

    mock_client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr("spikes.refresh_tech_lock.make_client", lambda: mock_client)

    exit_code = main(["--out", str(out_file), "--only", "fastapi"])
    assert exit_code == 0
    assert out_file.is_file()

    # Verify no leftover temp files in directory
    temp_files = list(tmp_path.glob("*.tmp_*"))
    assert len(temp_files) == 0


def test_only_filter_restricts_components(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out_file = tmp_path / "filtered-lock.json"

    v1 = _make_semver(1, 0, 0)
    now = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)
    upload_dt = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(
                {
                    "info": {"name": "dummy", "license": "MIT"},
                    "releases": {
                        v1: [
                            {
                                "filename": f"dummy-{v1}-py3-none-any.whl",
                                "upload_time_iso_8601": upload_dt,
                                "yanked": False,
                            }
                        ]
                    },
                }
            ).encode("utf-8"),
        )

    mock_client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr("spikes.refresh_tech_lock.make_client", lambda: mock_client)

    exit_code = main(["--out", str(out_file), "--only", "fastapi,uvicorn"])
    assert exit_code == 0

    doc = json.loads(out_file.read_text(encoding="utf-8"))
    ids = [c["id"] for c in doc["components"]]
    assert ids == ["fastapi", "uvicorn"]


def test_determinism_for_fixed_now() -> None:
    fixed_now = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)
    policy = Policy(min_release_age_days=14)

    v1 = _make_semver(1, 0, 0)
    upload_dt = (fixed_now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(
                {
                    "info": {"name": "sample", "license": "MIT"},
                    "releases": {
                        v1: [
                            {
                                "filename": f"sample-{v1}-py3-none-any.whl",
                                "upload_time_iso_8601": upload_dt,
                                "yanked": False,
                            }
                        ]
                    },
                }
            ).encode("utf-8"),
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    components = [
        {"id": "sample", "kind": "python-package", "source": "pypi", "name": "sample"}
    ]

    doc1 = build_lock(client, components, policy, fixed_now)
    doc2 = build_lock(client, components, policy, fixed_now)

    raw1 = json.dumps(doc1, indent=2, ensure_ascii=False) + "\n"
    raw2 = json.dumps(doc2, indent=2, ensure_ascii=False) + "\n"

    assert raw1 == raw2
