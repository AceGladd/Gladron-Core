"""Unit and integration tests for Gate 0 scope validation, globs, manifests, and config tampering."""

from __future__ import annotations

import hashlib
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest

from app.core.config import PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind, Severity
from app.core.errors import ValidationFailure
from app.git.repo import GitRepo
from app.pipeline.gates.base import GateContext, ModuleView, make_runner
from app.pipeline.gates.g0_scope import (
    FROZEN_MESSAGE,
    ScopeGate,
    check_config_tampering,
    check_diff_size,
    check_frozen_contract,
    check_scope,
    dependency_changes,
)
from app.pipeline.globs import glob_to_regex, matches_any, normalize_repo_path
from app.pipeline.manifests import (
    diff_manifests,
    is_manifest,
    parse_manifest,
)
from app.pipeline.stack import StackInfo


def _init_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron")
    repo.run("config", "user.email", "gladron@example.com")
    return repo


def _make_module_view(
    *,
    kind: ModuleKind = ModuleKind.FEATURE,
    allowed_paths: tuple[str, ...] = ("backend/**",),
    order_index: int = 1,
) -> ModuleView:
    return ModuleView(
        id=f"mod_{order_index}",
        order_index=order_index,
        title=f"Module {order_index}",
        kind=kind,
        description="Test module",
        acceptance_criteria=("criterion 1",),
        allowed_paths=allowed_paths,
        allowed_dependencies=(),
        risk_tags=(),
    )


# 1. Glob matrix tests
def test_glob_to_regex_matrix() -> None:
    # ** matches across directory boundaries
    reg_contract = glob_to_regex("tests/contract/**")
    assert reg_contract.match("tests/contract/test_foo.py") is not None
    assert reg_contract.match("tests/contract/nested/deep/test_bar.py") is not None
    assert reg_contract.match("tests/contract") is not None
    assert reg_contract.match("tests/contract_other/test.py") is None

    # a/**/b pattern
    reg_deep = glob_to_regex("a/**/b")
    assert reg_deep.match("a/b") is not None
    assert reg_deep.match("a/x/b") is not None
    assert reg_deep.match("a/x/y/z/b") is not None
    assert reg_deep.match("a/bb") is None

    # * matches within a segment
    reg_star = glob_to_regex("src/*.py")
    assert reg_star.match("src/main.py") is not None
    assert reg_star.match("src/sub/main.py") is None

    # ? matches single non-slash character
    reg_q = glob_to_regex("test_?.py")
    assert reg_q.match("test_1.py") is not None
    assert reg_q.match("test_a.py") is not None
    assert reg_q.match("test_12.py") is None
    assert reg_q.match("test_/.py") is None

    # Trailing / matches directory and all below
    reg_dir = glob_to_regex("dist/")
    assert reg_dir.match("dist") is not None
    assert reg_dir.match("dist/bundle.js") is not None
    assert reg_dir.match("dist/assets/app.css") is not None
    assert reg_dir.match("dist_backup/file.txt") is None

    # Case-insensitivity (Windows semantics)
    reg_case = glob_to_regex("Backend/App.PY")
    assert reg_case.match("backend/app.py") is not None
    assert reg_case.match("BACKEND/APP.PY") is not None


def test_normalize_repo_path_and_matches_any() -> None:
    # Windows backslashes normalization
    assert normalize_repo_path("backend\\app\\core\\winapi.py") == "backend/app/core/winapi.py"

    # Leading ./ stripping
    assert normalize_repo_path("./backend/app.py") == "backend/app.py"
    assert normalize_repo_path("././src/index.ts") == "src/index.ts"

    # Directory traversal '..' rejection
    with pytest.raises(ValidationFailure, match=r"Forbidden path traversal"):
        normalize_repo_path("../secret.env")

    with pytest.raises(ValidationFailure, match=r"Forbidden path traversal"):
        normalize_repo_path("backend/../secret.env")

    with pytest.raises(ValidationFailure, match=r"Forbidden path traversal"):
        normalize_repo_path("..")

    # Double dots in normal filenames are permitted
    assert normalize_repo_path("tests/foo..bar.py") == "tests/foo..bar.py"

    # matches_any with backslashes in input
    patterns = ["backend/**/*.py", "frontend/src/*.tsx"]
    assert matches_any("backend\\app\\pipeline\\globs.py", patterns)
    assert matches_any("frontend\\src\\App.tsx", patterns)
    assert not matches_any("docs\\README.md", patterns)


