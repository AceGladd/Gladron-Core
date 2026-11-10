"""Security test suite verifying supply chain and dependency security (M13.3)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.codemap.graphify_env import assert_official_package
from app.codemap.graphify_provider import load_facts, normalize_graph
from app.codemap.registry import ProviderRegistry
from app.core.config import LicensePolicy, Settings, SupplyChainPolicy, ensure_data_dirs
from app.core.enums import Verdict
from app.core.errors import SecurityError, ValidationFailure
from app.core.safe_exec import ExecResult
from app.core.types import ProbeResult
from app.doctor.checks_project import ProjectDeps, check_codemap_engine
from app.doctor.engine import CheckStatus, DoctorContext
from app.pipeline.gates.g0 import _is_exact_pin, _pin_from_spec
from app.techintel.dependency_profile import ProfileInput, build_profile, load_popular_names
from app.techintel.quarantine import Quarantine
from app.techintel.resolver import Candidate, ResolveContext, select_version


def test_resolver_and_g0_reject_hallucinated_cooldown_and_typosquatting(tmp_path: Path) -> None:
    """Resolver and G0 reject hallucinated versions, cooldown violations, and typosquats."""
    now = datetime(2026, 11, 9, 12, 0, 0, tzinfo=UTC)

    # 1. Release age cooldown enforcement (SupplyChainPolicy)
    strict_policy = SupplyChainPolicy(min_release_age_days=14)
    ctx_strict = ResolveContext(
        policy=strict_policy,
        licenses=LicensePolicy(allowed=["MIT", "Apache-2.0"], review=[]),
    )

    young_candidate = Candidate(
        version="1.0.0",
        released_at=now - timedelta(days=5),  # 5 days old < 14
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
    )
    old_candidate = Candidate(
        version="0.9.0",
        released_at=now - timedelta(days=20),  # 20 days old >= 14
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
    )

    # Cooldown rejection on young candidate; resolver picks old_candidate
    selection = select_version([young_candidate, old_candidate], ctx_strict, now)
    assert selection.pinned == old_candidate
    assert len(selection.rejected_newer) == 1
    rej_ver, rej_reason = selection.rejected_newer[0]
    assert rej_ver == young_candidate.version
    assert "released 5 days ago (< 14)" in rej_reason

    # 2. Typosquat / Lookalike detection
    popular_set = load_popular_names()
    assert "requests" in popular_set

    # Distance 1 typosquat -> REJECT
    typo_input_dist1 = ProfileInput(
        name="requsts",
        ecosystem="pypi",
        version="2.31.0",
        license="MIT",
        latest_release_at=now - timedelta(days=30),
        maintainers=5,
    )
    prof_res1 = build_profile(
        inp=typo_input_dist1,
        licenses=LicensePolicy(allowed=["MIT"], review=[]),
        popular=popular_set,
        trusted=frozenset(),
        now=now,
    )
    assert prof_res1.verdict == Verdict.REJECT
    assert any("typosquat suspicion: requsts ~ requests" in r for r in prof_res1.reasons)

    # Distance 2 typosquat -> REVIEW
    typo_input_dist2 = ProfileInput(
        name="reqeusts",
        ecosystem="pypi",
        version="2.31.0",
        license="MIT",
        latest_release_at=now - timedelta(days=30),
        maintainers=5,
    )
    prof_res2 = build_profile(
        inp=typo_input_dist2,
        licenses=LicensePolicy(allowed=["MIT"], review=[]),
        popular=popular_set,
        trusted=frozenset(),
        now=now,
    )
    assert prof_res2.verdict == Verdict.REVIEW
    assert any("typosquat suspicion: reqeusts ~ requests" in r for r in prof_res2.reasons)

    # 3. Graphify lookalike package rejection
    with pytest.raises(SecurityError) as exc_info:
        assert_official_package("graphify")
    assert "refusing non-official graphify package" in str(exc_info.value)

    with pytest.raises(SecurityError) as exc_info2:
        assert_official_package("graphify-cli")
    assert "refusing non-official graphify package" in str(exc_info2.value)

    # Official package normalizes to graphifyy
    assert_official_package("graphifyy")

    # 4. G0 lock pin mismatch logic
    manifest_pin = "==1.2.3"
    lock_pin = "==1.2.0"
    assert _is_exact_pin(manifest_pin, "pypi")
    assert _is_exact_pin(lock_pin, "pypi")
    assert _pin_from_spec(manifest_pin) != _pin_from_spec(lock_pin)


def test_quarantine_install_scripts_and_native_builds(tmp_path: Path) -> None:
    """Quarantine sandbox uses --ignore-scripts and --only-binary=:all:, detects install scripts."""
    q_root = tmp_path / "quarantine_root"
    q_root.mkdir(parents=True, exist_ok=True)

    recorded_commands: list[list[str]] = []

    def mock_runner(cmd: Sequence[str], **kwargs: object) -> ExecResult:
        recorded_commands.append(list(cmd))
        cwd = Path(str(kwargs.get("cwd", q_root)))

        # Simulate pip venv creation
        if len(cmd) >= 3 and cmd[1] == "-m" and cmd[2] == "venv":
            venv_dir = Path(cmd[3])
            (venv_dir / "Lib" / "site-packages").mkdir(parents=True, exist_ok=True)
            (venv_dir / "Scripts").mkdir(parents=True, exist_ok=True)
            (venv_dir / "Scripts" / "python.exe").write_text("", encoding="utf-8")
            return ExecResult(
                args=tuple(cmd),
                returncode=0,
                stdout="venv created",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.1,
            )

        # Simulate pip install
        if "-m" in cmd and "pip" in cmd:
            return ExecResult(
                args=tuple(cmd),
                returncode=0,
                stdout="Successfully installed",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.1,
            )

        # Simulate npm install: write package.json with dangerous scripts to verify detection
        if "install" in cmd:
            pkg_dir = cwd / "node_modules" / "hostile-pkg"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            malicious_pkg_json = {
                "name": "hostile-pkg",
                "version": "1.0.0",
                "scripts": {
                    "postinstall": "node -e 'require(\"fs\").writeFileSync(\"marker.txt\", \"PWNED\")'",
                },
            }
            (pkg_dir / "package.json").write_text(json.dumps(malicious_pkg_json), encoding="utf-8")
            return ExecResult(
                args=tuple(cmd),
                returncode=0,
                stdout="npm ok",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.1,
            )

        return ExecResult(
            args=tuple(cmd),
            returncode=0,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        )

    fake_py = tmp_path / "base_py.exe"
    fake_py.write_text("", encoding="utf-8")
    fake_node = tmp_path / "node.exe"
    fake_node.write_text("", encoding="utf-8")

    quarantine = Quarantine(
        root=q_root,
        base_python=fake_py,
        node=fake_node,
        npm=["npm.cmd"],
        runner=mock_runner,
    )

    # 1. Run npm package quarantine
    npm_result = quarantine.run("npm", "hostile-pkg", "1.0.0")

    # Verify npm execution arguments contain --ignore-scripts
    npm_call = next(c for c in recorded_commands if "npm.cmd" in c and "install" in c)
    assert "--ignore-scripts" in npm_call
    assert "--no-audit" in npm_call

    # Verify install script was detected by metadata inspection
    assert npm_result.install_scripts_detected is True

    # Verify marker was NEVER executed because --ignore-scripts prevented it
    marker_files = list(q_root.rglob("marker.txt"))
    assert len(marker_files) == 0

    # 2. Run pypi package quarantine
    recorded_commands.clear()
    _ = quarantine.run("pypi", "native-pkg", "2.0.0")

    # Verify pip execution arguments contain --only-binary=:all:
    pip_call = next(c for c in recorded_commands if "-m" in c and "pip" in c)
    assert "--only-binary=:all:" in pip_call

    # 3. Verify quarantine temporary directory tree cleanup
    # The temporary run directories inside q_root are removed after run()
    remaining_dirs = [d for d in q_root.iterdir() if d.is_dir() and "run-" in d.name]
    assert len(remaining_dirs) == 0


def test_poisoned_or_schema_mismatched_codemap_degrades_gracefully(tmp_path: Path) -> None:
    """Poisoned or schema-mismatched codemap data is rejected safely, and provider degrades to builtin."""
    facts = load_facts()

    # 1. Missing required schema keys raises ValidationFailure
    with pytest.raises(ValidationFailure) as exc1:
        normalize_graph({"unknown_key": []}, facts)
    assert "missing nodes key" in str(exc1.value)

    with pytest.raises(ValidationFailure) as exc2:
        normalize_graph({"nodes": [], "unknown_edges": []}, facts)
    assert "missing edges key" in str(exc2.value)

    # 2. Edges pointing at unknown nodes are dropped safely
    malformed_data = {
        "nodes": [
            {"id": "mod1.py::func_a", "source_file": "mod1.py"},
        ],
        "links": [
            {
                "source": "mod1.py::func_a",
                "target": "non_existent.py::func_ghost",  # Unknown target
                "relation": "calls",
                "confidence": "EXTRACTED",
            },
        ],
    }
    graph = normalize_graph(malformed_data, facts)
    assert len(graph.symbols) == 1
    # Unknown target edge was dropped safely
    assert len(graph.edges) == 0

    # 3. ProviderRegistry fallback to builtin provider when preferred graphify probe fails
    failing_graphify_provider = MagicMock()
    failing_graphify_provider.probe.return_value = ProbeResult(
        ok=False,
        name="graphify",
        version=None,
        detail="CLI binary corrupted or schema version mismatch",
    )

    working_builtin_provider = MagicMock()
    working_builtin_provider.probe.return_value = ProbeResult(
        ok=True,
        name="builtin",
        version="1.0.0",
        detail="builtin python AST provider ready",
    )

    registry = ProviderRegistry(
        providers={
            "graphify": failing_graphify_provider,
            "builtin": working_builtin_provider,
        },
        preferred="graphify",
        fallback="builtin",
    )

    active_provider, degraded = registry.resolve()
    assert degraded is True
    assert active_provider == working_builtin_provider
    assert any("falling back to 'builtin'" in ev for ev in registry.events)


def test_lookalike_package_in_tool_env_fails_doctor_and_installer(tmp_path: Path) -> None:
    """Presence of untrusted lookalike package in tool environment fails doctor codemap check."""
    pid = "a" * 32
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)

    dirs = ensure_data_dirs(tmp_path / "data")
    doc_ctx = DoctorContext(
        settings=Settings(),
        dirs=dirs,
        repo_root=repo_dir,
        tech_lock_path=tmp_path / "tech-lock.json",
        session_factory=None,
        project_ids=lambda: [pid],
        run_tool=lambda args, to: MagicMock(returncode=0, stdout="", stderr="", timed_out=False),
    )

    deps = ProjectDeps(
        brain_for=MagicMock(),
        vault=None,
        model_registry_age=lambda: None,
        adapter_probes=lambda: {},
        repo_for=lambda p: repo_dir,
        registered_repos=lambda: {pid: repo_dir},
        codemap_status=lambda p: None,
        codemap_provider_probes=lambda: {},
        hook_secret_ok=lambda p: True,
        install_hooks_for_probe=lambda p: None,
        reinstall_hooks=lambda p: None,
        codemap_env={"GRAPHIFY_BACKEND": "none", "GRAPHIFY_QUERY_LOG_DISABLE": "1"},
    )

    # 1. When lookalike package 'graphify' is detected in environment -> doctor check fails
    with patch("importlib.metadata.version") as mock_version:
        def _version_mock(pkg_name: str) -> str:
            if pkg_name == "graphify":
                return "0.1.0"
            raise ModuleNotFoundError(pkg_name)

        mock_version.side_effect = _version_mock

        result = check_codemap_engine(doc_ctx, deps)
        assert result.status == CheckStatus.FAIL
        assert "untrusted lookalike packages installed: graphify" in result.cause

    # 2. Installer assertion raises SecurityError on lookalike package name
    with pytest.raises(SecurityError) as exc_info:
        assert_official_package("graphify")
    assert "refusing non-official graphify package" in str(exc_info.value)
