"""Unit tests for dependency profile generation, typosquat detection, and risk verdicts."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

from app.core.config import LicensePolicy
from app.core.enums import Severity, Verdict
from app.techintel.dependency_profile import (
    ProfileInput,
    build_profile,
    levenshtein,
    load_popular_names,
    normalize_for_typosquat,
    typosquat_hits,
)
from app.techintel.registries.github import RepoInfo


def _make_licenses() -> LicensePolicy:
    return LicensePolicy(
        allowed=["MIT", "Apache-2.0", "BSD-3-Clause"],
        review=["LGPL-3.0", "GPL-3.0", "AGPL-3.0"],
    )


def test_levenshtein_cases() -> None:
    assert levenshtein("", "") == 0
    assert levenshtein("a", "") == 1
    assert levenshtein("", "b") == 1
    assert levenshtein("requests", "requests") == 0
    assert levenshtein("requests", "request") == 1
    assert levenshtein("requests", "requestss") == 1
    assert levenshtein("requests", "reqeusts") == 2
    assert levenshtein("kitten", "sitting") == 3


def test_normalization_confusables_and_variations() -> None:
    # 1. Re-quests: lowercased, dash preserved
    assert normalize_for_typosquat("Re-quests") == "re-quests"

    # 2. requests_ vs requests: underscore becomes dash
    assert normalize_for_typosquat("requests_") == "requests-"
    assert normalize_for_typosquat("requests") == "requests"

    # 3. reqeusts: lowercased, no confusables
    assert normalize_for_typosquat("reqeusts") == "reqeusts"

    # 4. requ3sts: '3' is not in confusables map (1->l, 0->o, rn->m),
    # so it remains 'requ3sts'. However, levenshtein distance to 'requests' is 1,
    # so typosquat_hits catches it with distance 1.
    assert normalize_for_typosquat("requ3sts") == "requ3sts"

    # 5. Confusables 1->l, 0->o, rn->m
    assert normalize_for_typosquat("r0bot") == "robot"
    assert normalize_for_typosquat("b1t") == "blt"
    assert normalize_for_typosquat("learn") == "leam"

    # 6. Scoped npm package
    assert normalize_for_typosquat("@scope/react") == "react"

    # 7. Repeated characters collapsed to one
    assert normalize_for_typosquat("reqqquessst") == "request"
    assert normalize_for_typosquat("graphifyy") == "graphify"


def test_typosquat_detection_and_trusted_bypass() -> None:
    popular = ["requests", "numpy", "pandas", "react", "express"]
    trusted = ["graphifyy", "internal-pkg"]

    # 1. Exact match against popular returns []
    assert typosquat_hits("requests", popular, trusted) == []
    assert typosquat_hits("Requests", popular, trusted) == []

    # 2. Name in trusted collection returns [] even if close to a popular name
    popular_with_graphify = ["graphify", *popular]
    assert typosquat_hits("graphifyy", popular_with_graphify, trusted) == []

    # 3. Transposed letters (reqeusts) distance <= 2
    hits = typosquat_hits("reqeusts", popular, trusted)
    assert hits == [("requests", 2)]

    # 4. Distance 0 when normalized forms are equal but raw names differ
    assert typosquat_hits("expresss", popular, trusted) == [("express", 0)]

    # 5. Confusable replacement creates distance 0 or 1
    # 'requestsl' has dist 1 from 'requests'
    assert typosquat_hits("requests1", popular, trusted) == [("requests", 1)]


def test_reject_rule_not_pinnable() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="some-pkg",
        ecosystem="pypi",
        license="MIT",
        pinnable=False,
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REJECT
    assert "not pinnable" in res.reasons
    assert any(e["kind"] == "pinnable" for e in res.evidence)


def test_reject_rule_unfixed_high_or_critical_vulnerability() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="vuln-pkg",
        ecosystem="pypi",
        license="MIT",
        vuln_severities=(Severity.HIGH,),
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REJECT
    assert "unfixed vulnerability: HIGH" in res.reasons
    assert any(e["kind"] == "vulnerability" for e in res.evidence)

    # CRITICAL takes precedence in label
    inp_crit = ProfileInput(
        name="crit-pkg",
        ecosystem="pypi",
        license="MIT",
        vuln_severities=(Severity.HIGH, Severity.CRITICAL),
    )
    res_crit = build_profile(inp_crit, licenses=_make_licenses(), popular=[], trusted=[], now=now)
    assert res_crit.verdict == Verdict.REJECT
    assert "unfixed vulnerability: CRITICAL" in res_crit.reasons


def test_reject_rule_disallowed_license() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="proprietary-pkg",
        ecosystem="pypi",
        license="Proprietary-Commercial",
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REJECT
    assert "license not allowed: Proprietary-Commercial" in res.reasons
    assert any(e["kind"] == "license" for e in res.evidence)


def test_reject_rule_typosquat_distance_one_or_zero() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="request",
        ecosystem="pypi",
        license="MIT",
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=["requests"], trusted=[], now=now)

    assert res.verdict == Verdict.REJECT
    assert "typosquat suspicion: request ~ requests (distance 1)" in res.reasons


def test_reject_rule_abandoned() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    old_release = now - timedelta(days=400)
    old_push = now - timedelta(days=400)

    # Case A: release > 365 days AND repo archived
    inp_archived = ProfileInput(
        name="abandoned-a",
        ecosystem="pypi",
        license="MIT",
        latest_release_at=old_release,
        repo=RepoInfo(
            full_name="org/abandoned-a",
            archived=True,
            pushed_at=now - timedelta(days=30),
            license_spdx="MIT",
            stars=10,
            default_branch="main",
        ),
    )
    res_a = build_profile(inp_archived, licenses=_make_licenses(), popular=[], trusted=[], now=now)
    assert res_a.verdict == Verdict.REJECT
    assert any(r.startswith("abandoned: last release") for r in res_a.reasons)

    # Case B: release > 365 days AND repo.pushed_at > 365 days
    inp_inactive = ProfileInput(
        name="abandoned-b",
        ecosystem="pypi",
        license="MIT",
        latest_release_at=old_release,
        repo=RepoInfo(
            full_name="org/abandoned-b",
            archived=False,
            pushed_at=old_push,
            license_spdx="MIT",
            stars=10,
            default_branch="main",
        ),
    )
    res_b = build_profile(inp_inactive, licenses=_make_licenses(), popular=[], trusted=[], now=now)
    assert res_b.verdict == Verdict.REJECT
    assert any(r.startswith("abandoned: last release") for r in res_b.reasons)


def test_review_rule_copyleft_gpl_and_no_autonomy_parameter() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="copyleft-lib",
        ecosystem="pypi",
        license="GPL-3.0",
        latest_release_at=now - timedelta(days=30),
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REVIEW
    assert "license needs review: GPL-3.0" in res.reasons

    # Invariant: autonomy modes cannot alter copyleft review requirement.
    # Assert build_profile has no autonomy parameter.
    sig = inspect.signature(build_profile)
    param_names = set(sig.parameters.keys())
    assert "autonomy_mode" not in param_names
    assert "autonomy" not in param_names


def test_review_rule_unknown_license() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="mystery-lib",
        ecosystem="pypi",
        license=None,
        latest_release_at=now - timedelta(days=30),
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REVIEW
    assert "license unknown" in res.reasons


def test_review_rule_has_install_script() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="script-lib",
        ecosystem="npm",
        license="MIT",
        has_install_script=True,
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REVIEW
    assert "has install script" in res.reasons


def test_review_rule_native_build_required() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="native-lib",
        ecosystem="pypi",
        license="MIT",
        native_build_required=True,
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REVIEW
    assert "native build required" in res.reasons


def test_review_rule_typosquat_distance_two() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="reqeusts",
        ecosystem="pypi",
        license="MIT",
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=["requests"], trusted=[], now=now)

    assert res.verdict == Verdict.REVIEW
    assert "typosquat suspicion: reqeusts ~ requests (distance 2)" in res.reasons


def test_review_rule_transitive_count_over_fifty() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="heavy-lib",
        ecosystem="npm",
        license="MIT",
        transitive_count=55,
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REVIEW
    assert "high transitive dependency count: 55" in res.reasons


def test_review_rule_single_maintainer_no_repo() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="solo-pkg",
        ecosystem="pypi",
        license="MIT",
        maintainers=1,
        repo=None,
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REVIEW
    assert "single maintainer with no repository" in res.reasons


def test_review_rule_repo_archived_without_abandonment() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="recently-archived",
        ecosystem="pypi",
        license="MIT",
        latest_release_at=now - timedelta(days=20),  # Not > 365 days
        repo=RepoInfo(
            full_name="org/recently-archived",
            archived=True,
            pushed_at=now - timedelta(days=5),
            license_spdx="MIT",
            stars=100,
            default_branch="main",
        ),
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    assert res.verdict == Verdict.REVIEW
    assert "repository archived" in res.reasons


def test_healthy_package_verdict_approve() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="requests",
        ecosystem="pypi",
        version="2.32.3",
        license="Apache-2.0",
        latest_release_at=now - timedelta(days=30),
        maintainers=5,
        repo=RepoInfo(
            full_name="psf/requests",
            archived=False,
            pushed_at=now - timedelta(days=10),
            license_spdx="Apache-2.0",
            stars=50000,
            default_branch="main",
        ),
        pinnable=True,
    )
    res = build_profile(inp, licenses=_make_licenses(), popular=["requests"], trusted=[], now=now)

    assert res.verdict == Verdict.APPROVE
    assert res.reasons == ()
    assert res.evidence == ()
    assert res.profile["age_days"] == 30
    assert res.profile["name"] == "requests"


def test_combined_reasons_stable_order() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    inp = ProfileInput(
        name="multi-flag-pkg",
        ecosystem="npm",
        license=None,
        has_install_script=True,
        native_build_required=True,
        transitive_count=60,
    )
    res1 = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)
    res2 = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    expected_order = (
        "license unknown",
        "has install script",
        "native build required",
        "high transitive dependency count: 60",
    )
    assert res1.reasons == expected_order
    assert res2.reasons == expected_order
    assert res1.verdict == Verdict.REVIEW


def test_profile_and_evidence_content() -> None:
    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)
    release_dt = datetime(2026, 10, 1, 0, 0, 0, tzinfo=UTC)
    repo = RepoInfo(
        full_name="user/repo",
        archived=False,
        pushed_at=datetime(2026, 10, 20, 0, 0, 0, tzinfo=UTC),
        license_spdx="MIT",
        stars=42,
        default_branch="master",
    )
    inp = ProfileInput(
        name="test-pkg",
        ecosystem="pypi",
        version="1.0.0",
        license="MIT",
        latest_release_at=release_dt,
        repo=repo,
        maintainers=3,
        vuln_severities=(),
        has_install_script=False,
        native_build_required=False,
        transitive_count=5,
        selection_notes=("note1", "note2"),
        pinnable=True,
    )

    res = build_profile(inp, licenses=_make_licenses(), popular=[], trusted=[], now=now)

    prof = res.profile
    assert prof["name"] == "test-pkg"
    assert prof["ecosystem"] == "pypi"
    assert prof["version"] == "1.0.0"
    assert prof["license"] == "MIT"
    assert prof["latest_release_at"] == "2026-10-01T00:00:00Z"
    assert prof["age_days"] == 31
    assert prof["selection_notes"] == ["note1", "note2"]

    repo_dict = prof["repo"]
    assert isinstance(repo_dict, dict)
    assert repo_dict["full_name"] == "user/repo"
    assert repo_dict["pushed_at"] == "2026-10-20T00:00:00Z"


def test_typosquat_check_toggle() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    # Name is 'request' (dist 1 to 'requests')
    inp = ProfileInput(
        name="request",
        ecosystem="pypi",
        license="MIT",
    )

    # When enabled -> REJECT
    res_enabled = build_profile(
        inp,
        licenses=_make_licenses(),
        popular=["requests"],
        trusted=[],
        now=now,
        typosquat_check=True,
    )
    assert res_enabled.verdict == Verdict.REJECT
    assert any("typosquat suspicion" in r for r in res_enabled.reasons)

    # When disabled -> APPROVE
    res_disabled = build_profile(
        inp,
        licenses=_make_licenses(),
        popular=["requests"],
        trusted=[],
        now=now,
        typosquat_check=False,
    )
    assert res_disabled.verdict == Verdict.APPROVE
    assert res_disabled.reasons == ()


def test_load_popular_names_from_file() -> None:
    names = load_popular_names()
    assert len(names) == 56
    assert "requests" in names
    assert "numpy" in names
    assert "react" in names
    assert "zustand" in names
