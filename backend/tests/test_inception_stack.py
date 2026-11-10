"""Unit and integration tests for inception stack challenger, multi-axis rating, and alternatives."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pytest

from app.core.config import LicensePolicy, SupplyChainPolicy
from app.core.enums import Severity, Verdict
from app.core.types import FrozenModel
from app.llm.inception_stack import (
    Alternatives,
    AxisAssessment,
    StackChallenger,
    TechMention,
    extract_mentions,
    gather_evidence,
    rate_axes,
    recommend,
)
from app.llm.types import LLMMessage
from app.techintel.dependency_profile import ProfileResult
from app.techintel.quarantine import QuarantineResult
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.github import RepoInfo
from app.techintel.registries.npm import NpmPackage
from app.techintel.registries.pypi import PypiFile, PypiProject, PypiRelease
from app.techintel.resolver import ResolveContext
from app.techintel.tech_lock import TechLock, write_lock


class FakeRouter:
    """Deterministic router fake simulating structured model responses."""

    def __init__(self, responses: list[FrozenModel] | None = None) -> None:
        self.responses: list[FrozenModel] = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    async def complete_structured(
        self,
        project_id: str,
        purpose: str,
        messages: Sequence[LLMMessage],
        schema_model: type[Any],
        **kwargs: Any,
    ) -> Any:
        self.calls.append({"project_id": project_id, "purpose": purpose, "messages": messages})
        if self.responses:
            return self.responses.pop(0)
        raise RuntimeError(f"Unexpected complete_structured call for {schema_model}")


class FakeMetadata:
    """In-memory registry and advisory data source matching MetadataSource protocol."""

    def __init__(self) -> None:
        self.pypi_store: dict[str, PypiProject] = {}
        self.npm_store: dict[str, NpmPackage] = {}
        self.osv_store: dict[tuple[str, str, str], list[OsvVuln]] = {}
        self.transitive_store: dict[tuple[str, str, str], int] = {}

    def pypi(self, name: str) -> PypiProject | None:
        return self.pypi_store.get(name.lower())

    def npm(self, name: str) -> NpmPackage | None:
        return self.npm_store.get(name.lower())

    def osv(self, ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        return list(self.osv_store.get((ecosystem, name.lower(), version), []))

    def repo_for(self, urls: Mapping[str, str | None]) -> RepoInfo | None:
        return RepoInfo(
            full_name="org/repo",
            stars=500,
            archived=False,
            pushed_at=datetime(2026, 1, 1, tzinfo=UTC),
            default_branch="main",
            license_spdx="MIT",
        )

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        return self.transitive_store.get((ecosystem, name.lower(), version), 5)


class FakeQuarantine:
    """Mock quarantine sandbox recording runs and returning deterministic outcomes."""

    def __init__(self) -> None:
        self.runs: list[tuple[str, str, str]] = []
        self.preset_results: dict[tuple[str, str, str], QuarantineResult] = {}

    def run(self, ecosystem: str, name: str, version: str) -> QuarantineResult:
        self.runs.append((ecosystem, name, version))
        key = (ecosystem, name, version)
        if key in self.preset_results:
            return self.preset_results[key]
        return QuarantineResult(
            ok=True,
            ecosystem=ecosystem,
            name=name,
            version=version,
            installed_size_bytes=5 * 1024 * 1024,
            native_build_detected=False,
            install_scripts_detected=False,
            import_ok=True,
            duration_s=0.5,
            log_excerpt="clean installation",
            reasons=(),
        )


class FakeFlow:
    """Minimal dependency flow provider satisfying StackChallenger requirements."""

    def __init__(self) -> None:
        self.licenses = LicensePolicy(
            allowed=["MIT", "Apache-2.0", "BSD-3-Clause"],
            review=["GPL-3.0"],
        )
        self.popular: list[str] = ["fastapi", "pydantic", "pure-lib"]

    def context_for(self, project_id: str | None) -> ResolveContext:
        return ResolveContext(
            policy=SupplyChainPolicy(min_release_age_days=0),
            licenses=self.licenses,
            python_version="3.11",
        )


def _file_sha256(path: Path) -> str:
    """Compute sha256 checksum of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_pypi_pure_project(name: str, version: str = "1.0.0") -> PypiProject:
    """Create a healthy pure-python PyPI project fixture."""
    wheel_file = PypiFile(
        filename=f"{name}-{version}-py3-none-any.whl",
        packagetype="bdist_wheel",
        upload_time=datetime(2026, 1, 1, tzinfo=UTC),
        yanked=False,
    )
    rel = PypiRelease(version=version, files=[wheel_file])
    return PypiProject(
        name=name,
        summary=f"A healthy library {name}",
        license="MIT",
        releases={version: rel},
        latest=version,
    )


