"""Tests for verification pipeline Gate G8 SBOM and license compliance gate."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import LicensePolicy, PolicyConfig, Settings
from app.core.enums import GateStatus, ModuleKind, Severity
from app.core.safe_exec import ExecResult
from app.git.repo import GitRepo
from app.llm.plan import ModuleView
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import GateContext
from app.pipeline.gates.g8_sbom import (
    SbomGate,
    build_sbom,
    diff_sbom,
    purl_for,
    resolved_components,
)
from app.pipeline.manifests import Dep
from app.pipeline.stack import StackInfo
from app.techintel.tech_lock import Component, TechLock, WindowsInfo

# ---------------------------------------------------------------------------
# Test Helpers & Context Setup
# ---------------------------------------------------------------------------


def _init_repo(path: Path) -> GitRepo:
    """Initialize a git repo for testing G8 SBOM git file reading."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron")
    repo.run("config", "user.email", "gladron@example.com")
    return repo


def _make_context(
    worktree: Path,
    repo: GitRepo,
    head_sha: str,
    *,
    order_index: int = 1,
    tech_lock: TechLock | None = None,
) -> GateContext:
    def runner(cmd: Sequence[str], **kw: Any) -> ExecResult:
        return ExecResult(tuple(cmd), 0, "", "", False, False, 0.01)

    stack = StackInfo(
        kind="python",
        python=None,
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(),
        contract_test_cmds=(),
        notes=(),
    )

    mod = ModuleView(
        id=f"mod_{order_index}",
        order_index=order_index,
        title="Sample Module",
        kind=ModuleKind.FEATURE,
        description="Module tested for SBOM generation",
        acceptance_criteria=("Generate valid SBOM",),
        allowed_paths=("**/*",),
        allowed_dependencies=(),
    )

    return GateContext(
        project_id="proj-g8-test",
        module=mod,
        attempt=1,
        worktree=worktree,
        base_ref="HEAD~1" if head_sha != "HEAD" else "HEAD",
        head_sha=head_sha,
        settings=Settings(allowed_project_roots=[str(worktree)]),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=tech_lock,
        stack=stack,
        run=runner,
        progress=lambda msg: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )


def _make_sample_tech_lock(components: Sequence[tuple[str, str | None]]) -> TechLock:
    """Helper to build a TechLock with component license mappings."""
    comp_models: list[Component] = []
    for name, lic in components:
        comp_models.append(
            Component(
                id=name,
                kind="python-package",
                pinned="1.0.0",
                pinned_released_at="2026-01-01T00:00:00Z",
                latest_stable="1.0.0",
                latest_released_at="2026-01-01T00:00:00Z",
                status="CURRENT",
                eol_date=None,
                vulns=[],
                license=lic,
                windows=WindowsInfo(binary_artifact=True, native_build_required=False),
                rejected_newer=[],
                sources=[],
                decision="allowed",
                adr=None,
            )
        )
    return TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=comp_models,
    )


# ---------------------------------------------------------------------------
# 1. purl_for Tests (PyPI normalization & scoped npm)
# ---------------------------------------------------------------------------


def test_purl_for_pypi_and_scoped_npm() -> None:
    """purl_for constructs correct purl identifiers for PyPI and npm (including scoped)."""
    # 1. PyPI normalization: lowercase and replacement of underscores / dots with hyphens
    d_py1 = Dep(name="My_Awesome.Package", spec="==1.2.3", ecosystem="pypi", file="requirements.lock")
    assert purl_for(d_py1, "1.2.3") == "pkg:pypi/my-awesome-package@1.2.3"

    d_py2 = Dep(name="uvicorn", spec="==0.22.0", ecosystem="pypi", file="requirements.txt")
    assert purl_for(d_py2, "0.22.0") == "pkg:pypi/uvicorn@0.22.0"

    # 2. Standard npm package
    d_npm1 = Dep(name="express", spec="4.18.2", ecosystem="npm", file="package-lock.json")
    assert purl_for(d_npm1, "4.18.2") == "pkg:npm/express@4.18.2"

    # 3. Scoped npm package: @scope/name -> pkg:npm/%40scope/name@version
    d_npm_scoped = Dep(name="@playwright/test", spec="1.40.0", ecosystem="npm", file="package.json")
    assert purl_for(d_npm_scoped, "1.40.0") == "pkg:npm/%40playwright/test@1.40.0"

    d_npm_scoped2 = Dep(name="@babel/core", spec="7.23.0", ecosystem="npm", file="package.json")
    assert purl_for(d_npm_scoped2, "7.23.0") == "pkg:npm/%40babel/core@7.23.0"