# 2. Manifest parser tests
def test_parse_manifest_requirements_with_extras_markers_and_comments() -> None:
    req_content = """# Requirements file
    -r base.txt
    --index-url https://pypi.org/simple
    fastapi>=0.100.0
    requests[security]~=2.28.0; sys_platform == 'win32' # inline comment
    Flask_SQLAlchemy==3.0.0
    pytest
    """
    deps = parse_manifest("requirements.txt", req_content)
    assert len(deps) == 4
    # PEP 503 normalization checks
    d_map = {d.name: d for d in deps}
    assert "fastapi" in d_map
    assert d_map["fastapi"].spec == ">=0.100.0"

    assert "requests" in d_map
    assert d_map["requests"].spec == "~=2.28.0"

    assert "flask-sqlalchemy" in d_map
    assert d_map["flask-sqlalchemy"].spec == "==3.0.0"

    assert "pytest" in d_map
    assert d_map["pytest"].spec == ""


def test_parse_manifest_pyproject_toml() -> None:
    pyproject_content = """
    [project]
    dependencies = [
        "httpx>=0.24.0",
        "Pydantic_Core==2.14.0",
    ]

    [project.optional-dependencies]
    test = [
        "pytest-asyncio>=0.21.0; python_version >= '3.10'",
    ]

    [dependency-groups]
    dev = [
        "ruff>=0.3.0",
    ]
    """
    deps = parse_manifest("pyproject.toml", pyproject_content)
    names = {d.name for d in deps}
    assert "httpx" in names
    assert "pydantic-core" in names
    assert "pytest-asyncio" in names
    assert "ruff" in names
    assert all(d.ecosystem == "pypi" for d in deps)


def test_parse_manifest_package_json_with_scoped_names() -> None:
    pkg_content = """{
        "dependencies": {
            "express": "^4.18.2",
            "@types/node": "^20.0.0"
        },
        "devDependencies": {
            "@typescript-eslint/parser": "^6.0.0"
        },
        "peerDependencies": {
            "react": ">=18.0.0"
        }
    }"""
    deps = parse_manifest("package.json", pkg_content)
    d_map = {d.name: d.spec for d in deps}
    assert d_map["express"] == "^4.18.2"
    assert d_map["@types/node"] == "^20.0.0"
    assert d_map["@typescript-eslint/parser"] == "^6.0.0"
    assert d_map["react"] == ">=18.0.0"
    assert all(d.ecosystem == "npm" for d in deps)


def test_parse_manifest_lockfiles() -> None:
    # requirements.lock
    req_lock = "urllib3==2.0.7\nchardet==5.2.0\n"
    deps_req = parse_manifest("requirements.lock", req_lock)
    assert len(deps_req) == 2
    assert deps_req[0].name == "urllib3" and deps_req[0].spec == "==2.0.7"

    # package-lock.json (top-level packages in 'packages')
    lock_content = """{
        "name": "gladron-ui",
        "lockfileVersion": 3,
        "packages": {
            "": {
                "name": "gladron-ui"
            },
            "node_modules/lodash": {
                "version": "4.17.21"
            },
            "node_modules/@scope/widget": {
                "version": "1.0.5"
            },
            "node_modules/lodash/node_modules/nested": {
                "version": "0.1.0"
            }
        }
    }"""
    deps_npm = parse_manifest("package-lock.json", lock_content)
    npm_names = {d.name: d.spec for d in deps_npm}
    assert "lodash" in npm_names
    assert npm_names["lodash"] == "4.17.21"
    assert "@scope/widget" in npm_names
    assert npm_names["@scope/widget"] == "1.0.5"
    # Nested node_modules should not be included
    assert "nested" not in npm_names