def _make_pypi_native_project(name: str, version: str = "1.0.0") -> PypiProject:
    """Create a native-build (sdist only) PyPI project fixture."""
    sdist_file = PypiFile(
        filename=f"{name}-{version}.tar.gz",
        packagetype="sdist",
        upload_time=datetime(2026, 1, 1, tzinfo=UTC),
        yanked=False,
    )
    rel = PypiRelease(version=version, files=[sdist_file])
    return PypiProject(
        name=name,
        summary=f"Native compilation library {name}",
        license="MIT",
        releases={version: rel},
        latest=version,
    )


@pytest.mark.asyncio
async def test_extract_mentions_anti_hallucination_and_dedup() -> None:
    """Verify that extract_mentions drops fabricated quotes and deduplicates by lowercase name."""
    spec_text = (
        "Our architecture uses FastAPI for HTTP routing, Pydantic for schemas, and PostgreSQL for storage."
    )

    from app.llm.inception_stack import TechMentionExtraction

    response_mentions = [
        TechMention(name="FastAPI", kind="framework", ecosystem="pypi", source_quote="FastAPI"),
        TechMention(name="fastapi", kind="framework", ecosystem="pypi", source_quote="FastAPI for HTTP"),
        TechMention(name="Pydantic", kind="library", ecosystem="pypi", source_quote="Pydantic for schemas"),
        TechMention(
            name="PostgreSQL",
            kind="database",
            ecosystem="other",
            source_quote="PostgreSQL for storage",
        ),
        TechMention(name="Django", kind="framework", ecosystem="pypi", source_quote="Django REST framework"),
    ]
    fake_router = FakeRouter([TechMentionExtraction(mentions=response_mentions)])

    mentions = await extract_mentions(fake_router, "proj1", spec_text)  # type: ignore[arg-type]  # type check workaround

    names = [m.name for m in mentions]
    assert "FastAPI" in names or "fastapi" in names
    assert len([n for n in names if n.lower() == "fastapi"]) == 1
    assert "Pydantic" in names
    assert "PostgreSQL" in names
    # Fabricated Django mention must be dropped
    assert "Django" not in names


@pytest.mark.asyncio
async def test_extract_mentions_max_60_cap() -> None:
    """Verify that extract_mentions caps at 60 items even if model returns more."""
    spec_tokens = [f"item{i}" for i in range(100)]
    spec_text = " ".join(spec_tokens)

    from app.llm.inception_stack import TechMentionExtraction

    lots_of_mentions = [
        TechMention(name=f"item{i}", kind="library", ecosystem="pypi", source_quote=f"item{i}")
        for i in range(80)
    ]
    fake_router = FakeRouter([TechMentionExtraction(mentions=lots_of_mentions)])

    mentions = await extract_mentions(fake_router, "proj1", spec_text)  # type: ignore[arg-type]  # type check workaround
    assert len(mentions) == 60