# ---------------------------------------------------------------------------
# 2. build_sbom Structure, Determinism, and Sorting
# ---------------------------------------------------------------------------


def test_build_sbom_structure_determinism_and_sorting() -> None:
    """build_sbom generates deterministic CycloneDX 1.5 document with sorted components and licenses."""
    d_z = Dep(name="z-lib", spec="==1.0", ecosystem="pypi", file="req.lock")
    d_a = Dep(name="a-lib", spec="==2.0", ecosystem="pypi", file="req.lock")
    d_custom = Dep(name="custom-tool", spec="==3.0", ecosystem="pypi", file="req.lock")
    d_nolic = Dep(name="no-lic", spec="==4.0", ecosystem="pypi", file="req.lock")

    components = [
        (d_z, "1.0", "Apache-2.0"),  # Valid SPDX id
        (d_a, "2.0", "MIT"),         # Valid SPDX id
        (d_custom, "3.0", "Custom Proprietary License"),  # Non-SPDX name
        (d_nolic, "4.0", None),      # No license
    ]

    ts = "2026-11-02T12:00:00Z"
    sha = "abcdef1234567890abcdef"
    sbom1 = build_sbom(
        project_name="test-proj",
        commit_sha=sha,
        components=components,
        timestamp=ts,
    )
    sbom2 = build_sbom(
        project_name="test-proj",
        commit_sha=sha,
        components=list(reversed(components)),
        timestamp=ts,
    )

    # Determinism: same inputs yield exact same dictionary and serialNumber
    assert sbom1 == sbom2
    assert sbom1["bomFormat"] == "CycloneDX"
    assert sbom1["specVersion"] == "1.5"
    assert sbom1["version"] == 1
    assert str(sbom1["serialNumber"]).startswith("urn:uuid:")

    metadata = sbom1["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["timestamp"] == ts
    assert metadata["component"]["name"] == "test-proj"
    assert metadata["component"]["version"] == sha[:12]

    # Components sorted alphabetically by purl
    comps = sbom1["components"]
    assert isinstance(comps, list)
    purls = [c["purl"] for c in comps]
    assert purls == sorted(purls)

    # Check license mappings: SPDX id vs name
    a_comp = next(c for c in comps if c["name"] == "a-lib")
    assert a_comp["licenses"] == [{"license": {"id": "MIT"}}]

    custom_comp = next(c for c in comps if c["name"] == "custom-tool")
    assert custom_comp["licenses"] == [{"license": {"name": "Custom Proprietary License"}}]

    nolic_comp = next(c for c in comps if c["name"] == "no-lic")
    assert "licenses" not in nolic_comp


# ---------------------------------------------------------------------------
# 3. resolved_components from Lockfiles and Manifests
# ---------------------------------------------------------------------------


def test_resolved_components_lockfile_with_hashes(tmp_path: Path) -> None:
    """resolved_components extracts exact versions from requirements.lock with hashes."""
    req_lock_content = (
        "# Autogenerated by pip-compile\n"
        "fastapi==0.104.1 \\\n"
        "    --hash=sha256:11112222333344445555666677778888 \\\n"
        "    --hash=sha256:99998888777766665555444433332222\n"
        "uvicorn==0.24.0\n"
    )
    files = {"requirements.lock": req_lock_content}
    lock = _make_sample_tech_lock([("fastapi", "MIT"), ("uvicorn", "BSD-3-Clause")])

    resolved, unresolved = resolved_components(tmp_path, files, lock)
    assert len(unresolved) == 0
    assert len(resolved) == 2

    names_and_vers = [(d.name, v, lic) for d, v, lic in resolved]
    assert ("fastapi", "0.104.1", "MIT") in names_and_vers
    assert ("uvicorn", "0.24.0", "BSD-3-Clause") in names_and_vers


def test_resolved_components_package_lock_json(tmp_path: Path) -> None:
    """resolved_components extracts exact versions from package-lock.json packages map."""
    pkg_lock_content = json.dumps(
        {
            "name": "ui-app",
            "version": "1.0.0",
            "lockfileVersion": 3,
            "packages": {
                "node_modules/react": {
                    "version": "18.2.0",
                },
                "node_modules/@playwright/test": {
                    "version": "1.40.1",
                },
            },
        }
    )
    files = {"package-lock.json": pkg_lock_content}
    lock = _make_sample_tech_lock([("react", "MIT"), ("@playwright/test", "Apache-2.0")])

    resolved, unresolved = resolved_components(tmp_path, files, lock)
    assert len(unresolved) == 0
    assert len(resolved) == 2

    names_and_vers = [(d.name, v, lic) for d, v, lic in resolved]
    assert ("react", "18.2.0", "MIT") in names_and_vers
    assert ("@playwright/test", "1.40.1", "Apache-2.0") in names_and_vers


def test_resolved_components_unpinned_reported(tmp_path: Path) -> None:
    """Unpinned dependencies from manifests without lockfiles are reported as unresolved."""
    pyproject_content = (
        "[project]\n"
        "dependencies = [\n"
        "  'pydantic==2.5.0',\n"
        "  'httpx>=0.25.0',\n"
        "  'click',\n"
        "]\n"
    )
    package_json_content = json.dumps(
        {
            "dependencies": {
                "zustand": "^4.4.0",
                "lodash": "4.17.21",  # exact pin
            }
        }
    )
    files = {
        "pyproject.toml": pyproject_content,
        "package.json": package_json_content,
    }

    resolved, unresolved = resolved_components(tmp_path, files, tech_lock=None)

    # Exact pins resolved: pydantic and lodash
    resolved_names = [d.name for d, _, _ in resolved]
    assert "pydantic" in resolved_names
    assert "lodash" in resolved_names

    # Unpinned reported: httpx, click, zustand
    assert any("httpx" in u for u in unresolved)
    assert any("click" in u for u in unresolved)
    assert any("zustand" in u for u in unresolved)


# ---------------------------------------------------------------------------
# 4. diff_sbom Tests (added, removed, changed)
# ---------------------------------------------------------------------------


def test_diff_sbom_added_removed_changed() -> None:
    """diff_sbom computes added, removed, and changed packages across SBOMs."""
    old_sbom: dict[str, object] = {
        "components": [
            {"purl": "pkg:pypi/requests@2.30.0", "version": "2.30.0"},
            {"purl": "pkg:pypi/pydantic@2.4.0", "version": "2.4.0"},
            {"purl": "pkg:pypi/old-dep@1.0.0", "version": "1.0.0"},
        ]
    }
    new_sbom: dict[str, object] = {
        "components": [
            {"purl": "pkg:pypi/requests@2.31.0", "version": "2.31.0"},  # changed
            {"purl": "pkg:pypi/pydantic@2.4.0", "version": "2.4.0"},   # unchanged
            {"purl": "pkg:pypi/new-dep@0.1.0", "version": "0.1.0"},    # added
        ]
    }

    diff = diff_sbom(old_sbom, new_sbom)
    assert diff["added"] == ["pkg:pypi/new-dep@0.1.0"]
    assert diff["removed"] == ["pkg:pypi/old-dep@1.0.0"]
    assert diff["changed"] == ["pkg:pypi/requests: 2.30.0->2.31.0"]


# ---------------------------------------------------------------------------
# 5. SbomGate Run Tests: Happy Path, Diff, License Policy, Redaction
# ---------------------------------------------------------------------------


def test_gate_happy_path_writes_brain_and_passes(tmp_path: Path) -> None:
    """Gate G8 writes canonical JSON SBOM into brain and passes when licenses are allowed."""
    repo_dir = tmp_path / "repo"
    repo = _init_repo(repo_dir)

    (repo_dir / "requirements.lock").write_text("fastapi==0.104.0\n", encoding="utf-8")
    repo.run("add", "requirements.lock")
    repo.run("commit", "-m", "add lockfile")
    head_sha = repo.head()

    brain = BrainStore(tmp_path / "brain")
    policy = LicensePolicy(allowed=["MIT", "Apache-2.0"], review=["GPL-3.0"])
    tech_lock = _make_sample_tech_lock([("fastapi", "MIT")])

    gate = SbomGate(licenses=policy, brain_for=lambda _: brain)
    ctx = _make_context(repo_dir, repo, head_sha, order_index=1, tech_lock=tech_lock)

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert len(outcome.findings) == 0

    # Verify brain file
    sbom_path = "sbom/mod-1.json"
    assert brain.exists(sbom_path)
    content = brain.read_text(sbom_path)
    data = json.loads(content)
    assert data["bomFormat"] == "CycloneDX"
    assert len(data["components"]) == 1
    assert data["components"][0]["name"] == "fastapi"


def test_gate_diff_against_previous_sbom(tmp_path: Path) -> None:
    """Gate computes diff against previous milestone SBOM stored in brain."""
    repo_dir = tmp_path / "repo"
    repo = _init_repo(repo_dir)

    (repo_dir / "requirements.lock").write_text("fastapi==0.104.0\nuvicorn==0.24.0\n", encoding="utf-8")
    repo.run("add", "requirements.lock")
    repo.run("commit", "-m", "update lockfile")
    head_sha = repo.head()

    brain = BrainStore(tmp_path / "brain")
    # Pre-populate older sbom for mod-0: had fastapi 0.100.0, no uvicorn
    old_doc = build_sbom(
        project_name="proj-g8-test",
        commit_sha="old000000000",
        components=[(Dep("fastapi", "==0.100.0", "pypi", "req.lock"), "0.100.0", "MIT")],
        timestamp="2026-11-01T00:00:00Z",
    )
    brain.write_text("sbom/mod-0.json", json.dumps(old_doc))

    policy = LicensePolicy(allowed=["MIT", "BSD-3-Clause"])
    tech_lock = _make_sample_tech_lock([("fastapi", "MIT"), ("uvicorn", "BSD-3-Clause")])

    gate = SbomGate(licenses=policy, brain_for=lambda _: brain)
    ctx = _make_context(repo_dir, repo, head_sha, order_index=1, tech_lock=tech_lock)

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    diff = outcome.data.get("diff")
    assert isinstance(diff, dict)
    assert any("uvicorn" in item for item in diff.get("added", []))
    assert any("fastapi: 0.100.0->0.104.0" in item for item in diff.get("changed", []))


def test_gate_gpl_component_fails_high(tmp_path: Path) -> None:
    """Component with unallowed license (e.g. GPL-3.0) triggers G8_LICENSE_NOT_ALLOWED and FAILED status."""
    repo_dir = tmp_path / "repo"
    repo = _init_repo(repo_dir)

    (repo_dir / "requirements.lock").write_text("copyleft-lib==1.0.0\n", encoding="utf-8")
    repo.run("add", "requirements.lock")
    repo.run("commit", "-m", "add copyleft dep")
    head_sha = repo.head()

    brain = BrainStore(tmp_path / "brain")
    policy = LicensePolicy(allowed=["MIT", "Apache-2.0"], review=["LGPL-2.1"])
    tech_lock = _make_sample_tech_lock([("copyleft-lib", "GPL-3.0")])

    gate = SbomGate(licenses=policy, brain_for=lambda _: brain)
    ctx = _make_context(repo_dir, repo, head_sha, order_index=1, tech_lock=tech_lock)

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(
        f.rule_id == "G8_LICENSE_NOT_ALLOWED" and f.severity == Severity.HIGH for f in outcome.findings
    )


def test_gate_review_list_and_unknown_license_advisory_pass(tmp_path: Path) -> None:
    """Review-listed licenses (MEDIUM) and unknown licenses (LOW) are advisory; status is PASSED."""
    repo_dir = tmp_path / "repo"
    repo = _init_repo(repo_dir)

    (repo_dir / "requirements.lock").write_text("lgpl-dep==1.0.0\nunknown-dep==2.0.0\n", encoding="utf-8")
    repo.run("add", "requirements.lock")
    repo.run("commit", "-m", "add deps")
    head_sha = repo.head()

    brain = BrainStore(tmp_path / "brain")
    policy = LicensePolicy(allowed=["MIT"], review=["LGPL-3.0"])
    tech_lock = _make_sample_tech_lock([("lgpl-dep", "LGPL-3.0"), ("unknown-dep", None)])

    gate = SbomGate(licenses=policy, brain_for=lambda _: brain)
    ctx = _make_context(repo_dir, repo, head_sha, order_index=1, tech_lock=tech_lock)

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED  # MEDIUM and LOW findings do not block
    rules = {f.rule_id: f.severity for f in outcome.findings}
    assert rules.get("G8_LICENSE_REVIEW") == Severity.MEDIUM
    assert rules.get("G8_LICENSE_UNKNOWN") == Severity.LOW


def test_gate_no_dependency_files_passed_skip(tmp_path: Path) -> None:
    """Repositories with no dependency files return PASSED with skipped reason."""
    repo_dir = tmp_path / "repo"
    repo = _init_repo(repo_dir)

    (repo_dir / "README.md").write_text("# Pure Docs Repo\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "initial commit")
    head_sha = repo.head()

    brain = BrainStore(tmp_path / "brain")
    policy = LicensePolicy()
    gate = SbomGate(licenses=policy, brain_for=lambda _: brain)
    ctx = _make_context(repo_dir, repo, head_sha, order_index=1)

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert outcome.data.get("skipped") == "no dependency files"
    assert len(outcome.findings) == 0


def test_gate_redaction_applied_to_brain_sbom(tmp_path: Path) -> None:
    """BrainStore write_text applies redactor to prevent secrets in saved SBOM files."""
    repo_dir = tmp_path / "repo"
    repo = _init_repo(repo_dir)

    # Synthetic lockfile with an accidental secret pattern in a comment or spec
    secret_token = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    lock_txt = f"# secret={secret_token}\nfastapi==0.104.0\n"
    (repo_dir / "requirements.lock").write_text(lock_txt, encoding="utf-8")
    repo.run("add", "requirements.lock")
    repo.run("commit", "-m", "add lockfile")
    head_sha = repo.head()

    brain = BrainStore(tmp_path / "brain")
    policy = LicensePolicy(allowed=["MIT"])
    tech_lock = _make_sample_tech_lock([("fastapi", "MIT")])

    gate = SbomGate(licenses=policy, brain_for=lambda _: brain)
    ctx = _make_context(repo_dir, repo, head_sha, order_index=1, tech_lock=tech_lock)

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED

    # Verify that the saved SBOM file was written with redact=True
    saved_text = brain.read_text("sbom/mod-1.json")
    assert secret_token not in saved_text
