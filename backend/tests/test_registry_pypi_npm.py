"""Tests for PyPI and NPM registry adapters and payload parsers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.techintel.registries.base import RegistryClient, RegistryError
from app.techintel.registries.npm import fetch_npm, parse_npm
from app.techintel.registries.pypi import (
    PypiProject,
    fetch_pypi,
    parse_pypi,
)


def test_pypi_release_pure_wheel_and_sdist() -> None:
    data = {
        "info": {
            "name": "sample-pkg",
            "version": "1.0.0",
            "license": "MIT",
        },
        "releases": {
            "1.0.0": [
                {
                    "filename": "sample_pkg-1.0.0-py3-none-any.whl",
                    "packagetype": "bdist_wheel",
                    "upload_time_iso_8601": "2024-01-15T12:00:00Z",
                    "yanked": False,
                    "requires_python": ">=3.11",
                },
                {
                    "filename": "sample_pkg-1.0.0.tar.gz",
                    "packagetype": "sdist",
                    "upload_time_iso_8601": "2024-01-15T12:05:00Z",
                    "yanked": False,
                    "requires_python": ">=3.11",
                },
            ]
        },
    }
    project = parse_pypi(data)
    assert project.name == "sample-pkg"
    release = project.releases["1.0.0"]
    assert release.has_windows_artifact is True
    assert release.native_build_required is False
    assert release.requires_python == ">=3.11"

    wheel = release.files[0]
    assert wheel.is_wheel is True
    assert wheel.platform_tag == "any"
    assert wheel.is_windows_or_pure is True

    sdist = release.files[1]
    assert sdist.is_wheel is False
    assert sdist.platform_tag == ""
    assert sdist.is_windows_or_pure is False


def test_pypi_release_only_windows_wheels() -> None:
    data = {
        "info": {"name": "native-win", "version": "0.5.0"},
        "releases": {
            "0.5.0": [
                {
                    "filename": "native_win-0.5.0-cp312-cp312-win_amd64.whl",
                    "packagetype": "bdist_wheel",
                    "upload_time": "2024-02-01T08:00:00",
                    "yanked": False,
                }
            ]
        },
    }
    project = parse_pypi(data)
    rel = project.releases["0.5.0"]
    assert rel.has_windows_artifact is True
    assert rel.native_build_required is False
    assert rel.files[0].platform_tag == "win_amd64"
    assert rel.files[0].is_windows_or_pure is True


def test_pypi_release_manylinux_and_sdist_requires_native_build() -> None:
    data = {
        "info": {"name": "posix-only", "version": "2.0.0"},
        "releases": {
            "2.0.0": [
                {
                    "filename": "posix_only-2.0.0-cp312-cp312-manylinux2014_x86_64.whl",
                    "packagetype": "bdist_wheel",
                    "yanked": False,
                },
                {
                    "filename": "posix_only-2.0.0.tar.gz",
                    "packagetype": "sdist",
                    "yanked": False,
                },
            ]
        },
    }
    project = parse_pypi(data)
    rel = project.releases["2.0.0"]
    assert rel.has_windows_artifact is False
    assert rel.native_build_required is True


def test_pypi_sdist_only_requires_native_build() -> None:
    data = {
        "info": {"name": "source-pkg", "version": "0.1.0"},
        "releases": {
            "0.1.0": [
                {
                    "filename": "source_pkg-0.1.0.tar.gz",
                    "packagetype": "sdist",
                    "yanked": False,
                }
            ]
        },
    }
    project = parse_pypi(data)
    rel = project.releases["0.1.0"]
    assert rel.has_windows_artifact is False
    assert rel.native_build_required is True


def test_pypi_yanked_handling_all_vs_some() -> None:
    data = {
        "info": {"name": "yank-demo"},
        "releases": {
            "1.0.0": [
                {"filename": "a.whl", "packagetype": "bdist_wheel", "yanked": True},
                {"filename": "b.whl", "packagetype": "bdist_wheel", "yanked": False},
            ],
            "1.0.1": [
                {"filename": "c.whl", "packagetype": "bdist_wheel", "yanked": True},
                {"filename": "d.whl", "packagetype": "bdist_wheel", "yanked": True},
            ],
            "1.0.2": [],
        },
    }
    project = parse_pypi(data)
    # Some yanked -> release.yanked is False
    assert project.releases["1.0.0"].yanked is False
    # All yanked -> release.yanked is True
    assert project.releases["1.0.1"].yanked is True
    # Empty -> False
    assert project.releases["1.0.2"].yanked is False


def test_pypi_earliest_upload_time() -> None:
    data = {
        "info": {"name": "time-test"},
        "releases": {
            "1.0.0": [
                {
                    "filename": "a.whl",
                    "packagetype": "bdist_wheel",
                    "upload_time_iso_8601": "2024-03-10T15:30:00Z",
                },
                {
                    "filename": "b.tar.gz",
                    "packagetype": "sdist",
                    "upload_time_iso_8601": "2024-03-10T14:15:00Z",
                },
                {
                    "filename": "c.whl",
                    "packagetype": "bdist_wheel",
                    "upload_time_iso_8601": "2024-03-10T16:00:00Z",
                },
            ]
        },
    }
    project = parse_pypi(data)
    rel = project.releases["1.0.0"]
    expected = datetime(2024, 3, 10, 14, 15, 0, tzinfo=UTC)
    assert rel.released_at == expected


def test_pypi_classifier_license_mapping_and_approximate_note() -> None:
    # 1. License expression overrides all
    d1 = {
        "info": {
            "name": "pkg1",
            "license_expression": "Apache-2.0",
            "license": "MIT",
            "classifiers": ["License :: OSI Approved :: MIT License"],
        }
    }
    p1 = parse_pypi(d1)
    assert p1.license == "Apache-2.0"
    assert p1.license_note is None

    # 2. License field overrides classifiers
    d2 = {
        "info": {
            "name": "pkg2",
            "license": "BSD-3-Clause",
            "classifiers": ["License :: OSI Approved :: MIT License"],
        }
    }
    p2 = parse_pypi(d2)
    assert p2.license == "BSD-3-Clause"
    assert p2.license_note is None

    # 3. Classifiers mapped with approximate note: MIT
    d3 = {
        "info": {
            "name": "pkg3",
            "classifiers": ["License :: OSI Approved :: MIT License"],
        }
    }
    p3 = parse_pypi(d3)
    assert p3.license == "MIT"
    assert p3.license_note == "approximate from classifier"

    # 4. Classifiers mapped with approximate note: Apache Software License
    d4 = {
        "info": {
            "name": "pkg4",
            "classifiers": ["License :: OSI Approved :: Apache Software License"],
        }
    }
    p4 = parse_pypi(d4)
    assert p4.license == "Apache-2.0"
    assert p4.license_note == "approximate from classifier"

    # 5. Classifiers mapped with approximate note: BSD License
    d5 = {
        "info": {
            "name": "pkg5",
            "classifiers": ["License :: OSI Approved :: BSD License"],
        }
    }
    p5 = parse_pypi(d5)
    assert p5.license == "BSD-3-Clause"
    assert p5.license_note == "approximate from classifier"


def test_pypi_odd_versions_kept_as_strings() -> None:
    odd_versions = ["1.0.0.post1", "0.1b2", "2024.1.0-alpha", "3.0.0.dev0"]
    data = {
        "info": {"name": "odd-ver"},
        "releases": {v: [{"filename": f"pkg-{v}.tar.gz", "packagetype": "sdist"}] for v in odd_versions},
    }
    project = parse_pypi(data)
    for v in odd_versions:
        assert v in project.releases
        assert project.releases[v].version == v


def test_pypi_missing_urls_and_info_tolerated() -> None:
    project = parse_pypi({})
    assert isinstance(project, PypiProject)
    assert project.name == ""
    assert project.releases == {}
    assert project.summary is None
    assert project.license is None


def test_pypi_wrong_top_level_type_raises_registry_error() -> None:
    for invalid in (["list"], "string", 42, None):
        with pytest.raises(RegistryError) as exc_info:
            parse_pypi(invalid)
        assert exc_info.value.code == "REGISTRY_ERROR"


def test_fetch_pypi_success_and_404(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pypi/known/json":
            return httpx.Response(200, json={"info": {"name": "known", "version": "1.0.0"}})
        return httpx.Response(404, text="Not Found")

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path / "cache", transport=transport)
    try:
        # Known package -> PypiProject
        pkg = fetch_pypi(client, "known")
        assert pkg is not None
        assert pkg.name == "known"
        assert pkg.latest == "1.0.0"

        # Nonexistent package -> None
        missing = fetch_pypi(client, "nonexistent")
        assert missing is None
    finally:
        client.close()


def test_npm_install_scripts_detection() -> None:
    for script_name in ("preinstall", "install", "postinstall"):
        data = {
            "name": f"script-{script_name}",
            "versions": {
                "1.0.0": {
                    "version": "1.0.0",
                    "scripts": {script_name: "node setup.js"},
                }
            },
        }
        pkg = parse_npm(data)
        ver = pkg.versions["1.0.0"]
        assert ver.has_install_script is True
        assert ver.native_build_required is True

    # Benign scripts do not trigger install script detection
    data_benign = {
        "name": "benign-scripts",
        "versions": {
            "1.0.0": {
                "version": "1.0.0",
                "scripts": {"build": "tsc", "test": "vitest"},
            }
        },
    }
    pkg_benign = parse_npm(data_benign)
    assert pkg_benign.versions["1.0.0"].has_install_script is False
    assert pkg_benign.versions["1.0.0"].native_build_required is False


def test_npm_gypfile_flag() -> None:
    data = {
        "name": "gyp-pkg",
        "versions": {
            "1.0.0": {
                "version": "1.0.0",
                "gypfile": True,
            }
        },
    }
    pkg = parse_npm(data)
    ver = pkg.versions["1.0.0"]
    assert ver.gypfile is True
    assert ver.native_build_required is True


def test_npm_deprecated_flag() -> None:
    data = {
        "name": "dep-pkg",
        "versions": {
            "1.0.0": {
                "version": "1.0.0",
                "deprecated": "This package is no longer maintained",
            },
            "2.0.0": {
                "version": "2.0.0",
            },
        },
    }
    pkg = parse_npm(data)
    assert pkg.versions["1.0.0"].deprecated is True
    assert pkg.versions["2.0.0"].deprecated is False


def test_npm_dist_tags_latest_and_maintainers_count() -> None:
    data = {
        "name": "full-npm-pkg",
        "dist-tags": {"latest": "3.4.1", "beta": "4.0.0-beta.1"},
        "maintainers": [
            {"name": "alice", "email": "alice@example.com"},
            {"name": "bob", "email": "bob@example.com"},
        ],
        "repository": {"type": "git", "url": "https://github.com/org/repo"},
        "versions": {
            "3.4.1": {
                "version": "3.4.1",
                "license": "MIT",
                "dependencies": {"lodash": "^4.17.21", "debug": "^4.3.0"},
                "engines": {"node": ">=18"},
            }
        },
        "time": {
            "3.4.1": "2024-02-20T10:00:00.000Z",
        },
    }
    pkg = parse_npm(data)
    assert pkg.name == "full-npm-pkg"
    assert pkg.latest == "3.4.1"
    assert pkg.maintainers == 2
    assert pkg.repository_url == "https://github.com/org/repo"

    ver = pkg.versions["3.4.1"]
    assert ver.license == "MIT"
    assert ver.dependency_count == 2
    assert ver.engines == {"node": ">=18"}
    assert ver.released_at == datetime(2024, 2, 20, 10, 0, 0, tzinfo=UTC)


def test_npm_missing_time_tolerated() -> None:
    data = {
        "name": "no-time-pkg",
        "versions": {
            "1.0.0": {"version": "1.0.0"},
        },
    }
    pkg = parse_npm(data)
    assert pkg.versions["1.0.0"].released_at is None


def test_npm_wrong_top_level_type_raises_registry_error() -> None:
    for invalid in (["not", "dict"], 123, None, "string"):
        with pytest.raises(RegistryError) as exc_info:
            parse_npm(invalid)
        assert exc_info.value.code == "REGISTRY_ERROR"


def test_fetch_npm_scoped_url_encoding_and_404(tmp_path: Path) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        requested_urls.append(url_str)
        if url_str == "https://registry.npmjs.org/@scope%2Fpkg":
            return httpx.Response(
                200,
                json={
                    "name": "@scope/pkg",
                    "dist-tags": {"latest": "1.0.0"},
                    "versions": {"1.0.0": {"version": "1.0.0"}},
                },
            )
        return httpx.Response(404, text="Not Found")

    transport = httpx.MockTransport(handler)
    client = RegistryClient(cache_dir=tmp_path / "cache", transport=transport)
    try:
        # Scoped package -> encodes '/' as '%2F'
        pkg = fetch_npm(client, "@scope/pkg")
        assert pkg is not None
        assert pkg.name == "@scope/pkg"
        assert requested_urls[-1] == "https://registry.npmjs.org/@scope%2Fpkg"

        # 404 package -> None
        missing = fetch_npm(client, "missing-pkg")
        assert missing is None
        assert requested_urls[-1] == "https://registry.npmjs.org/missing-pkg"
    finally:
        client.close()