def test_rate_axes_matrix() -> None:
    """Verify the deterministic decision matrix for all four risk axes."""
    # 1. Operational overhead
    mention_redis = TechMention(name="redis", kind="service", ecosystem="other", source_quote="redis")
    ops_desktop, _, _, _ = rate_axes(
        mention=mention_redis,
        profile=None,
        quarantine=None,
        local_desktop_app=True,
    )
    assert ops_desktop.rating == "HIGH"
    assert "local desktop" in ops_desktop.rationale

    ops_server, _, _, _ = rate_axes(
        mention=mention_redis,
        profile=None,
        quarantine=None,
        local_desktop_app=False,
    )
    assert ops_server.rating == "MEDIUM"

    mention_lib = TechMention(name="requests", kind="library", ecosystem="pypi", source_quote="requests")
    ops_lib, _, _, _ = rate_axes(
        mention=mention_lib,
        profile=None,
        quarantine=None,
        local_desktop_app=True,
    )
    assert ops_lib.rating == "LOW"

    mention_tool = TechMention(name="custom-cli", kind="tool", ecosystem="other", source_quote="custom-cli")
    ops_tool, _, _, _ = rate_axes(
        mention=mention_tool,
        profile=None,
        quarantine=None,
        local_desktop_app=True,
    )
    assert ops_tool.rating == "UNKNOWN"

    # 2. Windows compatibility
    native_q = QuarantineResult(
        ok=True,
        ecosystem="pypi",
        name="pkg",
        version="1.0",
        installed_size_bytes=1000,
        native_build_detected=True,
        install_scripts_detected=False,
        import_ok=True,
        duration_s=1.0,
        log_excerpt="",
        reasons=(),
    )
    _, win_native, _, _ = rate_axes(
        mention=mention_lib,
        profile=None,
        quarantine=native_q,
        local_desktop_app=True,
    )
    assert win_native.rating == "HIGH"

    scripts_q = QuarantineResult(
        ok=True,
        ecosystem="npm",
        name="pkg",
        version="1.0",
        installed_size_bytes=1000,
        native_build_detected=False,
        install_scripts_detected=True,
        import_ok=True,
        duration_s=1.0,
        log_excerpt="",
        reasons=(),
    )
    _, win_scripts, _, _ = rate_axes(
        mention=mention_lib,
        profile=None,
        quarantine=scripts_q,
        local_desktop_app=True,
    )
    assert win_scripts.rating == "MEDIUM"

    ok_q = QuarantineResult(
        ok=True,
        ecosystem="pypi",
        name="pkg",
        version="1.0",
        installed_size_bytes=1000,
        native_build_detected=False,
        install_scripts_detected=False,
        import_ok=True,
        duration_s=1.0,
        log_excerpt="",
        reasons=(),
    )
    _, win_ok, _, _ = rate_axes(
        mention=mention_lib,
        profile=None,
        quarantine=ok_q,
        local_desktop_app=True,
    )
    assert win_ok.rating == "LOW"

    _, win_unk, _, _ = rate_axes(
        mention=mention_lib,
        profile=None,
        quarantine=None,
        local_desktop_app=True,
    )
    assert win_unk.rating == "UNKNOWN"

    # 3. Attack surface
    prof_vuln = ProfileResult(
        verdict=Verdict.REJECT,
        reasons=("critical vulnerability detected",),
        profile={"vuln_severities": ["CRITICAL"]},
        evidence=(),
    )
    _, _, att_vuln, _ = rate_axes(
        mention=mention_lib,
        profile=prof_vuln,
        quarantine=None,
        local_desktop_app=True,
    )
    assert att_vuln.rating == "HIGH"

    prof_review = ProfileResult(
        verdict=Verdict.REVIEW,
        reasons=("transitive count > 50",),
        profile={"transitive_count": 65},
        evidence=(),
    )
    _, _, att_review, _ = rate_axes(
        mention=mention_lib,
        profile=prof_review,
        quarantine=None,
        local_desktop_app=True,
    )
    assert att_review.rating == "MEDIUM"

    prof_approve = ProfileResult(
        verdict=Verdict.APPROVE,
        reasons=(),
        profile={},
        evidence=(),
    )
    _, _, att_approve, _ = rate_axes(
        mention=mention_lib,
        profile=prof_approve,
        quarantine=None,
        local_desktop_app=True,
    )
    assert att_approve.rating == "LOW"

    # 4. Footprint (size boundaries)
    # < 10 MB -> LOW
    q_low = QuarantineResult(
        ok=True,
        ecosystem="pypi",
        name="p",
        version="1",
        installed_size_bytes=9 * 1024 * 1024,
        native_build_detected=False,
        install_scripts_detected=False,
        import_ok=True,
        duration_s=1,
        log_excerpt="",
        reasons=(),
    )
    _, _, _, foot_low = rate_axes(mention=mention_lib, profile=None, quarantine=q_low, local_desktop_app=True)
    assert foot_low.rating == "LOW"

    # 10 MB exactly -> MEDIUM
    q_boundary_10 = QuarantineResult(
        ok=True,
        ecosystem="pypi",
        name="p",
        version="1",
        installed_size_bytes=10 * 1024 * 1024,
        native_build_detected=False,
        install_scripts_detected=False,
        import_ok=True,
        duration_s=1,
        log_excerpt="",
        reasons=(),
    )
    _, _, _, foot_10 = rate_axes(
        mention=mention_lib,
        profile=None,
        quarantine=q_boundary_10,
        local_desktop_app=True,
    )
    assert foot_10.rating == "MEDIUM"

    # 100 MB exactly -> HIGH
    q_boundary_100 = QuarantineResult(
        ok=True,
        ecosystem="pypi",
        name="p",
        version="1",
        installed_size_bytes=100 * 1024 * 1024,
        native_build_detected=False,
        install_scripts_detected=False,
        import_ok=True,
        duration_s=1,
        log_excerpt="",
        reasons=(),
    )
    _, _, _, foot_100 = rate_axes(
        mention=mention_lib,
        profile=None,
        quarantine=q_boundary_100,
        local_desktop_app=True,
    )
    assert foot_100.rating == "HIGH"


