"""Unit tests for dependency version resolution, policy checks, and upgrades."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from app.core.config import LicensePolicy, SupplyChainPolicy
from app.core.enums import Severity
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.npm import NpmPackage, NpmVersion
from app.techintel.registries.pypi import PypiFile, PypiProject, PypiRelease
from app.techintel.resolver import (
    Candidate,
    ResolveContext,
    Selection,
    candidates_from_npm,
    candidates_from_pypi,
    classify_update,
    eligible_upgrade,
    is_license_allowed,
    normalize_spdx,
    select_version,
)


def _make_context(
    *,
    min_release_age_days: int = 14,
    allow_prerelease: bool = False,
    max_vuln_severity: Severity = Severity.MEDIUM,
    allowed_licenses: Sequence[str] | None = None,
    review_licenses: Sequence[str] | None = None,
    python_version: str | None = "3.11",
) -> ResolveContext:
    policy = SupplyChainPolicy(
        min_release_age_days=min_release_age_days,
        allow_prerelease=allow_prerelease,
        max_vuln_severity=max_vuln_severity,
    )
    lic_args: dict[str, list[str]] = {}
    if allowed_licenses is not None:
        lic_args["allowed"] = list(allowed_licenses)
    if review_licenses is not None:
        lic_args["review"] = list(review_licenses)
    licenses = LicensePolicy(**lic_args)
    return ResolveContext(policy=policy, licenses=licenses, python_version=python_version)


def test_prerelease_skipped() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14, allow_prerelease=False)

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

    selection = select_version([cand_prerelease, cand_stable], context, now)

    assert selection.pinned == cand_stable
    assert selection.latest_stable == cand_stable
    assert selection.status == "CURRENT"
    assert ("2.0.0a1", "pre-release") in selection.rejected_newer


def test_yanked_skipped() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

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

    selection = select_version([cand_yanked, cand_stable], context, now)

    assert selection.pinned == cand_stable
    assert selection.latest_stable == cand_stable
    assert ("2.0.0", "yanked") in selection.rejected_newer


def test_5_day_old_newest_rejected_and_20_day_old_pinned() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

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

    selection = select_version([cand_new, cand_old], context, now)

    assert selection.pinned == cand_old
    assert selection.latest_stable == cand_new
    assert selection.status == "BEHIND_MAJOR"
    assert selection.rejected_newer == (("2.0.0", "released 5 days ago (< 14)"),)


def test_vulnerable_newest_rejected() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14, max_vuln_severity=Severity.MEDIUM)

    cand_vuln = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(Severity.HIGH,),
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

    selection = select_version([cand_vuln, cand_safe], context, now)

    assert selection.pinned == cand_safe
    assert ("2.0.0", "vulnerable: HIGH") in selection.rejected_newer


def test_source_only_newest_rejected() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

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

    selection = select_version([cand_src_only, cand_wheel], context, now)

    assert selection.pinned == cand_wheel
    assert ("2.0.0", "no windows binary") in selection.rejected_newer


def test_native_build_required_rejected() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

    cand_native = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=True,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    cand_pure = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=25),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_native, cand_pure], context, now)

    assert selection.pinned == cand_pure
    assert ("2.0.0", "native build required") in selection.rejected_newer


def test_status_classification_for_all_behind_levels() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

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
    assert select_version([c1, c2], context, now).status == "BEHIND_MAJOR"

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
    assert select_version([c_minor_new, c_minor_old], context, now).status == "BEHIND_MINOR"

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
    assert select_version([c_patch_new, c_patch_old], context, now).status == "BEHIND_PATCH"


def test_unparsable_version_ignored() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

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

    selection = select_version([cand_bad, cand_good], context, now)

    assert selection.pinned == cand_good
    assert selection.status == "CURRENT"
    assert "unparsable version: bad..version...99" in selection.notes


def test_npm_candidate_with_install_script_marked_native() -> None:
    pkg = NpmPackage(
        name="native-addon",
        versions={
            "1.0.0": NpmVersion(
                version="1.0.0",
                has_install_script=True,
                license="MIT",
                released_at=datetime(2026, 9, 1, tzinfo=UTC),
            ),
            "0.9.0": NpmVersion(
                version="0.9.0",
                has_install_script=False,
                license="MIT",
                released_at=datetime(2026, 8, 1, tzinfo=UTC),
            ),
        },
    )

    candidates = candidates_from_npm(pkg, {})
    cand_1 = next(c for c in candidates if c.version == "1.0.0")
    cand_0 = next(c for c in candidates if c.version == "0.9.0")

    assert cand_1.native_build_required is True
    assert cand_1.has_windows_artifact is False
    assert cand_0.native_build_required is False
    assert cand_0.has_windows_artifact is True


def test_empty_list_gives_none_and_unknown() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context()
    selection = select_version([], context, now)

    assert selection.pinned is None
    assert selection.latest_stable is None
    assert selection.rejected_newer == ()
    assert selection.status == "UNKNOWN"
    assert selection.needs_decision is False
    assert selection.notes == ()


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
    licenses = LicensePolicy(allowed=["MIT", "Apache-2.0"], review=[])
    assert is_license_allowed("MIT", licenses) is True
    assert is_license_allowed("GPL-3.0", licenses) is False
    assert is_license_allowed(None, licenses) is True
    assert is_license_allowed("MIT OR GPL-3.0", licenses) is True


def test_requires_python_rejection_for_dropping_python() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14, python_version="3.11")

    cand_new = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
        requires_python=">=3.12",
    )
    cand_old = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=30),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
        requires_python=">=3.9",
    )

    selection = select_version([cand_new, cand_old], context, now)

    assert selection.pinned == cand_old
    assert ("2.0.0", "requires python >=3.12") in selection.rejected_newer


def test_deprecated_release_rejected() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

    cand_deprecated = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
        deprecated=True,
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
        deprecated=False,
    )

    selection = select_version([cand_deprecated, cand_good], context, now)

    assert selection.pinned == cand_good
    assert ("2.0.0", "deprecated") in selection.rejected_newer


def test_license_in_review_accepted_with_note() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(
        min_release_age_days=14,
        allowed_licenses=["MIT"],
        review_licenses=["LGPL-3.0"],
    )

    cand_review = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="LGPL-3.0",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_review], context, now)

    assert selection.pinned == cand_review
    assert "license needs review: LGPL-3.0" in selection.notes


def test_unknown_license_accepted_with_note() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

    cand_unknown = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license=None,
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_unknown], context, now)

    assert selection.pinned == cand_unknown
    assert "license unknown" in selection.notes


def test_disallowed_license_rejected() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(
        min_release_age_days=14,
        allowed_licenses=["MIT"],
        review_licenses=[],
    )

    cand_disallowed = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="GPL-3.0",
        vuln_severities=(),
        eol=False,
    )
    cand_allowed = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=25),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    selection = select_version([cand_disallowed, cand_allowed], context, now)

    assert selection.pinned == cand_allowed
    assert ("2.0.0", "license not allowed") in selection.rejected_newer


def test_allow_prerelease_accepts_prerelease() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14, allow_prerelease=True)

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

    selection = select_version([cand_prerelease, cand_stable], context, now)

    assert selection.pinned == cand_prerelease
    assert selection.latest_stable == cand_stable


def test_released_at_missing_reason() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

    cand_no_date = Candidate(
        version="2.0.0",
        released_at=None,
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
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

    selection = select_version([cand_no_date, cand_safe], context, now)

    assert selection.pinned == cand_safe
    assert ("2.0.0", "release date unknown") in selection.rejected_newer


def test_major_bump_sets_needs_decision() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

    cand_major = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )
    cand_minor = Candidate(
        version="1.1.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
        vuln_severities=(),
        eol=False,
    )

    sel_major = select_version([cand_major], context, now, current_pinned="1.0.0")
    assert sel_major.needs_decision is True

    sel_minor = select_version([cand_minor], context, now, current_pinned="1.0.0")
    assert sel_minor.needs_decision is False

    sel_no_curr = select_version([cand_major], context, now, current_pinned=None)
    assert sel_no_curr.needs_decision is False


def test_classify_update() -> None:
    assert classify_update("1.2.3", "1.2.4") == "PATCH"
    assert classify_update("1.2.3", "1.3.0") == "MINOR"
    assert classify_update("1.9", "2.0") == "MAJOR"
    assert classify_update("2025.1", "2026.1") == "MAJOR"


def test_eligible_upgrade() -> None:
    cand = Candidate(
        version="1.2.3",
        released_at=None,
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
    )
    selection = Selection(
        pinned=cand,
        latest_stable=cand,
        rejected_newer=(),
        status="CURRENT",
    )

    assert eligible_upgrade(selection, "1.2.3") is None  # equal
    assert eligible_upgrade(selection, "1.2.4") is None  # older
    assert eligible_upgrade(selection, "1.2.0") == cand  # strictly newer
    assert eligible_upgrade(selection, None) == cand  # no current pin

    empty_sel = Selection(
        pinned=None,
        latest_stable=None,
        rejected_newer=(),
        status="UNKNOWN",
    )
    assert eligible_upgrade(empty_sel, "1.0.0") is None


def test_candidates_from_pypi_and_npm_mapping() -> None:
    # 1. PyPI mapping
    pypi_proj = PypiProject(
        name="my-lib",
        license="MIT",
        releases={
            "1.0.0": PypiRelease(
                version="1.0.0",
                files=[
                    PypiFile(
                        filename="my_lib-1.0.0-py3-none-any.whl",
                        packagetype="bdist_wheel",
                        upload_time=datetime(2026, 9, 1, 12, 0, tzinfo=UTC),
                        requires_python=">=3.10",
                    )
                ],
            ),
            "0.9.0": PypiRelease(
                version="0.9.0",
                files=[
                    PypiFile(
                        filename="my_lib-0.9.0.tar.gz",
                        packagetype="sdist",
                        upload_time=datetime(2026, 8, 1, 12, 0, tzinfo=UTC),
                        requires_python=">=3.10",
                    )
                ],
            ),
        },
    )
    vulns_pypi = {
        "0.9.0": [
            OsvVuln(
                id="GHSA-test-1",
                severity=Severity.HIGH,
                fixed_in=["1.0.0"],
                summary="High severity vulnerability in 0.9.0",
            )
        ]
    }

    candidates_py = candidates_from_pypi(pypi_proj, vulns_pypi, eol=True)
    c1 = next(c for c in candidates_py if c.version == "1.0.0")
    c0 = next(c for c in candidates_py if c.version == "0.9.0")

    assert c1.has_windows_artifact is True
    assert c1.native_build_required is False
    assert c1.license == "MIT"
    assert c1.vuln_severities == ()
    assert c1.eol is True
    assert c1.requires_python == ">=3.10"

    assert c0.has_windows_artifact is False
    assert c0.native_build_required is True
    assert c0.vuln_severities == (Severity.HIGH,)
    assert c0.eol is True

    # 2. NPM mapping
    npm_pkg = NpmPackage(
        name="my-npm-lib",
        versions={
            "2.0.0": NpmVersion(
                version="2.0.0",
                gypfile=True,
                deprecated=True,
                license="Apache-2.0",
                released_at=datetime(2026, 9, 1, tzinfo=UTC),
            ),
            "1.5.0": NpmVersion(
                version="1.5.0",
                gypfile=False,
                has_install_script=False,
                deprecated=False,
                license="MIT",
                released_at=datetime(2026, 8, 1, tzinfo=UTC),
            ),
        },
    )
    vulns_npm = {
        "2.0.0": [
            OsvVuln(
                id="GHSA-npm-1",
                severity=Severity.LOW,
                fixed_in=[],
                summary="Low severity in 2.0.0",
            )
        ]
    }

    candidates_npm = candidates_from_npm(npm_pkg, vulns_npm)
    n2 = next(c for c in candidates_npm if c.version == "2.0.0")
    n1 = next(c for c in candidates_npm if c.version == "1.5.0")

    assert n2.native_build_required is True
    assert n2.has_windows_artifact is False
    assert n2.deprecated is True
    assert n2.vuln_severities == (Severity.LOW,)
    assert n2.license == "Apache-2.0"
    assert n2.eol is False

    assert n1.native_build_required is False
    assert n1.has_windows_artifact is True
    assert n1.deprecated is False
    assert n1.vuln_severities == ()
    assert n1.license == "MIT"


def test_determinism() -> None:
    now = datetime(2026, 10, 28, tzinfo=UTC)
    context = _make_context(min_release_age_days=14)

    cand1 = Candidate(
        version="2.0.0",
        released_at=now - timedelta(days=2),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
    )
    cand2 = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=20),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
    )

    sel_a = select_version([cand1, cand2], context, now, current_pinned="0.9.0")
    sel_b = select_version([cand1, cand2], context, now, current_pinned="0.9.0")

    assert sel_a == sel_b
