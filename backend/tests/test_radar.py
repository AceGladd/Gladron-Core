"""Unit tests for TechRadar proactive dependency upgrade monitoring and maintenance module creation."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import LicensePolicy, SupplyChainPolicy
from app.core.enums import ModuleKind, ModuleStatus, ProposalStatus, Severity
from app.core.errors import ValidationFailure
from app.db.base import Base
from app.db.models_core import Module, Project
from app.db.models_ext import RuleProposal, UpdateProposal
from app.db.session import make_engine, make_session_factory
from app.memory.actor import UserActor
from app.memory.brain_store import make_brain_for
from app.memory.proposals import ProposalService
from app.techintel.radar import TechRadar
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.github import RepoInfo
from app.techintel.registries.npm import NpmPackage, NpmVersion
from app.techintel.registries.pypi import PypiFile, PypiProject, PypiRelease
from app.techintel.resolver import ResolveContext
from app.techintel.tech_lock import (
    Component,
    Source,
    TechLock,
    WindowsInfo,
    write_lock,
)

FIXED_NOW = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)
TEST_PID: Final[str] = "1234567890abcdef1234567890abcdef"


class FakeMetadataSource:
    """Configurable in-memory MetadataSource for TechRadar test cases."""

    def __init__(self) -> None:
        self.pypi_projects: dict[str, PypiProject] = {}
        self.npm_packages: dict[str, NpmPackage] = {}
        self.osv_vulns: dict[tuple[str, str, str], list[OsvVuln]] = {}
        self.repos: dict[str, RepoInfo] = {}
        self.transitive_counts: dict[tuple[str, str, str], int] = {}
        self.failing_pkgs: set[str] = set()

    def pypi(self, name: str) -> PypiProject | None:
        if name in self.failing_pkgs:
            raise RuntimeError(f"Simulated network error for PyPI package {name!r}")
        return self.pypi_projects.get(name)

    def npm(self, name: str) -> NpmPackage | None:
        if name in self.failing_pkgs:
            raise RuntimeError(f"Simulated network error for npm package {name!r}")
        return self.npm_packages.get(name)

    def osv(self, ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        return self.osv_vulns.get((ecosystem, name, version), [])

    def repo_for(self, project_urls: Mapping[str, str]) -> RepoInfo | None:
        for val in project_urls.values():
            if val in self.repos:
                return self.repos[val]
        return None

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        return self.transitive_counts.get((ecosystem, name, version))


def make_pypi_pkg(
    name: str,
    versions: Sequence[tuple[str, int]],
    *,
    license_str: str = "MIT",
) -> PypiProject:
    releases: dict[str, PypiRelease] = {}
    for ver, days_ago in versions:
        upload_time = FIXED_NOW - timedelta(days=days_ago)
        f = PypiFile(
            filename=f"{name}-{ver}-py3-none-any.whl",
            packagetype="bdist_wheel",
            upload_time=upload_time,
            yanked=False,
            sha256="abc",
        )
        releases[ver] = PypiRelease(version=ver, files=[f])

    latest_ver = versions[-1][0] if versions else "1.0.0"
    return PypiProject(
        name=name,
        summary="A test package",
        license=license_str,
        project_urls={},
        releases=releases,
        latest=latest_ver,
    )


def make_npm_pkg(
    name: str,
    versions: Sequence[tuple[str, int]],
    *,
    license_str: str = "MIT",
) -> NpmPackage:
    versions_map: dict[str, NpmVersion] = {}
    for ver, days_ago in versions:
        rel_date = FIXED_NOW - timedelta(days=days_ago)
        versions_map[ver] = NpmVersion(
            version=ver,
            released_at=rel_date,
            license=license_str,
        )

    latest_ver = versions[-1][0] if versions else "1.0.0"
    return NpmPackage(
        name=name,
        versions=versions_map,
        latest=latest_ver,
        maintainers=1,
    )


def make_test_lock(path: Path) -> TechLock:
    lock = TechLock(
        schema_=1,
        generated_at="2026-10-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=[
            Component(
                id="pkg-patch",
                kind="python-package",
                pinned="1.0.0",
                pinned_released_at="2026-09-01T00:00:00Z",
                latest_stable="1.0.0",
                latest_released_at="2026-09-01T00:00:00Z",
                status="CURRENT",
                eol_date=None,
                vulns=[],
                license="MIT",
                windows=WindowsInfo(binary_artifact=True, native_build_required=False),
                rejected_newer=[],
                sources=[
                    Source(
                        url="https://pypi.org/pkg-patch",
                        retrieved_at="2026-09-01T00:00:00Z",
                        sha256="s1",
                    )
                ],
                decision="initial seed",
                adr=None,
            ),
            Component(
                id="pkg-minor",
                kind="python-package",
                pinned="1.0.0",
                pinned_released_at="2026-09-01T00:00:00Z",
                latest_stable="1.0.0",
                latest_released_at="2026-09-01T00:00:00Z",
                status="CURRENT",
                eol_date=None,
                vulns=[],
                license="MIT",
                windows=WindowsInfo(binary_artifact=True, native_build_required=False),
                rejected_newer=[],
                sources=[
                    Source(
                        url="https://pypi.org/pkg-minor",
                        retrieved_at="2026-09-01T00:00:00Z",
                        sha256="s2",
                    )
                ],
                decision="initial seed",
                adr=None,
            ),
            Component(
                id="pkg-major",
                kind="npm-package",
                pinned="1.0.0",
                pinned_released_at="2026-09-01T00:00:00Z",
                latest_stable="1.0.0",
                latest_released_at="2026-09-01T00:00:00Z",
                status="CURRENT",
                eol_date=None,
                vulns=[],
                license="MIT",
                windows=WindowsInfo(binary_artifact=True, native_build_required=False),
                rejected_newer=[],
                sources=[
                    Source(
                        url="https://npmjs.org/pkg-major",
                        retrieved_at="2026-09-01T00:00:00Z",
                        sha256="s3",
                    )
                ],
                decision="initial seed",
                adr=None,
            ),
        ],
    )
    write_lock(path, lock)
    return lock


@pytest.fixture
def db_session_factory() -> Iterator[sessionmaker[Session]]:
    _ = (Project, Module, UpdateProposal, RuleProposal)
    engine = make_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        proj = Project(
            id=TEST_PID,
            name="Test Project",
            target_repo_path="/test",
        )
        session.add(proj)
        session.commit()
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def proposal_service(tmp_path: Path, db_session_factory: sessionmaker[Session]) -> ProposalService:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    brain_for = make_brain_for(projects_dir)
    return ProposalService(db_session_factory, brain_for=brain_for)


@pytest.fixture
def radar_env(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
    proposal_service: ProposalService,
) -> tuple[TechRadar, FakeMetadataSource, Path, list[str]]:
    lock_path = tmp_path / "tech-lock.json"
    make_test_lock(lock_path)

    metadata = FakeMetadataSource()
    refresh_calls: list[str] = []

    def on_refresh() -> None:
        refresh_calls.append("called")

    policy = SupplyChainPolicy(min_release_age_days=14)
    licenses = LicensePolicy(allowed=["MIT", "Apache-2.0"])

    def context_for(_pid: str) -> ResolveContext:
        return ResolveContext(policy=policy, licenses=licenses, python_version="3.11.0")

    radar = TechRadar(
        session_factory=db_session_factory,
        metadata=metadata,
        lock_path_for=lambda _pid: lock_path,
        context_for=context_for,
        proposals=proposal_service,
        ttl_s=86400.0,
        clock=lambda: FIXED_NOW,
        on_refresh=on_refresh,
    )
    return radar, metadata, lock_path, refresh_calls


def test_patch_minor_major_classification(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
) -> None:
    radar, metadata, _lock_path, _ = radar_env

    # pkg-patch: pinned 1.0.0, new 1.0.1 (30 days old)
    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 30)])
    # pkg-minor: pinned 1.0.0, new 1.1.0 (30 days old)
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60), ("1.1.0", 30)])
    # pkg-major: pinned 1.0.0, new 2.0.0 (30 days old)
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60), ("2.0.0", 30)])

    report = radar.refresh(TEST_PID, force=True)

    assert report.checked == 3
    assert len(report.findings) == 3

    by_id = {f.component_id: f for f in report.findings}
    assert by_id["pkg-patch"].severity == "PATCH"
    assert by_id["pkg-patch"].proposed == "1.0.1"

    assert by_id["pkg-minor"].severity == "MINOR"
    assert by_id["pkg-minor"].proposed == "1.1.0"

    assert by_id["pkg-major"].severity == "MAJOR"
    assert by_id["pkg-major"].proposed == "2.0.0"


def test_security_classification_when_current_pin_vulnerable(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
) -> None:
    radar, metadata, _lock_path, _ = radar_env

    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 30)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60)])

    # Current pin 1.0.0 has a vulnerability fixed in 1.0.1
    metadata.osv_vulns[("PyPI", "pkg-patch", "1.0.0")] = [
        OsvVuln(
            id="GHSA-test-vuln",
            severity=Severity.HIGH,
            fixed_in=["1.0.1"],
            summary="Remote code execution",
        )
    ]

    report = radar.refresh(TEST_PID, force=True)
    by_id = {f.component_id: f for f in report.findings}
    assert by_id["pkg-patch"].severity == "SECURITY"
    assert by_id["pkg-patch"].proposed == "1.0.1"


def test_eol_classification_when_current_pin_marked_eol(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
    tmp_path: Path,
) -> None:
    radar, metadata, lock_path, _ = radar_env

    lock = TechLock(
        schema_=1,
        generated_at="2026-10-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=[
            Component(
                id="pkg-patch",
                kind="python-package",
                pinned="1.0.0",
                pinned_released_at="2026-09-01T00:00:00Z",
                latest_stable="1.0.0",
                latest_released_at="2026-09-01T00:00:00Z",
                status="EOL",
                eol_date="2026-08-01",
                vulns=[],
                license="MIT",
                windows=WindowsInfo(binary_artifact=True, native_build_required=False),
                rejected_newer=[],
                sources=[
                    Source(
                        url="https://pypi.org/test",
                        retrieved_at="2026-09-01T00:00:00Z",
                        sha256="s1",
                    )
                ],
                decision="eol test",
                adr=None,
            )
        ],
    )
    write_lock(lock_path, lock)

    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 30)])
    report = radar.refresh(TEST_PID, force=True)

    assert len(report.findings) == 1
    assert report.findings[0].severity == "EOL"
    assert report.findings[0].proposed == "1.0.1"


def test_component_newest_release_in_cool_down_yields_no_finding(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
) -> None:
    radar, metadata, _lock_path, _ = radar_env

    # 1.0.1 released 5 days ago (< 14 days cool-down)
    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 5)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60)])

    report = radar.refresh(TEST_PID, force=True)
    assert not any(f.component_id == "pkg-patch" for f in report.findings)


def test_per_component_fetch_error_recorded_others_processed(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
) -> None:
    radar, metadata, _lock_path, _ = radar_env

    metadata.failing_pkgs.add("pkg-patch")
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60), ("1.1.0", 30)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60)])

    report = radar.refresh(TEST_PID, force=True)
    assert any("pkg-patch" in err for err in report.errors)
    assert any(f.component_id == "pkg-minor" for f in report.findings)


def test_ttl_caching_and_force(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
) -> None:
    radar, metadata, _lock_path, _ = radar_env

    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 30)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60)])

    rep1 = radar.refresh(TEST_PID)
    assert len(rep1.findings) == 1

    # Update metadata to add an upgrade for pkg-minor
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60), ("1.1.0", 30)])

    # Cached call returns initial findings
    rep2 = radar.refresh(TEST_PID, force=False)
    assert len(rep2.findings) == 1
    assert rep2.refreshed_at == rep1.refreshed_at

    # Forced refresh bypasses cache
    rep3 = radar.refresh(TEST_PID, force=True)
    assert len(rep3.findings) == 2


def test_proposals_created_once_and_not_duplicated_on_second_refresh(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
    db_session_factory: sessionmaker[Session],
) -> None:
    radar, metadata, _lock_path, _ = radar_env

    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 30)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60)])

    rep1 = radar.refresh(TEST_PID, force=True)
    assert len(rep1.findings) == 1
    prop_id1 = rep1.findings[0].update_proposal_id
    assert prop_id1 is not None

    with db_session_factory() as session:
        count_up = len(session.scalars(select(UpdateProposal)).all())
        count_rule = len(session.scalars(select(RuleProposal)).all())
        assert count_up == 1
        assert count_rule == 1

    rep2 = radar.refresh(TEST_PID, force=True)
    assert len(rep2.findings) == 1
    assert rep2.findings[0].update_proposal_id == prop_id1

    with db_session_factory() as session:
        count_up_after = len(session.scalars(select(UpdateProposal)).all())
        count_rule_after = len(session.scalars(select(RuleProposal)).all())
        assert count_up_after == 1
        assert count_rule_after == 1


def test_on_refresh_called_once_and_exception_swallowed(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
) -> None:
    radar, metadata, _lock_path, refresh_calls = radar_env

    def _failing_on_refresh() -> None:
        refresh_calls.append("failing")
        raise RuntimeError("Model catalog sync failed")

    radar.on_refresh = _failing_on_refresh
    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60)])

    report = radar.refresh(TEST_PID, force=True)
    assert report.checked == 3
    assert refresh_calls == ["failing"]


def test_lock_file_bytes_unchanged_after_refresh(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
) -> None:
    radar, metadata, lock_path, _ = radar_env

    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 30)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60), ("1.1.0", 30)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60), ("2.0.0", 30)])

    hash_before = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    radar.refresh(TEST_PID, force=True)
    hash_after = hashlib.sha256(lock_path.read_bytes()).hexdigest()

    assert hash_before == hash_after


@pytest.mark.asyncio
async def test_run_forever_runs_and_stops_on_event(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
) -> None:
    radar, metadata, _lock_path, _ = radar_env

    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60)])

    stop_event = asyncio.Event()
    call_count = 0

    def get_project_ids() -> Sequence[str | None]:
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            stop_event.set()
        return [TEST_PID]

    task = asyncio.create_task(
        radar.run_forever(
            get_project_ids,
            interval_s=0.01,
            stop=stop_event,
        )
    )

    await asyncio.wait_for(task, timeout=2.0)
    assert call_count >= 2


def test_create_maint_module_lifecycle(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
    db_session_factory: sessionmaker[Session],
) -> None:
    radar, metadata, _lock_path, _ = radar_env

    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 30)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60)])

    report = radar.refresh(TEST_PID, force=True)
    up_id = report.findings[0].update_proposal_id
    assert up_id is not None

    # 1. Non-UserActor rejected
    with pytest.raises(ValidationFailure, match="requires an authenticated UserActor"):
        radar.create_maint_module(TEST_PID, up_id, actor="not_an_actor")  # type: ignore[arg-type]  # type check workaround

    # 2. Authenticated user creates maint module
    actor = UserActor(name="alice", channel="api")
    mod_id = radar.create_maint_module(TEST_PID, up_id, actor=actor)

    with db_session_factory() as session:
        module = session.scalar(select(Module).where(Module.id == mod_id))
        assert module is not None
        assert module.kind == ModuleKind.MAINT
        assert module.status == ModuleStatus.READY
        assert module.title == "Update pkg-patch to 1.0.1"
        assert module.allowed_dependencies == ["pkg-patch"]
        assert module.risk_tags == ["maint", "patch"]
        assert "tech-lock.json" in module.allowed_paths

        # Proposal status marked APPROVED
        proposal = session.scalar(select(UpdateProposal).where(UpdateProposal.id == up_id))
        assert proposal is not None
        assert proposal.status == ProposalStatus.APPROVED

    # 3. Second call on already approved proposal raises ValidationFailure
    with pytest.raises(ValidationFailure, match="is not PENDING"):
        radar.create_maint_module(TEST_PID, up_id, actor=actor)


def test_refresh_aborts_promptly_on_request_cancel(
    radar_env: tuple[TechRadar, FakeMetadataSource, Path, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radar, metadata, lock_path, refresh_calls = radar_env

    metadata.pypi_projects["pkg-patch"] = make_pypi_pkg("pkg-patch", [("1.0.0", 60), ("1.0.1", 30)])
    metadata.pypi_projects["pkg-minor"] = make_pypi_pkg("pkg-minor", [("1.0.0", 60), ("1.1.0", 30)])
    metadata.npm_packages["pkg-major"] = make_npm_pkg("pkg-major", [("1.0.0", 60), ("2.0.0", 30)])

    orig_osv = metadata.osv
    osv_calls = 0

    def _cancelling_osv(ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        nonlocal osv_calls
        osv_calls += 1
        radar.request_cancel()
        return orig_osv(ecosystem, name, version)

    monkeypatch.setattr(metadata, "osv", _cancelling_osv)
    report = radar.refresh(TEST_PID, force=True)

    assert osv_calls == 1
    assert report.checked == 1
    assert any("cancelled during shutdown" in err for err in report.errors)
    assert not lock_path.with_name("radar_state.json").exists()
    assert refresh_calls == []