def test_recommend_decision_logic() -> None:
    """Verify recommendation rules for keep, consider_alternative, and replace."""
    low = AxisAssessment(rating="LOW", rationale="low")
    med = AxisAssessment(rating="MEDIUM", rationale="med")
    high = AxisAssessment(rating="HIGH", rationale="high")
    unk = AxisAssessment(rating="UNKNOWN", rationale="unk")

    # Replace on REJECT verdict
    prof_reject = ProfileResult(verdict=Verdict.REJECT, reasons=("untrusted",), profile={}, evidence=())
    assert recommend(low, low, low, low, prof_reject) == "replace"

    # Replace on Windows compat HIGH
    assert recommend(low, high, low, low, None) == "replace"

    # Replace on ops HIGH and attack HIGH
    assert recommend(high, low, high, low, None) == "replace"

    # Consider alternative on ops HIGH alone
    assert recommend(high, low, low, low, None) == "consider_alternative"

    # Consider alternative on footprint HIGH alone
    assert recommend(low, low, low, high, None) == "consider_alternative"

    # Consider alternative on REVIEW verdict
    prof_review = ProfileResult(verdict=Verdict.REVIEW, reasons=("audit",), profile={}, evidence=())
    assert recommend(low, low, low, low, prof_review) == "consider_alternative"

    # Keep on clean axes
    prof_approve = ProfileResult(verdict=Verdict.APPROVE, reasons=(), profile={}, evidence=())
    assert recommend(low, low, low, low, prof_approve) == "keep"
    assert recommend(med, low, med, low, prof_approve) == "keep"
    assert recommend(unk, low, low, unk, None) == "keep"


@pytest.mark.asyncio
async def test_stack_challenger_end_to_end_and_alternatives(tmp_path: Path) -> None:
    """End-to-end challenge test: service, healthy lib, and native-build lib with filtered alternatives."""
    spec = (
        "We need redis for caching session data. "
        "We will use pure-lib for calculations. "
        "We also require native-lib for low-level hashing."
    )

    metadata = FakeMetadata()
    quarantine = FakeQuarantine()
    flow = FakeFlow()

    # Setup PyPI fixtures
    metadata.pypi_store["pure-lib"] = _make_pypi_pure_project("pure-lib")
    metadata.pypi_store["native-lib"] = _make_pypi_native_project("native-lib")

    # Setup alternative candidates for native-lib
    metadata.pypi_store["good-alt"] = _make_pypi_pure_project("good-alt")
    bad_alt_proj = _make_pypi_pure_project("bad-alt")
    metadata.pypi_store["bad-alt"] = bad_alt_proj
    # Inject critical vulnerability to force REJECT for bad-alt
    metadata.osv_store[("PyPI", "bad-alt", "1.0.0")] = [
        OsvVuln(
            id="OSV-TEST-1",
            severity=Severity.CRITICAL,
            fixed_in=[],
            summary="Remote execution flaw",
        )
    ]

    from app.llm.inception_stack import TechMentionExtraction

    extraction = TechMentionExtraction(
        mentions=[
            TechMention(name="redis", kind="service", ecosystem="other", source_quote="redis for caching"),
            TechMention(
                name="pure-lib",
                kind="library",
                ecosystem="pypi",
                source_quote="pure-lib for calculations",
            ),
            TechMention(
                name="native-lib",
                kind="library",
                ecosystem="pypi",
                source_quote="native-lib for low-level",
            ),
        ]
    )

    # Responses:
    # 1. Extraction response
    # 2. Alternatives for redis (consider_alternative)
    # 3. Alternatives for native-lib (replace)
    alts_redis = Alternatives(names=["valkey", "in-memory-cache"])
    alts_native = Alternatives(names=["good-alt", "bad-alt"])

    fake_router = FakeRouter([extraction, alts_redis, alts_native])

    lock_file = tmp_path / "tech-lock.json"
    dummy_lock = TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=[],
    )
    write_lock(lock_file, dummy_lock)
    initial_lock_sha = _file_sha256(lock_file)

    challenger = StackChallenger(
        router=fake_router,  # type: ignore[arg-type]  # type check workaround
        flow=flow,  # type: ignore[arg-type]  # type check workaround
        metadata=metadata,
        quarantine=quarantine,  # type: ignore[arg-type]  # type check workaround
        local_desktop_app=True,
    )

    # 1. Run with deep=False -> quarantine should never be called
    report = await challenger.challenge("proj1", spec, deep=False)

    assert len(quarantine.runs) == 0
    # No tech lock was modified
    assert _file_sha256(lock_file) == initial_lock_sha

    report_map = {a.name: a for a in report.assessments}

    # Redis: local desktop -> ops HIGH -> consider_alternative
    assert report_map["redis"].recommendation == "consider_alternative"
    assert report_map["redis"].ops_overhead.rating == "HIGH"
    assert "valkey" in report_map["redis"].alternatives

    # pure-lib: healthy -> keep
    assert report_map["pure-lib"].recommendation == "keep"
    assert report_map["pure-lib"].alternatives == []

    # native-lib: sdist only -> win HIGH -> replace
    assert report_map["native-lib"].recommendation == "replace"
    assert report_map["native-lib"].windows_compat.rating == "HIGH"
    # Alternative verification must drop 'bad-alt' due to REJECT verdict
    assert "good-alt" in report_map["native-lib"].alternatives
    assert "bad-alt" not in report_map["native-lib"].alternatives

    # Notes must record redis since ecosystem=other has no registry data
    assert any("redis" in note for note in report.notes)


