"""Unit and integration tests for TechIntel API endpoints, auth, and validation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.techintel import build_techintel_router
from app.core.auth import TokenAuth
from app.core.config import LicensePolicy, Settings, SupplyChainPolicy
from app.core.enums import Severity, Verdict
from app.db.base import Base
from app.db.models_core import Module, Project
from app.db.models_ext import DependencyProfile, TechComponent
from app.db.session import make_engine, make_session_factory
from app.main import create_app
from app.memory.brain_store import make_brain_for
from app.memory.proposals import ProposalService
from app.techintel.flow import DependencyFlow
from app.techintel.quarantine import Quarantine, QuarantineResult
from app.techintel.radar import TechRadar
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.github import RepoInfo
from app.techintel.registries.npm import NpmPackage
from app.techintel.registries.pypi import PypiFile, PypiProject, PypiRelease
from app.techintel.resolver import ResolveContext
from app.techintel.tech_lock import Component, Source, TechLock, WindowsInfo, write_lock

PID: Final[str] = "1234567890abcdef1234567890abcdef"


class FakeMetadataSource:
    """Configurable in-memory metadata source for testing."""

    def __init__(self) -> None:
        self.pypi_projects: dict[str, PypiProject] = {}
        self.npm_packages: dict[str, NpmPackage] = {}
        self.osv_vulns: dict[tuple[str, str, str], list[OsvVuln]] = {}
        self.repos: dict[str, RepoInfo] = {}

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
        return 0


class FakeQuarantine(Quarantine):
    """Stub-free quarantine mock."""

    def __init__(self) -> None:
        super().__init__(root=Path(), base_python=Path())

    def run(
        self,
        ecosystem: Literal["pypi", "npm"],
        name: str,
        version: str,
        *,
        import_name: str | None = None,
    ) -> QuarantineResult:
        return QuarantineResult(
            ok=True,
            ecosystem=ecosystem,
            name=name,
            version=version,
            installed_size_bytes=100,
            native_build_detected=False,
            install_scripts_detected=False,
            import_ok=True,
            duration_s=0.01,
            log_excerpt="OK",
            reasons=(),
        )


@dataclass(frozen=True, slots=True)
class ApiEnv:
    """Encapsulated test environment for techintel API endpoints."""

    client: TestClient
    headers: dict[str, str]
    lock_path: Path
    factory: sessionmaker[Session]
    radar: TechRadar
    flow: DependencyFlow


@pytest.fixture
def env(tmp_path: Path) -> ApiEnv:
    """Provide isolated API testing environment with database and techintel router."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)

    with factory() as session:
        proj = Project(
            id=PID,
            name="Test TechIntel Project",
            target_repo_path=str(tmp_path / "repo"),
        )
        session.add(proj)
        session.commit()

    lock_path = tmp_path / "tech-lock.json"
    initial_lock = TechLock(
        schema_=1,
        generated_at="2026-11-01T00:00:00Z",
        policy_sha256="fake-policy-sha",
        components=[
            Component(
                id="requests",
                kind="python-package",
                pinned="2.31.0",
                pinned_released_at="2025-05-20T00:00:00Z",
                latest_stable="2.31.0",
                latest_released_at="2025-05-20T00:00:00Z",
                status="CURRENT",
                eol_date=None,
                vulns=[],
                license="Apache-2.0",
                windows=WindowsInfo(binary_artifact=True, native_build_required=False),
                rejected_newer=[],
                sources=[
                    Source(
                        url="https://pypi.org/requests",
                        retrieved_at="2025-05-20T00:00:00Z",
                        sha256="abc",
                    )
                ],
                decision="HTTP client",
                adr=None,
            )
        ],
    )
    write_lock(lock_path, initial_lock)

    auth = TokenAuth()
    headers = {"Authorization": f"Bearer {auth.token}"}

    metadata = FakeMetadataSource()
    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)

    # Setup PyPI metadata for requests (2.31.0 vulnerable, 2.32.0 clean)
    f1 = PypiFile(
        filename="requests-2.31.0-py3-none-any.whl",
        packagetype="bdist_wheel",
        upload_time=now - timedelta(days=150),
        yanked=False,
        sha256="sha1",
        requires_python=None,
    )
    f2 = PypiFile(
        filename="requests-2.32.0-py3-none-any.whl",
        packagetype="bdist_wheel",
        upload_time=now - timedelta(days=20),
        yanked=False,
        sha256="sha2",
        requires_python=None,
    )
    pkg_requests = PypiProject(
        name="requests",
        summary="Python HTTP",
        license="Apache-2.0",
        project_urls={"Repo": "https://github.com/psf/requests"},
        releases={
            "2.31.0": PypiRelease(version="2.31.0", files=[f1]),
            "2.32.0": PypiRelease(version="2.32.0", files=[f2]),
        },
        latest="2.32.0",
        author="PSF",
    )
    metadata.pypi_projects["requests"] = pkg_requests
    metadata.repos["https://github.com/psf/requests"] = RepoInfo(
        full_name="psf/requests",
        archived=False,
        pushed_at=now - timedelta(days=1),
        license_spdx="Apache-2.0",
        stars=50000,
        default_branch="main",
    )
    metadata.osv_vulns[("PyPI", "requests", "2.31.0")] = [
        OsvVuln(id="GHSA-req-1", severity=Severity.HIGH, fixed_in=["2.32.0"], summary="Leaked credentials")
    ]

    context = ResolveContext(
        policy=SupplyChainPolicy(min_release_age_days=7),
        licenses=LicensePolicy(),
        python_version=None,
    )

    brain_for = make_brain_for(tmp_path / "brains")
    proposals = ProposalService(factory, brain_for=brain_for)
    radar = TechRadar(
        session_factory=factory,
        metadata=metadata,
        lock_path_for=lambda pid: lock_path,
        context_for=lambda pid: context,
        proposals=proposals,
        clock=lambda: now,
    )

    flow = DependencyFlow(
        session_factory=factory,
        metadata=metadata,
        quarantine=FakeQuarantine(),
        lock_path_for=lambda pid: lock_path,
        context_for=lambda pid: context,
        licenses=LicensePolicy(),
        popular={"requests"},
        clock=lambda: now,
    )

    router = build_techintel_router(
        token_auth=auth,
        radar=radar,
        flow=flow,
        lock_path_for=lambda pid: lock_path,
        session_factory=factory,
    )

    settings = Settings()
    app = create_app(settings=settings, token_auth=auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    return ApiEnv(
        client=client,
        headers=headers,
        lock_path=lock_path,
        factory=factory,
        radar=radar,
        flow=flow,
    )


def test_routes_require_authentication(env: ApiEnv) -> None:
    """Verify all techintel routes return 401 Unauthorized without a valid auth token."""
    routes = [
        ("GET", "/api/techintel/lock"),
        ("GET", "/api/techintel/components"),
        ("GET", "/api/techintel/updates"),
        ("POST", "/api/techintel/refresh"),
        ("GET", "/api/techintel/profiles"),
        ("POST", "/api/techintel/propose"),
        ("POST", "/api/techintel/maint"),
    ]

    for method, path in routes:
        resp = env.client.request(method, path)
        assert resp.status_code == 401, f"{method} {path} unexpectedly allowed unauthenticated"

    # Bad token also returns 401
    bad_headers = {"Authorization": "Bearer completely_invalid_token"}
    resp_bad = env.client.get("/api/techintel/lock", headers=bad_headers)
    assert resp_bad.status_code == 401


def test_lock_endpoint_valid_json(env: ApiEnv) -> None:
    """Verify GET /api/techintel/lock returns valid TechLock JSON for core and project scopes."""
    # 1. Core scope (omitted project_id)
    resp_core = env.client.get("/api/techintel/lock", headers=env.headers)
    assert resp_core.status_code == 200
    data_core = resp_core.json()
    assert data_core["schema"] == 1
    assert isinstance(data_core["components"], list)
    assert any(c["id"] == "requests" for c in data_core["components"])

    # 2. Project scope
    resp_proj = env.client.get(f"/api/techintel/lock?project_id={PID}", headers=env.headers)
    assert resp_proj.status_code == 200
    data_proj = resp_proj.json()
    assert data_proj["schema"] == 1
    assert data_proj["components"][0]["pinned"] == "2.31.0"


def test_refresh_returns_report_and_creates_proposals(env: ApiEnv) -> None:
    """Verify POST /api/techintel/refresh scans dependencies and populates update_proposals."""
    resp = env.client.post(
        "/api/techintel/refresh",
        json={"project_id": PID, "force": True},
        headers=env.headers,
    )
    assert resp.status_code == 200
    report = resp.json()
    assert report["project_id"] == PID
    assert report["checked"] >= 1
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["component_id"] == "requests"
    assert finding["severity"] == "SECURITY"
    assert finding["proposed"] == "2.32.0"
    proposal_id = finding["update_proposal_id"]
    assert proposal_id is not None

    # Verify GET /api/techintel/updates returns the proposal
    resp_updates = env.client.get(f"/api/techintel/updates?project_id={PID}", headers=env.headers)
    assert resp_updates.status_code == 200
    updates = resp_updates.json()
    assert len(updates) >= 1
    item = next(u for u in updates if u["id"] == proposal_id)
    assert item["component_id"] == "requests"
    assert item["current_version"] == "2.31.0"
    assert item["proposed_version"] == "2.32.0"
    assert item["severity"] == "SECURITY"
    assert item["status"] == "PENDING"
    assert "created_at" in item
    assert isinstance(item["evidence_json"], list)

    # Status filtering
    url_pending = f"/api/techintel/updates?project_id={PID}&status=PENDING"
    resp_pending = env.client.get(url_pending, headers=env.headers)
    assert resp_pending.status_code == 200
    assert len(resp_pending.json()) >= 1

    url_approved = f"/api/techintel/updates?project_id={PID}&status=APPROVED"
    resp_approved = env.client.get(url_approved, headers=env.headers)
    assert resp_approved.status_code == 200
    assert len(resp_approved.json()) == 0

    # Invalid status returns 400
    url_bad_status = f"/api/techintel/updates?project_id={PID}&status=BAD_STATUS"
    resp_invalid_status = env.client.get(url_bad_status, headers=env.headers)
    assert resp_invalid_status.status_code == 400


def test_propose_returns_decision_for_flow(env: ApiEnv) -> None:
    """Verify POST /api/techintel/propose returns DependencyDecision JSON."""
    resp = env.client.post(
        "/api/techintel/propose",
        json={
            "project_id": PID,
            "name": "requests",
            "ecosystem": "pypi",
            "purpose": "HTTP networking client",
        },
        headers=env.headers,
    )
    assert resp.status_code == 200
    decision = resp.json()
    assert decision["name"] == "requests"
    assert decision["ecosystem"] == "pypi"
    assert decision["already_locked"] is True
    assert decision["approved"] is True
    assert decision["verdict"] == "APPROVE"


def test_maint_creates_module(env: ApiEnv) -> None:
    """Verify POST /api/techintel/maint creates a MAINT module and updates proposal status."""
    # 1. Trigger radar refresh to create a proposal
    resp_refresh = env.client.post(
        "/api/techintel/refresh",
        json={"project_id": PID, "force": True},
        headers=env.headers,
    )
    report = resp_refresh.json()
    proposal_id = report["findings"][0]["update_proposal_id"]

    # 2. Approve and create maint module
    resp_maint = env.client.post(
        "/api/techintel/maint",
        json={"project_id": PID, "update_proposal_id": proposal_id},
        headers=env.headers,
    )
    assert resp_maint.status_code == 200
    maint_data = resp_maint.json()
    mod_id = maint_data["module_id"]
    assert isinstance(mod_id, str)

    # 3. Verify module in DB
    with env.factory() as session:
        mod = session.get(Module, mod_id)
        assert mod is not None
        assert mod.kind.value == "maint" or str(mod.kind) == "maint"
        assert mod.project_id == PID
        assert "requests" in mod.title


def test_validation_errors_return_422(env: ApiEnv) -> None:
    """Verify extra attributes and missing required fields trigger 422 Unprocessable Entity."""
    # Extra field rejected
    resp_extra = env.client.post(
        "/api/techintel/refresh",
        json={"project_id": PID, "extra_unexpected_field": True},
        headers=env.headers,
    )
    assert resp_extra.status_code == 422

    # Missing required field in propose
    resp_missing = env.client.post(
        "/api/techintel/propose",
        json={"project_id": PID, "name": "requests"},
        headers=env.headers,
    )
    assert resp_missing.status_code == 422

    # Unsupported ecosystem enum value
    resp_bad_eco = env.client.post(
        "/api/techintel/propose",
        json={"project_id": PID, "name": "requests", "ecosystem": "cargo", "purpose": "test"},
        headers=env.headers,
    )
    assert resp_bad_eco.status_code == 422

    # Missing project_id in maint
    resp_bad_maint = env.client.post(
        "/api/techintel/maint",
        json={"update_proposal_id": "prop1"},
        headers=env.headers,
    )
    assert resp_bad_maint.status_code == 422


def test_invalid_project_id_returns_400(env: ApiEnv) -> None:
    """Verify non-32-hex project identifiers return 400 ValidationFailure."""
    invalid_pid = "not-a-32-char-hex-identifier"

    # Query param endpoints
    for endpoint in ("lock", "components", "updates", "profiles"):
        resp = env.client.get(f"/api/techintel/{endpoint}?project_id={invalid_pid}", headers=env.headers)
        assert resp.status_code == 400

    # Body endpoints
    resp_ref = env.client.post(
        "/api/techintel/refresh",
        json={"project_id": invalid_pid, "force": False},
        headers=env.headers,
    )
    assert resp_ref.status_code == 400

    resp_prop = env.client.post(
        "/api/techintel/propose",
        json={"project_id": invalid_pid, "name": "pkg", "ecosystem": "pypi", "purpose": "test"},
        headers=env.headers,
    )
    assert resp_prop.status_code == 400

    resp_maint = env.client.post(
        "/api/techintel/maint",
        json={"project_id": invalid_pid, "update_proposal_id": "some_prop"},
        headers=env.headers,
    )
    assert resp_maint.status_code == 400


def test_components_and_profiles_endpoints(env: ApiEnv) -> None:
    """Verify GET /components and GET /profiles return structured database rows."""
    with env.factory() as session:
        comp = TechComponent(
            project_id=PID,
            component_id="fastapi",
            kind="python-package",
            pinned="0.115.0",
            latest_stable="0.115.0",
            status="CURRENT",
            license="MIT",
            data_json={"author": "Tiangolo"},
        )
        prof = DependencyProfile(
            project_id=PID,
            name="fastapi",
            ecosystem="pypi",
            version="0.115.0",
            verdict=Verdict.APPROVE,
            profile_json={"stars": 75000},
            evidence_json=[{"kind": "stars", "detail": 75000}],
        )
        session.add(comp)
        session.add(prof)
        session.commit()

    resp_comp = env.client.get(f"/api/techintel/components?project_id={PID}", headers=env.headers)
    assert resp_comp.status_code == 200
    comps = resp_comp.json()
    assert len(comps) >= 1
    c = comps[0]
    assert c["component_id"] == "fastapi"
    assert c["pinned"] == "0.115.0"
    assert c["status"] == "CURRENT"
    assert c["license"] == "MIT"
    assert c["data_json"] == {"author": "Tiangolo"}

    resp_prof = env.client.get(f"/api/techintel/profiles?project_id={PID}", headers=env.headers)
    assert resp_prof.status_code == 200
    profs = resp_prof.json()
    assert len(profs) >= 1
    p = profs[0]
    assert p["name"] == "fastapi"
    assert p["ecosystem"] == "pypi"
    assert p["verdict"] == "APPROVE"
    assert p["evidence_json"] == [{"kind": "stars", "detail": 75000}]

    # Query with omitted project_id
    assert env.client.get("/api/techintel/components", headers=env.headers).status_code == 200
    assert env.client.get("/api/techintel/profiles", headers=env.headers).status_code == 200
    assert env.client.get("/api/techintel/updates", headers=env.headers).status_code == 200