def test_parse_manifest_unknown_file() -> None:
    assert parse_manifest("unknown.yaml", "key: value") == []
    assert not is_manifest("unknown.yaml")
    assert is_manifest("requirements.txt")
    assert is_manifest("backend/sub/package.json")


# 3. diff_manifests added / changed / removed
def test_diff_manifests_lifecycle() -> None:
    base = {
        "requirements.txt": "fastapi==0.95.0\nrequests==2.28.0\n",
    }
    head = {
        "requirements.txt": "fastapi==0.100.0\nhttpx==0.24.0\n",
    }
    diff = diff_manifests(base, head)

    # Added: httpx
    assert len(diff.added) == 1
    assert diff.added[0].name == "httpx"
    assert diff.added[0].spec == "==0.24.0"

    # Changed: fastapi (spec changed)
    assert len(diff.changed) == 1
    b_dep, h_dep = diff.changed[0]
    assert b_dep.name == "fastapi" and b_dep.spec == "==0.95.0"
    assert h_dep.name == "fastapi" and h_dep.spec == "==0.100.0"

    # Removed: requests
    assert len(diff.removed) == 1
    assert diff.removed[0].name == "requests"


# 4. Scope checks: inside/outside, .gladron/handoff, protected paths, contract/maint exemption
def test_check_scope_and_protected_exemptions() -> None:
    protected = ("settings.toml", "tests/contract/**")

    # Feature module with standard allowed paths
    mod_feature = _make_module_view(
        kind=ModuleKind.FEATURE,
        allowed_paths=("backend/app/**",),
    )

    changed = [
        "backend/app/main.py",
        ".gladron/handoff/task.json",
        "frontend/src/index.ts",
        "tests/contract/test_auth.py",
    ]

    findings = check_scope(changed=changed, module=mod_feature, protected=protected)
    rule_ids = {f.rule_id for f in findings}
    assert "G0_OUTSIDE_SCOPE" in rule_ids
    assert "G0_PROTECTED_PATH" in rule_ids

    # frontend file is outside scope
    outside_files = [f.file for f in findings if f.rule_id == "G0_OUTSIDE_SCOPE"]
    assert "frontend/src/index.ts" in outside_files
    assert ".gladron/handoff/task.json" not in outside_files  # ALWAYS_ALLOWED

    # contract file is protected (CRITICAL)
    prot_findings = [f for f in findings if f.rule_id == "G0_PROTECTED_PATH"]
    assert any(
        f.file == "tests/contract/test_auth.py" and f.severity == Severity.CRITICAL
        for f in prot_findings
    )

    # CONTRACT module with broad glob vs explicit listing
    mod_contract_glob = _make_module_view(
        kind=ModuleKind.CONTRACT,
        allowed_paths=("tests/contract/**",),
    )
    # Broad glob does not grant protected exemption
    findings_glob = check_scope(
        changed=["tests/contract/test_auth.py"],
        module=mod_contract_glob,
        protected=protected,
    )
    assert any(f.rule_id == "G0_PROTECTED_PATH" for f in findings_glob)

    # CONTRACT module with explicit file listing grants exemption
    mod_contract_explicit = _make_module_view(
        kind=ModuleKind.CONTRACT,
        allowed_paths=("tests/contract/test_auth.py",),
    )
    findings_explicit = check_scope(
        changed=["tests/contract/test_auth.py"],
        module=mod_contract_explicit,
        protected=protected,
    )
    assert not any(f.rule_id == "G0_PROTECTED_PATH" for f in findings_explicit)

    # MAINT module with explicit file listing grants exemption
    mod_maint_explicit = _make_module_view(
        kind=ModuleKind.MAINT,
        allowed_paths=("settings.toml",),
    )
    findings_maint = check_scope(
        changed=["settings.toml"],
        module=mod_maint_explicit,
        protected=protected,
    )
    assert not any(f.rule_id == "G0_PROTECTED_PATH" for f in findings_maint)