@pytest.mark.asyncio
async def test_deep_quarantine_invocation() -> None:
    """Verify that deep=True invokes quarantine for non-rejected packages."""
    spec = "We will use pure-lib for calculations."

    metadata = FakeMetadata()
    quarantine = FakeQuarantine()
    flow = FakeFlow()

    metadata.pypi_store["pure-lib"] = _make_pypi_pure_project("pure-lib")

    from app.llm.inception_stack import TechMentionExtraction

    extraction = TechMentionExtraction(
        mentions=[
            TechMention(
                name="pure-lib",
                kind="library",
                ecosystem="pypi",
                source_quote="pure-lib for calculations",
            )
        ]
    )
    fake_router = FakeRouter([extraction])

    challenger = StackChallenger(
        router=fake_router,  # type: ignore[arg-type]  # type check workaround
        flow=flow,  # type: ignore[arg-type]  # type check workaround
        metadata=metadata,
        quarantine=quarantine,  # type: ignore[arg-type]  # type check workaround
        local_desktop_app=True,
    )

    report = await challenger.challenge("proj1", spec, deep=True)
    assert len(report.assessments) == 1
    assert len(quarantine.runs) == 1
    assert quarantine.runs[0] == ("pypi", "pure-lib", "1.0.0")


def test_gather_evidence_direct() -> None:
    """Verify gather_evidence helper function directly without tech lock mutations."""
    metadata = FakeMetadata()
    quarantine = FakeQuarantine()
    context = ResolveContext(
        policy=SupplyChainPolicy(min_release_age_days=0),
        licenses=LicensePolicy(allowed=["MIT"], review=[]),
        python_version="3.11",
    )
    licenses = LicensePolicy(allowed=["MIT"], review=[])
    popular = ["pure-lib"]

    metadata.pypi_store["pure-lib"] = _make_pypi_pure_project("pure-lib")

    prof, quar, note = gather_evidence(
        name="pure-lib",
        ecosystem="pypi",
        metadata=metadata,
        context=context,
        licenses=licenses,
        popular=popular,
        quarantine=quarantine,  # type: ignore[arg-type]  # type check workaround
        deep=True,
    )
    assert prof is not None
    assert prof.verdict == Verdict.APPROVE
    assert quar is not None
    assert quar.ok is True
    assert note is None

    # Missing package
    missing_prof, missing_quar, missing_note = gather_evidence(
        name="nonexistent-pkg",
        ecosystem="pypi",
        metadata=metadata,
        context=context,
        licenses=licenses,
        popular=popular,
        quarantine=quarantine,  # type: ignore[arg-type]  # type check workaround
        deep=True,
    )
    assert missing_prof is None
    assert missing_quar is None
    assert missing_note is not None
    assert "not found in PyPI registry" in missing_note
