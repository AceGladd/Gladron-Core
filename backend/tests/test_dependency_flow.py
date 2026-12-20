"""Unit tests for dependency proposal workflow, reputation profiling, quarantine, and locking."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import LicensePolicy, SupplyChainPolicy
from app.core.enums import Verdict
from app.core.errors import ExecError, ValidationFailure
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import DependencyProfile
from app.db.session import make_engine, make_session_factory
from app.techintel.flow import (
    DependencyDecision,
    DependencyFlow,
    ExclusiveLock,
)
from app.techintel.quarantine import Quarantine, QuarantineResult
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
    load_lock,
    write_lock,
)

FIXED_NOW = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)


class FakeMetadataSource:
    """Configurable in-memory MetadataSource for deterministic testing."""

    def __init__(self) -> None:
        self.pypi_projects: dict[str, PypiProject] = {}
        self.npm_packages: dict[str, NpmPackage] = {}
        self.osv_vulns: dict[tuple[str, str, str], list[OsvVuln]] = {}
        self.repos: dict[str, RepoInfo] = {}
        self.transitive_counts: dict[tuple[str, str, str], int] = {}

    def pypi(self, name: str) -> PypiProject | None:
        return self.pypi_projects.get(name)

    def npm(self, name: str) -> NpmPackage | None:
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


class FakeQuarantine(Quarantine):
    """Stub-free quarantine simulation recording execution calls."""

    def __init__(self, *, default_ok: bool = True, default_reasons: Sequence[str] = ()) -> None:
        super().__init__(root=Path(), base_python=Path())
        self.default_ok = default_ok
        self.default_reasons = tuple(default_reasons)
        self.calls: list[tuple[str, str, str]] = []
        self.specific_results: dict[tuple[str, str, str], QuarantineResult] = {}

    def set_result(
        self,
        ecosystem: str,
        name: str,
        version: str,
        *,
        ok: bool,
        reasons: Sequence[str] = (),
        installed_size: int = 2048,
        log_excerpt: str = "Fake quarantine output",
    ) -> None:
        self.specific_results[(ecosystem, name, version)] = QuarantineResult(
            ok=ok,
            ecosystem=ecosystem,
            name=name,
            version=version,
            installed_size_bytes=installed_size if ok else None,
            native_build_detected=not ok,
            install_scripts_detected=False,
            import_ok=ok,
            duration_s=0.2,
            log_excerpt=log_excerpt,
            reasons=tuple(reasons),
        )

    def run(
        self,
        ecosystem: Literal["pypi", "npm"],
        name: str,
        version: str,
        *,
        import_name: str | None = None,
    ) -> QuarantineResult:
        _ = import_name
        self.calls.append((ecosystem, name, version))
        key = (ecosystem, name, version)
        if key in self.specific_results:
            return self.specific_results[key]
        return QuarantineResult(
            ok=self.default_ok,
            ecosystem=ecosystem,
            name=name,
            version=version,
            installed_size_bytes=1024 if self.default_ok else None,
            native_build_detected=not self.default_ok,
            install_scripts_detected=False,
            import_ok=self.default_ok,
            duration_s=0.1,
            log_excerpt="OK" if self.default_ok else "Quarantine check failed",
            reasons=self.default_reasons,
        )


class FakeAlternativesHook:
    """Configurable alternatives provider for hook testing."""

    def __init__(self, suggestions: Sequence[str] = ()) -> None:
        self.suggestions = list(suggestions)

    def suggest(
        self,
        name: str,
        ecosystem: str,
        purpose: str,
        reasons: Sequence[str],
    ) -> list[str]:
        return list(self.suggestions)


def make_pypi_pkg(
    name: str,
    version: str = "1.0.0",
    *,
    license_str: str = "MIT",
    released_days_ago: int = 30,
    wheel_tag: str = "py3-none-any",
) -> PypiProject:
    upload_time = FIXED_NOW - timedelta(days=released_days_ago)
    file_obj = PypiFile(
        filename=f"{name}-{version}-{wheel_tag}.whl",
        packagetype="bdist_wheel",
        upload_time=upload_time,
        yanked=False,
        sha256="abc12345",
    )
    rel = PypiRelease(version=version, files=[file_obj])
    return PypiProject(
        name=name,
        summary="A test package",
        license=license_str,
        project_urls={"Homepage": f"https://github.com/test/{name}"},
        releases={version: rel},
        latest=version,
    )


def make_npm_pkg(
    name: str,
    version: str = "1.0.0",
    *,
    license_str: str = "MIT",
    released_days_ago: int = 30,
    has_install_script: bool = False,
) -> NpmPackage:
    rel_date = FIXED_NOW - timedelta(days=released_days_ago)
    ver = NpmVersion(
        version=version,
        released_at=rel_date,
        license=license_str,
        has_install_script=has_install_script,
    )
    return NpmPackage(
        name=name,
        versions={version: ver},
        latest=version,
        maintainers=2,
        repository_url=f"https://github.com/test/{name}",
    )


def make_initial_lock(path: Path) -> TechLock:
    lock = TechLock(
        schema_=1,
        generated_at="2026-10-01T00:00:00Z",
        policy_sha256="a" * 64,
        components=[
            Component(
                id="existing-pkg",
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
                        url="https://pypi.org/pypi/existing-pkg/1.0.0/json",
                        retrieved_at="2026-09-01T00:00:00Z",
                        sha256="def456",
                    )
                ],
                decision="initial component",
                adr=None,
            )
        ],
    )
    write_lock(path, lock)
    return lock


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    _ = Project
    engine = make_engine(tmp_path / "dep_flow.sqlite3")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        proj = Project(
            id="proj-1",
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
def test_setup(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook]:
    lock_path = tmp_path / "tech-lock.json"
    make_initial_lock(lock_path)

    metadata = FakeMetadataSource()
    quarantine = FakeQuarantine(default_ok=True)
    alts_hook = FakeAlternativesHook()

    policy = SupplyChainPolicy(min_release_age_days=14)
    licenses = LicensePolicy(
        allowed=["MIT", "Apache-2.0", "BSD-3-Clause"],
        review=["GPL-3.0", "LGPL-3.0"],
    )

    def context_for(_pid: str | None) -> ResolveContext:
        return ResolveContext(policy=policy, licenses=licenses, python_version="3.11.0")

    flow = DependencyFlow(
        session_factory=db_session_factory,
        metadata=metadata,
        quarantine=quarantine,
        lock_path_for=lambda _pid: lock_path,
        context_for=context_for,
        licenses=licenses,
        popular=["requests", "numpy", "pandas", "react", "express"],
        alternatives=alts_hook,
        clock=lambda: FIXED_NOW,
    )
    return flow, metadata, quarantine, lock_path, alts_hook


def test_already_locked_returns_immediate_approval(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, _metadata, quarantine, _lock_path, _alts = test_setup

    decision = flow.propose(
        "proj-1",
        name="existing-pkg",
        ecosystem="pypi",
        purpose="Already present utility",
    )

    assert decision.approved is True
    assert decision.already_locked is True
    assert decision.needs_human is False
    assert decision.pinned == "1.0.0"
    assert decision.verdict == Verdict.APPROVE
    assert decision.reasons == ()
    assert decision.profile_id is None
    assert len(quarantine.calls) == 0


def test_unknown_package_rejected(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
    db_session_factory: sessionmaker[Session],
) -> None:
    flow, _metadata, quarantine, _lock_path, _alts = test_setup

    decision = flow.propose(
        "proj-1",
        name="ghost-package",
        ecosystem="pypi",
        purpose="Missing package",
    )

    assert decision.approved is False
    assert decision.already_locked is False
    assert decision.needs_human is False
    assert decision.verdict == Verdict.REJECT
    assert decision.reasons == ("package not found in registry",)
    assert decision.profile_id is not None
    assert len(quarantine.calls) == 0

    with db_session_factory() as session:
        row = session.scalar(select(DependencyProfile).where(DependencyProfile.id == decision.profile_id))
        assert row is not None
        assert row.verdict == Verdict.REJECT
        assert row.name == "ghost-package"


def test_unpinnable_cool_down_rejected(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, metadata, quarantine, _lock_path, _alts = test_setup

    metadata.pypi_projects["too-fresh"] = make_pypi_pkg("too-fresh", released_days_ago=5)

    decision = flow.propose(
        "proj-1",
        name="too-fresh",
        ecosystem="pypi",
        purpose="Too recently released",
    )

    assert decision.approved is False
    assert decision.verdict == Verdict.REJECT
    assert any("cool-down" in r or "days ago" in r for r in decision.reasons)
    assert len(quarantine.calls) == 0


def test_copyleft_review_needs_human(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
    db_session_factory: sessionmaker[Session],
) -> None:
    flow, metadata, quarantine, _lock_path, _alts = test_setup

    metadata.pypi_projects["copyleft-lib"] = make_pypi_pkg(
        "copyleft-lib",
        license_str="GPL-3.0",
        released_days_ago=30,
    )

    decision = flow.propose(
        "proj-1",
        name="copyleft-lib",
        ecosystem="pypi",
        purpose="Copyleft licensed library",
    )

    assert decision.approved is False
    assert decision.needs_human is True
    assert decision.verdict == Verdict.REVIEW
    assert any("license" in r.lower() for r in decision.reasons)
    assert len(quarantine.calls) == 0

    with db_session_factory() as session:
        row = session.scalar(select(DependencyProfile).where(DependencyProfile.id == decision.profile_id))
        assert row is not None
        assert row.verdict == Verdict.REVIEW


def test_typosquat_distance_one_rejected(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, metadata, quarantine, _lock_path, _alts = test_setup

    metadata.pypi_projects["requ3sts"] = make_pypi_pkg("requ3sts", released_days_ago=30)

    decision = flow.propose(
        "proj-1",
        name="requ3sts",
        ecosystem="pypi",
        purpose="Typosquat probe",
    )

    assert decision.approved is False
    assert decision.verdict == Verdict.REJECT
    assert any("typosquat" in r.lower() for r in decision.reasons)
    assert len(quarantine.calls) == 0


def test_quarantine_failure_rejected(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, metadata, quarantine, lock_path, _alts = test_setup

    metadata.pypi_projects["broken-lib"] = make_pypi_pkg("broken-lib", released_days_ago=30)
    quarantine.set_result(
        "pypi",
        "broken-lib",
        "1.0.0",
        ok=False,
        reasons=["native build failed during install"],
    )

    decision = flow.propose(
        "proj-1",
        name="broken-lib",
        ecosystem="pypi",
        purpose="Broken native compilation",
    )

    assert decision.approved is False
    assert decision.verdict == Verdict.REJECT
    assert "native build failed during install" in decision.reasons

    lock = load_lock(lock_path)
    assert lock.get("broken-lib") is None


def test_success_pypi_happy_path(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
    db_session_factory: sessionmaker[Session],
) -> None:
    flow, metadata, quarantine, lock_path, _alts = test_setup

    metadata.pypi_projects["super-tool"] = make_pypi_pkg(
        "super-tool",
        version="2.1.0",
        license_str="MIT",
        released_days_ago=40,
    )

    decision = flow.propose(
        "proj-1",
        name="super-tool",
        ecosystem="pypi",
        purpose="CLI utilities",
    )

    assert decision.approved is True
    assert decision.needs_human is False
    assert decision.verdict == Verdict.APPROVE
    assert decision.pinned == "2.1.0"
    assert decision.profile_id is not None
    assert len(quarantine.calls) == 1

    lock = load_lock(lock_path)
    comp = lock.get("super-tool")
    assert comp is not None
    assert comp.pinned == "2.1.0"
    assert comp.kind == "python-package"
    assert comp.license == "MIT"
    assert len(comp.sources) == 1
    assert "pypi.org" in comp.sources[0].url

    with db_session_factory() as session:
        row = session.scalar(select(DependencyProfile).where(DependencyProfile.id == decision.profile_id))
        assert row is not None
        assert row.verdict == Verdict.APPROVE
        assert row.name == "super-tool"


def test_success_npm_happy_path(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, metadata, quarantine, lock_path, _alts = test_setup

    metadata.npm_packages["lodash"] = make_npm_pkg(
        "lodash",
        version="4.17.21",
        license_str="MIT",
        released_days_ago=100,
    )

    decision = flow.propose(
        "proj-1",
        name="lodash",
        ecosystem="npm",
        purpose="General utility helpers",
    )

    assert decision.approved is True
    assert decision.needs_human is False
    assert decision.verdict == Verdict.APPROVE
    assert decision.pinned == "4.17.21"
    assert len(quarantine.calls) == 1

    lock = load_lock(lock_path)
    comp = lock.get("lodash")
    assert comp is not None
    assert comp.kind == "npm-package"
    assert comp.pinned == "4.17.21"
    assert "npmjs.org" in comp.sources[0].url


def test_alternatives_from_fake_hook_and_max_5_cap(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, metadata, _quarantine, _lock_path, alts_hook = test_setup

    metadata.pypi_projects["alt-good"] = make_pypi_pkg("alt-good", released_days_ago=30)
    metadata.pypi_projects["alt-reject"] = make_pypi_pkg(
        "alt-reject",
        license_str="GPL-3.0",
        released_days_ago=30,
    )
    for i in range(3, 8):
        metadata.pypi_projects[f"alt-{i}"] = make_pypi_pkg(f"alt-{i}", released_days_ago=30)

    alts_hook.suggestions = [
        "alt-good",
        "alt-reject",
        "alt-3",
        "alt-4",
        "alt-5",
        "alt-6",
        "alt-7",
    ]

    decision = flow.propose(
        "proj-1",
        name="bad-package-missing",
        ecosystem="pypi",
        purpose="Failing package to prompt alternatives",
    )

    assert decision.approved is False
    assert len(decision.alternatives) == 5

    first = decision.alternatives[0]
    assert first.name == "alt-good"
    assert first.verified is True
    assert first.reason == "approved by policy"

    second = decision.alternatives[1]
    assert second.name == "alt-reject"
    assert second.verified is False


def test_module_allows_mismatch_needs_human(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, metadata, _quarantine, lock_path, _alts = test_setup

    metadata.pypi_projects["clean-pkg"] = make_pypi_pkg("clean-pkg", released_days_ago=30)

    decision = flow.propose(
        "proj-1",
        name="clean-pkg",
        ecosystem="pypi",
        purpose="Module allowed check",
        module_allows=["different-declared-pkg"],
    )

    assert decision.approved is False
    assert decision.needs_human is True
    assert "not declared in the module's allowed_dependencies" in decision.reasons

    lock = load_lock(lock_path)
    assert lock.get("clean-pkg") is None


def test_lock_write_failure_raises_exec_error(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow, metadata, _quarantine, _lock_path, _alts = test_setup

    metadata.pypi_projects["write-fail-pkg"] = make_pypi_pkg("write-fail-pkg", released_days_ago=30)

    def _failing_write_lock(_path: Path, _lock: TechLock) -> None:
        raise OSError("Disk write failed: permission denied")

    monkeypatch.setattr("app.techintel.flow.write_lock", _failing_write_lock)

    with pytest.raises(ExecError, match="Failed to update tech-lock"):
        flow.propose(
            "proj-1",
            name="write-fail-pkg",
            ecosystem="pypi",
            purpose="Testing disk error handling",
        )


def test_persisted_evidence_includes_quarantine_result(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
    db_session_factory: sessionmaker[Session],
) -> None:
    flow, metadata, quarantine, _lock_path, _alts = test_setup

    metadata.pypi_projects["evidence-good"] = make_pypi_pkg("evidence-good", released_days_ago=30)
    dec_good = flow.propose(
        "proj-1",
        name="evidence-good",
        ecosystem="pypi",
        purpose="Evidence audit ok",
    )
    assert dec_good.profile_id is not None

    with db_session_factory() as session:
        stmt_good = select(DependencyProfile).where(DependencyProfile.id == dec_good.profile_id)
        row_good = session.scalar(stmt_good)
        assert row_good is not None
        q_item = next((item for item in row_good.evidence_json if item.get("kind") == "quarantine"), None)
        assert q_item is not None
        assert q_item.get("ok") is True
        assert q_item.get("installed_size_bytes") == 1024

    metadata.pypi_projects["evidence-bad"] = make_pypi_pkg("evidence-bad", released_days_ago=30)
    quarantine.set_result("pypi", "evidence-bad", "1.0.0", ok=False, reasons=["smoke test timed out"])

    dec_bad = flow.propose(
        "proj-1",
        name="evidence-bad",
        ecosystem="pypi",
        purpose="Evidence audit fail",
    )
    assert dec_bad.profile_id is not None

    with db_session_factory() as session:
        row_bad = session.scalar(select(DependencyProfile).where(DependencyProfile.id == dec_bad.profile_id))
        assert row_bad is not None
        q_bad_item = next((item for item in row_bad.evidence_json if item.get("kind") == "quarantine"), None)
        assert q_bad_item is not None
        assert q_bad_item.get("ok") is False
        assert q_bad_item.get("reasons") == ["smoke test timed out"]


def test_concurrent_proposals_thread_safety(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, metadata, _quarantine, lock_path, _alts = test_setup

    metadata.pypi_projects["concurrent-pkg"] = make_pypi_pkg("concurrent-pkg", released_days_ago=30)

    decisions: list[DependencyDecision] = []
    errors: list[Exception] = []

    def _worker() -> None:
        try:
            d = flow.propose(
                "proj-1",
                name="concurrent-pkg",
                ecosystem="pypi",
                purpose="Concurrency test",
            )
            decisions.append(d)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)

    t1.start()
    t2.start()

    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert not errors
    assert len(decisions) == 2
    assert all(d.approved for d in decisions)

    lock = load_lock(lock_path)
    comp = lock.get("concurrent-pkg")
    assert comp is not None
    assert comp.pinned == "1.0.0"


def test_exclusive_lock_timeout(tmp_path: Path) -> None:
    lock_file = tmp_path / "test.lock"

    fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        lock = ExclusiveLock(lock_file, timeout_s=0.1, poll_interval_s=0.02)
        with pytest.raises(ExecError, match="Timed out acquiring exclusive lock"), lock:
            _held = True
    finally:
        os.close(fd)
        lock_file.unlink(missing_ok=True)


def test_validation_failure_on_invalid_inputs(
    test_setup: tuple[DependencyFlow, FakeMetadataSource, FakeQuarantine, Path, FakeAlternativesHook],
) -> None:
    flow, _metadata, _quarantine, _lock_path, _alts = test_setup

    with pytest.raises(ValidationFailure, match="Invalid package or entity name"):
        flow.propose("proj-1", name="bad name with spaces!", ecosystem="pypi", purpose="test")

    with pytest.raises(ValidationFailure, match="Unsupported ecosystem"):
        flow.propose("proj-1", name="valid-name", ecosystem="ruby", purpose="test")  # type: ignore[arg-type]  # type check workaround