# 5. Frozen contract finding and CONTRACT-module skip
def test_check_frozen_contract(tmp_path: Path) -> None:
    frozen_file = "backend/app/core/contract.py"
    target = tmp_path / frozen_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("INITIAL_CONTRACT", encoding="utf-8")
    expected_hash = hashlib.sha256(b"INITIAL_CONTRACT").hexdigest()
    frozen = {frozen_file: expected_hash}

    mod_feature = _make_module_view(kind=ModuleKind.FEATURE)

    # Unchanged file: no finding
    assert check_frozen_contract(repo=tmp_path, frozen=frozen, changed=[], module=mod_feature) == []

    # File modified on disk / in changed list: produces CRITICAL finding with FROZEN_MESSAGE
    target.write_text("MODIFIED_CONTRACT", encoding="utf-8")
    findings = check_frozen_contract(
        repo=tmp_path,
        frozen=frozen,
        changed=[frozen_file],
        module=mod_feature,
    )
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_FROZEN_CONTRACT"
    assert findings[0].severity == Severity.CRITICAL
    assert findings[0].message == FROZEN_MESSAGE

    # CONTRACT module skips frozen check entirely
    mod_contract = _make_module_view(kind=ModuleKind.CONTRACT)
    findings_contract = check_frozen_contract(
        repo=tmp_path,
        frozen=frozen,
        changed=[frozen_file],
        module=mod_contract,
    )
    assert findings_contract == []


# 6. Config tampering by filename and by pyproject table changes (real git repo)
def test_check_config_tampering_by_filename() -> None:
    git_mock: Final = None  # Not needed for filename checks
    mod = _make_module_view(allowed_paths=("backend/**",))

    # Changing a known config file without explicit allowance
    findings = check_config_tampering(
        git=git_mock,  # type: ignore[arg-type]  # type check workaround
        base="v1",
        head="v2",
        changed=["conftest.py", "vitest.config.ts"],
        module=mod,
    )
    assert len(findings) == 2
    assert all(f.rule_id == "G0_CONFIG_TAMPER" and f.severity == Severity.HIGH for f in findings)

    # With explicit allowance in module allowed_paths
    mod_explicit = _make_module_view(allowed_paths=("conftest.py",))
    findings_explicit = check_config_tampering(
        git=git_mock,  # type: ignore[arg-type]  # type check workaround
        base="v1",
        head="v2",
        changed=["conftest.py"],
        module=mod_explicit,
    )
    assert findings_explicit == []


