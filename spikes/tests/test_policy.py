"""Unit tests for version selection policy, candidate parsing, and tech-lock schema."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema
import pytest

from spikes.techlock.policy import (
    Candidate,
    Policy,
    is_license_allowed,
    normalize_spdx,
    parse_npm_candidates,
    parse_pypi_candidates,
    select_version,
)

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "techlock" / "tech-lock.schema.json"


def test_schema_validates_minimal_lock_and_rejects_unknown_kind() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    minimal_lock = {
        "schema": 1,
        "generated_at": "2026-10-28T20:00:00Z",
        "policy_sha256": "abc123def456",
        "components": [
            {
                "id": "sample-pkg",
                "kind": "python-package",
                "pinned": "1.0.0",
                "pinned_released_at": "2026-10-01T00:00:00Z",
                "latest_stable": "1.0.0",
                "latest_released_at": "2026-10-01T00:00:00Z",
                "status": "CURRENT",
                "eol_date": None,
                "vulns": [],
                "license": "MIT",
                "windows": {
                    "binary_artifact": True,
                    "native_build_required": False,
                },
                "rejected_newer": [],
                "sources": [
                    {
                        "url": "https://pypi.org/pypi/sample-pkg/json",
                        "retrieved_at": "2026-10-28T20:00:00Z",
                        "sha256": "123456",
                    }
                ],
                "decision": "pinned by policy",
                "adr": None,
            }
        ],
    }

    # Should validate cleanly
    jsonschema.validate(instance=minimal_lock, schema=schema)

    # Invalid kind must be rejected
    invalid_lock = dict(minimal_lock)
    invalid_components = [dict(minimal_lock["components"][0])]
    invalid_components[0]["kind"] = "unknown-kind"
    invalid_lock["components"] = invalid_components

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=invalid_lock, schema=schema)


def test_prerelease_skipped() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    policy = Policy(min_release_age_days=14, allow_prerelease=False)

    cand_prerelease = Candidate(
        version="2.0.0a1",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    cand_stable = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=25),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_prerelease, cand_stable], policy, now)

    assert selection.pinned == cand_stable
    assert selection.latest_stable == cand_stable
    assert selection.status == "CURRENT"
    assert ("2.0.0a1", "pre-release") in selection.rejected_newer


def test_yanked_skipped() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    policy = Policy(min_release_age_days=14)

    cand_yanked = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=True,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    cand_stable = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=25),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_yanked, cand_stable], policy, now)

    assert selection.pinned == cand_stable
    assert selection.latest_stable == cand_stable
    assert ("2.0.0", "yanked") in selection.rejected_newer


def test_5_day_old_newest_rejected_and_20_day_old_pinned() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    policy = Policy(min_release_age_days=14)

    cand_new = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=5),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    cand_old = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_new, cand_old], policy, now)

    assert selection.pinned == cand_old
    assert selection.latest_stable == cand_new
    assert selection.status == "BEHIND_MAJOR"
    assert selection.rejected_newer == [("2.0.0", "released 5 days ago (< 14)")]


def test_vulnerable_newest_rejected() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    policy = Policy(min_release_age_days=14, max_severity_allowed="MEDIUM")

    cand_vuln = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=("HIGH",),
        eol=False,
    )
    cand_safe = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=25),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_vuln, cand_safe], policy, now)

    assert selection.pinned == cand_safe
    assert ("2.0.0", "vulnerable: HIGH") in selection.rejected_newer


def test_source_only_newest_rejected() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    policy = Policy(min_release_age_days=14)

    cand_src_only = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=False,
        native_build_required=True,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    cand_wheel = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=25),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_src_only, cand_wheel], policy, now)

    assert selection.pinned == cand_wheel
    assert ("2.0.0", "no windows binary") in selection.rejected_newer


def test_status_classification_for_all_behind_levels() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    policy = Policy(min_release_age_days=14)

    # BEHIND_MAJOR: 1.0.0 pinned, 2.0.0 latest_stable
    c1 = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=2),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    c2 = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=30),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    assert select_version([c1, c2], policy, now).status == "BEHIND_MAJOR"

    # BEHIND_MINOR: 1.1.0 pinned, 1.2.0 latest_stable
    c_minor_new = Candidate(
        version="1.2.0",
        released_at=now - timedelta(days=2),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    c_minor_old = Candidate(
        version="1.1.0",
        released_at=now - timedelta(days=30),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    assert select_version([c_minor_new, c_minor_old], policy, now).status == "BEHIND_MINOR"

    # BEHIND_PATCH: 1.1.1 pinned, 1.1.2 latest_stable
    c_patch_new = Candidate(
        version="1.1.2",
        released_at=now - timedelta(days=2),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    c_patch_old = Candidate(
        version="1.1.1",
        released_at=now - timedelta(days=30),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    assert select_version([c_patch_new, c_patch_old], policy, now).status == "BEHIND_PATCH"


def test_unparsable_version_ignored() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    policy = Policy(min_release_age_days=14)

    cand_bad = Candidate(
        version="bad..version...99",
        released_at=now - timedelta(days=30),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    cand_good = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=30),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_bad, cand_good], policy, now)

    assert selection.pinned == cand_good
    assert selection.status == "CURRENT"


def test_npm_candidate_with_install_script_marked_native() -> None:
    npm_json = {
        "versions": {
            "1.0.0": {
                "name": "native-addon",
                "version": "1.0.0",
                "scripts": {
                    "install": "node-gyp rebuild",
                },
                "license": "MIT",
            },
            "0.9.0": {
                "name": "native-addon",
                "version": "0.9.0",
                "license": "MIT",
            },
        },
        "time": {
            "1.0.0": "2026-09-01T00:00:00.000Z",
            "0.9.0": "2026-08-01T00:00:00.000Z",
        },
    }

    candidates = parse_npm_candidates(npm_json)
    cand_1 = next(c for c in candidates if c.version == "1.0.0")
    cand_0 = next(c for c in candidates if c.version == "0.9.0")

    assert cand_1.native_build_required is True
    assert cand_1.has_windows_artifact is False
    assert cand_0.native_build_required is False
    assert cand_0.has_windows_artifact is True


def test_empty_list_gives_none_and_unknown() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    policy = Policy()
    selection = select_version([], policy, now)

    assert selection.pinned is None
    assert selection.latest_stable is None
    assert selection.rejected_newer == []
    assert selection.status == "UNKNOWN"


def test_normalize_spdx_and_is_license_allowed() -> None:
    assert normalize_spdx("MIT License") == "MIT"
    assert normalize_spdx("Apache Software License") == "Apache-2.0"
    assert normalize_spdx("BSD License") == "BSD-3-Clause"
    assert normalize_spdx("PSF") == "PSF-2.0"
    assert normalize_spdx("ISC License (ISCL)") == "ISC"
    assert normalize_spdx("MPL 2.0") == "MPL-2.0"
    assert normalize_spdx("LGPLv3+") == "LGPL-3.0"
    assert normalize_spdx("LGPL-2.1-or-later") == "LGPL-2.1"

    # Fallback to classifiers when license is long prose
    prose = "This software is licensed under terms described in the full text of..." * 3
    assert normalize_spdx(prose, ["License :: OSI Approved :: MIT License"]) == "MIT"

    # Compound license
    assert normalize_spdx("MIT OR Apache-2.0") == "MIT OR Apache-2.0"

    # License allowed logic
    policy = Policy(allowed_licenses=frozenset({"MIT", "Apache-2.0"}))
    assert is_license_allowed("MIT", policy) is True
    assert is_license_allowed("GPL-3.0", policy) is False
    assert is_license_allowed(None, policy) is True  # Unknown noted in decision
    assert is_license_allowed("MIT OR GPL-3.0", policy) is True


def test_parse_pypi_candidates_filtering() -> None:
    pypi_json = {
        "info": {
            "license": "MIT",
        },
        "releases": {
            "1.0.0": [
                {
                    "filename": "mypkg-1.0.0-py3-none-any.whl",
                    "upload_time_iso_8601": "2026-09-01T12:00:00Z",
                    "requires_python": ">=3.9",
                    "yanked": False,
                }
            ],
            "0.9.0": [
                {
                    "filename": "mypkg-0.9.0.tar.gz",
                    "upload_time_iso_8601": "2026-08-01T12:00:00Z",
                    "requires_python": ">=3.9",
                    "yanked": False,
                }
            ],
            "0.8.0": [
                {
                    "filename": "mypkg-0.8.0-py3-none-any.whl",
                    "upload_time_iso_8601": "2026-07-01T12:00:00Z",
                    "requires_python": ">=3.12",  # Excludes target 3.11
                    "yanked": False,
                }
            ],
        },
    }

    candidates = parse_pypi_candidates(pypi_json, target_python="3.11")
    versions = [c.version for c in candidates]

    assert "1.0.0" in versions
    assert "0.9.0" in versions
    assert "0.8.0" not in versions  # Excluded by requires_python

    cand_1 = next(c for c in candidates if c.version == "1.0.0")
    assert cand_1.has_windows_artifact is True
    assert cand_1.native_build_required is False

    cand_0 = next(c for c in candidates if c.version == "0.9.0")
    assert cand_0.has_windows_artifact is False
    assert cand_0.native_build_required is True