def test_check_config_tampering_pyproject_table_diff(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    git = _init_repo(repo_dir)

    # Base commit with tool tables and dependencies
    base_toml = """[project]
    dependencies = ["fastapi>=0.100.0"]

    [tool.pytest.ini_options]
    testpaths = ["tests"]

    [tool.mypy]
    strict = true
    """
    (repo_dir / "pyproject.toml").write_text(base_toml, encoding="utf-8")
    git.run("add", "pyproject.toml")
    git.run("commit", "-m", "base commit")
    base_sha = git.head()

    # Head 1: tool.mypy is relaxed/modified -> should flag G0_CONFIG_TAMPER
    tampered_toml = """[project]
    dependencies = ["fastapi>=0.100.0"]

    [tool.pytest.ini_options]
    testpaths = ["tests"]

    [tool.mypy]
    strict = false
    """
    (repo_dir / "pyproject.toml").write_text(tampered_toml, encoding="utf-8")
    git.run("add", "pyproject.toml")
    git.run("commit", "-m", "tamper mypy table")
    tampered_sha = git.head()

    mod = _make_module_view(allowed_paths=("pyproject.toml",))
    findings = check_config_tampering(
        git=git,
        base=base_sha,
        head=tampered_sha,
        changed=["pyproject.toml"],
        module=mod,
    )
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_CONFIG_TAMPER"
    assert "tool.mypy" in findings[0].message

    # Head 2: Only [project.dependencies] changed, tool tables unchanged -> NO finding
    legit_toml = """[project]
    dependencies = [
        "fastapi>=0.100.0",
        "httpx>=0.24.0",
    ]

    [tool.pytest.ini_options]
    testpaths = ["tests"]

    [tool.mypy]
    strict = true
    """
    (repo_dir / "pyproject.toml").write_text(legit_toml, encoding="utf-8")
    git.run("add", "pyproject.toml")
    git.run("commit", "-m", "add dependency httpx")
    legit_sha = git.head()

    findings_legit = check_config_tampering(
        git=git,
        base=base_sha,
        head=legit_sha,
        changed=["pyproject.toml"],
        module=mod,
    )
    assert findings_legit == []


# 7. Diff-size thresholds
def test_check_diff_size_thresholds() -> None:
    # Within thresholds
    normal_numstat = [("file1.py", 50, 10), ("file2.py", 100, 20)]
    assert check_diff_size(normal_numstat, max_files=60, max_added=3000) == []

    # File count exceeded
    too_many_files = [(f"file_{i}.py", 1, 0) for i in range(65)]
    f_files = check_diff_size(too_many_files, max_files=60, max_added=3000)
    assert len(f_files) == 1
    assert f_files[0].rule_id == "G0_DIFF_TOO_LARGE"
    assert "touched 65 files" in f_files[0].message

    # Lines added exceeded
    too_many_lines = [("big.py", 3500, 10)]
    f_lines = check_diff_size(too_many_lines, max_files=60, max_added=3000)
    assert len(f_lines) == 1
    assert f_lines[0].rule_id == "G0_DIFF_TOO_LARGE"
    assert "added 3500 lines" in f_lines[0].message


# 8. dependency_changes on real repo diff
def test_dependency_changes_on_real_repo_diff(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo_dep"
    git = _init_repo(repo_dir)

    # Base commit
    (repo_dir / "requirements.txt").write_text("flask==2.0.0\nrequests==2.28.0\n", encoding="utf-8")
    git.run("add", "requirements.txt")
    git.run("commit", "-m", "base deps")
    base_sha = git.head()

    # Head commit
    (repo_dir / "requirements.txt").write_text(
        "flask==3.0.0\nhttpx==0.24.0\n",
        encoding="utf-8",
    )
    git.run("add", "requirements.txt")
    git.run("commit", "-m", "updated deps")
    head_sha = git.head()

    dep_diff = dependency_changes(
        git=git,
        base=base_sha,
        head=head_sha,
        changed=["requirements.txt"],
    )

    assert len(dep_diff.added) == 1
    assert dep_diff.added[0].name == "httpx"

    assert len(dep_diff.changed) == 1
    assert dep_diff.changed[0][0].name == "flask"
    assert dep_diff.changed[0][0].spec == "==2.0.0"
    assert dep_diff.changed[0][1].spec == "==3.0.0"

    assert len(dep_diff.removed) == 1
    assert dep_diff.removed[0].name == "requests"


# 9. End-to-end ScopeGate run
def test_scope_gate_end_to_end_pass(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo_scope_gate"
    git = _init_repo(repo_dir)

    (repo_dir / "backend").mkdir(parents=True, exist_ok=True)
    (repo_dir / "backend" / "app.py").write_text("print('hello')\n", encoding="utf-8")
    git.run("add", "backend/app.py")
    git.run("commit", "-m", "init app")
    base_sha = git.head()

    (repo_dir / "backend" / "app.py").write_text("print('hello world')\n", encoding="utf-8")
    git.run("add", "backend/app.py")
    git.run("commit", "-m", "update app")
    head_sha = git.head()

    mod = _make_module_view(allowed_paths=("backend/**",))
    stack = StackInfo(
        kind="python",
        python=Path(repo_dir / ".venv" / "Scripts" / "python.exe"),
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(),
        contract_test_cmds=(),
        notes=(),
    )
    runner = make_runner(cwd=repo_dir, timeout_s=10.0)

    ctx = GateContext(
        project_id="test_proj",
        module=mod,
        attempt=1,
        worktree=repo_dir,
        base_ref=base_sha,
        head_sha=head_sha,
        settings=Settings(allowed_project_roots=[str(repo_dir)]),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=None,
        stack=stack,
        run=runner,
        progress=lambda _: None,
        git=git,
        now=lambda: datetime.now(UTC),
    )

    gate = ScopeGate()
    assert gate.id == GateId.G0
    assert gate.required is True
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert len(outcome.findings) == 0

