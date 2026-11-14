"""Unit tests for project and tool diagnostic checks (M12.2)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, cast

import pytest

from app.codemap.provider import GraphSummary
from app.core.config import GatesPolicy, Settings, ensure_data_dirs
from app.core.errors import PathEscapeError, VaultUnavailableError
from app.core.paths import resolve_within
from app.core.security import SecretVault
from app.core.types import ProbeResult
from app.doctor.checks_core import core_checks
from app.doctor.checks_project import (
    ProjectDeps,
    check_brain_health,
    check_codemap_engine,
    check_codemap_freshness,
    check_desktop_exe_bundle,
    check_gates_config,
    check_hooks_push_guard,
    check_hooks_signed,
    check_leak_protection,
    check_llm_registry,
    check_processes_orphans,
    check_quarantine_leftovers,
    check_techlock_drift,
    check_vault_access,
    check_vault_providers,
    check_workers_adapters,
    check_worktrees_orphans,
    project_checks,
)
from app.doctor.checks_tools import (
    ToolDeps,
    check_self_dependency_audit,
    check_tools_gitleaks,
    check_tools_mutation,
    check_tools_playwright,
    check_tools_sbom,
    check_tools_sca,
    check_tools_semgrep,
    tool_checks,
)
from app.doctor.engine import (
    CheckStatus,
    DoctorContext,
    ToolOutput,
    ToolRunner,
    default_tool_runner,
)
from app.git.hooks import render_pre_push
from app.memory.brain_store import BrainStore
from app.techintel.tech_lock import Component, TechLock, WindowsInfo, dump_lock

CATALOG_CHECK_IDS: Final[set[str]] = {
    # Core checks (12)
    "os.version",
    "os.long_paths",
    "runtime.python",
    "runtime.node",
    "runtime.git",
    "git.identity",
    "venv.packages",
    "db.integrity",
    "db.migration",
    "events.chain",
    "api.bind",
    "disk.space",
    # Project checks (15)
    "brain.health",
    "vault.access",
    "vault.providers",
    "llm.registry",
    "workers.adapters",
    "hooks.signed",
    "hooks.push_guard",
    "leak.protection",
    "codemap.engine",
    "codemap.freshness",
    "techlock.drift",
    "quarantine.leftovers",
    "worktrees.orphans",
    "processes.orphans",
    "gates.config",
    # Tool checks (7)
    "tools.semgrep",
    "tools.gitleaks",
    "tools.sca",
    "tools.sbom",
    "tools.playwright",
    "tools.mutation",
    "self.dependency_audit",
}


def _make_dummy_ctx(
    tmp_path: Path,
    *,
    project_ids: Sequence[str] = ("proj1",),
    gates: GatesPolicy | None = None,
    run_tool: ToolRunner | None = None,
) -> DoctorContext:
    dirs = ensure_data_dirs(tmp_path / "data")
    settings = Settings(
        human_resume_attempts=3,
        module_timeout_minutes=45,
        verify_timeout_seconds=180,
        auto_pilot_max_modules=3,
        graph_blast_depth=3,
        techintel_refresh_hours=24,
        api_port=49152,
    )

    p_gates = gates if gates is not None else GatesPolicy()
    policy_path = tmp_path / "policy.toml"
    policy_path.write_text(
        f'[gates]\nmutation_mode = "{p_gates.mutation_mode}"\n'
        f'red_team_mode = "{p_gates.red_team_mode}"\n'
        f'ui_visual = "{p_gates.ui_visual}"\n'
        f"strict_mode = {str(p_gates.strict_mode).lower()}\n",
        encoding="utf-8",
    )

    lock_path = tmp_path / "tech-lock.json"
    if not lock_path.is_file():
        dummy_lock = {
            "schema": 1,
            "generated_at": "2026-01-01T00:00:00Z",
            "policy_sha256": "0" * 64,
            "components": [],
        }
        lock_path.write_text(json.dumps(dummy_lock), encoding="utf-8")

    def _default_tool_runner(args: Sequence[str], timeout_s: float) -> ToolOutput:
        return ToolOutput(0, "mock output\n", "", False)

    runner = run_tool if run_tool is not None else _default_tool_runner

    return DoctorContext(
        settings=settings,
        dirs=dirs,
        repo_root=tmp_path,
        tech_lock_path=lock_path,
        session_factory=None,
        project_ids=lambda: project_ids,
        run_tool=runner,
    )


class _FakeVault:
    def __init__(self, names: list[str], secrets: dict[str, str] | None = None) -> None:
        self._names = names
        self._secrets = secrets or {}
        self.fail_unavailable = False

    def list_names(self) -> list[str]:
        if self.fail_unavailable:
            raise VaultUnavailableError("credential store unavailable")
        return list(self._names)

    def get(self, name: str) -> str | None:
        return self._secrets.get(name)


def _make_dummy_deps(
    tmp_path: Path,
    *,
    vault: SecretVault | None = None,
    model_age: timedelta | None = timedelta(days=1),
    probes_ok: bool = True,
    hook_ok: bool = True,
    codemap_ok: bool = True,
) -> ProjectDeps:
    brain_dir = tmp_path / "brain"
    brain = BrainStore(brain_dir)
    brain.scaffold()

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)

    def _probe_installer(path: Path) -> None:
        hdir = path / ".git" / "hooks"
        hdir.mkdir(parents=True, exist_ok=True)
        (hdir / "pre-push").write_text(render_pre_push(), encoding="utf-8")
        (path / ".git" / "gladron-push-token").write_text("dummy_token", encoding="utf-8")

    return ProjectDeps(
        brain_for=lambda pid: brain,
        vault=vault,
        model_registry_age=lambda: model_age,
        adapter_probes=lambda: {
            "agy_headless": ProbeResult(name="agy_headless", ok=probes_ok, detail="ready"),
            "generic_cli": ProbeResult(name="generic_cli", ok=True, detail="fallback"),
        },
        repo_for=lambda pid: repo_dir,
        registered_repos=lambda: {"proj1": repo_dir},
        codemap_status=lambda pid: (
            GraphSummary(
                provider="graphify",
                provider_version="1.0.0",
                commit="abcd1234",
                node_count=10,
                edge_count=15,
                degraded=False,
                notes=["ok"],
            )
            if codemap_ok
            else None
        ),
        codemap_provider_probes=lambda: {
            "graphify": ProbeResult(name="graphify", ok=codemap_ok, detail="ready", version="0.2.0"),
            "builtin": ProbeResult(name="builtin", ok=True, detail="ready", version="1.0.0"),
        },
        hook_secret_ok=lambda pid: hook_ok,
        install_hooks_for_probe=_probe_installer,
        reinstall_hooks=lambda pid: None,
        codemap_env={"GRAPHIFY_BACKEND": "none", "GRAPHIFY_QUERY_LOG_DISABLE": "1"},
        radar_last_refresh=lambda: datetime.now(UTC) - timedelta(hours=2),
    )


def test_factories_catalog_completeness(tmp_path: Path) -> None:
    deps = _make_dummy_deps(tmp_path)
    tool_deps = ToolDeps(
        tech_lock_loader=lambda: TechLock(
            schema_=1,
            generated_at="2026-01-01T00:00:00Z",
            policy_sha256="0" * 64,
            components=[],
        ),
        npm_dir=None,
    )

    all_ids = (
        {c.id for c in core_checks()}
        | {c.id for c in project_checks(deps)}
        | {c.id for c in tool_checks(tool_deps)}
    )
    assert all_ids == CATALOG_CHECK_IDS


def test_check_brain_health(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path, project_ids=["proj1"])
    deps = _make_dummy_deps(tmp_path)

    # OK scenario
    res_ok = check_brain_health(ctx, deps)
    assert res_ok.status == CheckStatus.OK

    # Malformed rules line
    brain = deps.brain_for("proj1")
    rules_file = brain.root / "Rules.md"
    rules_file.write_text("- [R-001] bad rule without fields\n", encoding="utf-8")
    res_malformed = check_brain_health(ctx, deps)
    assert res_malformed.status == CheckStatus.WARN
    assert "malformed rule entries" in res_malformed.cause

    # Missing core file
    (brain.root / "Core.md").unlink()
    res_missing = check_brain_health(ctx, deps)
    assert res_missing.status == CheckStatus.FAIL
    assert "missing core brain files" in res_missing.cause


def test_check_vault_access(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)

    # Vault OK
    vault_ok = _FakeVault(["openai"])
    deps_ok = _make_dummy_deps(tmp_path, vault=cast(SecretVault, vault_ok))
    assert check_vault_access(ctx, deps_ok).status == CheckStatus.OK

    # Vault Unavailable -> FAIL
    vault_err = _FakeVault([])
    vault_err.fail_unavailable = True
    deps_err = _make_dummy_deps(tmp_path, vault=cast(SecretVault, vault_err))
    res_fail = check_vault_access(ctx, deps_err)
    assert res_fail.status == CheckStatus.FAIL
    assert "credential store unavailable" in res_fail.cause


def test_check_vault_providers_no_secret_leak(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)
    super_secret = "sk-live-super-secret-key-99999999"
    vault = _FakeVault(["openai", "anthropic"], {"openai": super_secret})
    deps = _make_dummy_deps(tmp_path, vault=cast(SecretVault, vault))

    res = check_vault_providers(ctx, deps)
    assert res.status == CheckStatus.OK
    # Secret must NEVER appear in result cause, data, or serialized JSON
    json_repr = json.dumps(res.data)
    assert super_secret not in json_repr
    assert super_secret not in res.cause
    assert "openai" in json_repr
    assert "anthropic" in json_repr

    # Provider ping failure -> WARN
    ctx_ping = DoctorContext(
        settings=ctx.settings,
        dirs=ctx.dirs,
        repo_root=tmp_path,
        tech_lock_path=ctx.tech_lock_path,
        session_factory=None,
        project_ids=lambda: ("proj1",),
        provider_ping=lambda name: name != "openai",
    )
    res_ping = check_vault_providers(ctx_ping, deps)
    assert res_ping.status == CheckStatus.WARN
    assert "provider unreachable: openai" in res_ping.cause


def test_check_llm_registry(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)

    # OK age (1 day)
    deps_ok = _make_dummy_deps(tmp_path, model_age=timedelta(days=1))
    assert check_llm_registry(ctx, deps_ok).status == CheckStatus.OK

    # Never refreshed but seeded catalog (M14.3) -> OK
    deps_none = _make_dummy_deps(tmp_path, model_age=None)
    res_none = check_llm_registry(ctx, deps_none)
    assert res_none.status == CheckStatus.OK
    assert "seeded catalog" in res_none.cause
    assert res_none.data.get("seeded") is True

    # Stale (> 7 days) -> WARN
    deps_stale = _make_dummy_deps(tmp_path, model_age=timedelta(days=10))
    res_stale = check_llm_registry(ctx, deps_stale)
    assert res_stale.status == CheckStatus.WARN
    assert "10 days old" in res_stale.cause


def test_check_workers_adapters(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)

    # OK scenario
    deps_ok = _make_dummy_deps(tmp_path, probes_ok=True)
    assert check_workers_adapters(ctx, deps_ok).status == CheckStatus.OK

    # Primary adapter fails, fallback passes -> WARN
    deps_fallback = _make_dummy_deps(tmp_path, probes_ok=False)
    res_warn = check_workers_adapters(ctx, deps_fallback)
    assert res_warn.status == CheckStatus.WARN
    assert "primary adapter agy_headless not ok" in res_warn.cause

    # No adapter ok -> FAIL
    object.__setattr__(
        deps_fallback,
        "adapter_probes",
        lambda: {"agy": ProbeResult(name="agy", ok=False, detail="err")},
    )
    res_fail = check_workers_adapters(ctx, deps_fallback)
    assert res_fail.status == CheckStatus.FAIL


def test_check_hooks_signed_and_fix(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path, project_ids=["proj1"])
    deps = _make_dummy_deps(tmp_path, hook_ok=True)
    repo = deps.repo_for("proj1")
    hooks_dir = repo / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    # Initially missing hooks -> FAIL
    res_missing = check_hooks_signed(ctx, deps)
    assert res_missing.status == CheckStatus.FAIL
    assert res_missing.fix is not None

    reinstalled = False

    def _mock_reinstall(pid: str) -> None:
        nonlocal reinstalled
        reinstalled = True
        (hooks_dir / "post-commit").write_text("# GLADRON-MANAGED v1\n", encoding="utf-8")
        (hooks_dir / "pre-push").write_text("# GLADRON-MANAGED v1\n", encoding="utf-8")

    object.__setattr__(deps, "reinstall_hooks", _mock_reinstall)
    assert res_missing.fix.apply is not None
    res_missing.fix.apply()
    assert reinstalled

    # After reinstall -> OK
    assert check_hooks_signed(ctx, deps).status == CheckStatus.OK


def test_check_hooks_push_guard_live_git(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path, run_tool=default_tool_runner)
    deps = _make_dummy_deps(tmp_path)

    # Guard active with real pre-push hook script -> OK
    res_active = check_hooks_push_guard(ctx, deps)
    assert res_active.status == CheckStatus.OK

    # Guard inactive (installer that installs nothing) -> FAIL
    object.__setattr__(deps, "install_hooks_for_probe", lambda p: None)
    res_inactive = check_hooks_push_guard(ctx, deps)
    assert res_inactive.status == CheckStatus.FAIL
    assert "push guard is not active" in res_inactive.cause

    # Assert throwaway directory is deleted
    assert not list(ctx.dirs.cache.glob("probe_push_guard_*"))


def test_check_leak_protection_and_fix(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path, project_ids=["proj1"])
    deps = _make_dummy_deps(tmp_path)
    repo = deps.repo_for("proj1")
    (repo / ".git").mkdir(parents=True, exist_ok=True)

    # Missing leak lines -> WARN with fix
    res_warn = check_leak_protection(ctx, deps)
    assert res_warn.status == CheckStatus.WARN
    assert res_warn.fix is not None

    # Apply fix
    assert res_warn.fix.apply is not None
    res_warn.fix.apply()

    exclude_file = repo / ".git" / "info" / "exclude"
    content = exclude_file.read_text(encoding="utf-8")
    assert ".gladron/" in content
    assert "graphify-out/" in content

    # Now OK
    assert check_leak_protection(ctx, deps).status == CheckStatus.OK


def test_check_codemap_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_dummy_ctx(tmp_path)
    deps = _make_dummy_deps(tmp_path, codemap_ok=True)

    # OK scenario
    assert check_codemap_engine(ctx, deps).status == CheckStatus.OK

    # Missing hardening env vars -> FAIL
    object.__setattr__(deps, "codemap_env", {})
    res_unhardened = check_codemap_engine(ctx, deps)
    assert res_unhardened.status == CheckStatus.FAIL
    assert "hardening variables missing" in res_unhardened.cause

    # Untrusted lookalike package -> FAIL
    object.__setattr__(deps, "codemap_env", {"GRAPHIFY_BACKEND": "none", "GRAPHIFY_QUERY_LOG_DISABLE": "1"})
    import importlib.metadata

    orig_version = importlib.metadata.version

    def _mock_version(pkg: str) -> str:
        if pkg == "graphify":
            return "0.0.1"
        return orig_version(pkg)

    monkeypatch.setattr(importlib.metadata, "version", _mock_version)
    res_lookalike = check_codemap_engine(ctx, deps)
    assert res_lookalike.status == CheckStatus.FAIL
    assert "lookalike" in res_lookalike.cause


def test_check_codemap_freshness(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path, project_ids=["proj1"])
    # No map built -> WARN
    deps_no_map = _make_dummy_deps(tmp_path, codemap_ok=False)
    assert check_codemap_freshness(ctx, deps_no_map).status == CheckStatus.WARN

    # Map matched with HEAD -> OK
    deps_ok = _make_dummy_ctx(tmp_path, run_tool=lambda args, to: ToolOutput(0, "abcd1234\n", "", False))
    deps = _make_dummy_deps(tmp_path, codemap_ok=True)
    assert check_codemap_freshness(deps_ok, deps).status == CheckStatus.OK

    # Map behind HEAD -> WARN
    deps_behind = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "diffsha1\n" if "rev-parse" in args else "3\n", "", False),
    )
    res_behind = check_codemap_freshness(deps_behind, deps)
    assert res_behind.status == CheckStatus.WARN
    assert "behind HEAD" in res_behind.cause


def test_check_techlock_drift(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)
    deps = _make_dummy_deps(tmp_path)

    # OK scenario
    assert check_techlock_drift(ctx, deps).status == CheckStatus.OK

    # Never refreshed -> WARN
    object.__setattr__(deps, "radar_last_refresh", lambda: None)
    assert check_techlock_drift(ctx, deps).status == CheckStatus.WARN

    # Major version bump in lock -> WARN
    comp_major = Component(
        id="somepkg",
        kind="tool",
        pinned="1.0.0",
        latest_stable="2.0.0",
        pinned_released_at="2026-01-01T00:00:00Z",
        latest_released_at="2026-01-01T00:00:00Z",
        status="CURRENT",
        eol_date=None,
        vulns=[],
        license="MIT",
        windows=WindowsInfo(binary_artifact=True, native_build_required=False),
        rejected_newer=[],
        sources=[],
        decision="keep",
        adr=None,
    )
    lock_major = TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=[comp_major],
    )
    (tmp_path / "tech-lock.json").write_text(dump_lock(lock_major), encoding="utf-8")
    object.__setattr__(deps, "radar_last_refresh", lambda: datetime.now(UTC) - timedelta(hours=2))
    res_major = check_techlock_drift(ctx, deps)
    assert res_major.status == CheckStatus.WARN
    assert "behind latest by a major" in res_major.cause


def test_check_quarantine_leftovers_and_safety(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)
    deps = _make_dummy_deps(tmp_path)

    # Clean
    assert check_quarantine_leftovers(ctx, deps).status == CheckStatus.OK

    # Leftover directory inside quarantine
    q_dir = ctx.dirs.root / "quarantine"
    leftover = q_dir / "leftover_abc"
    leftover.mkdir(parents=True, exist_ok=True)

    res_warn = check_quarantine_leftovers(ctx, deps)
    assert res_warn.status == CheckStatus.WARN
    assert res_warn.fix is not None
    assert res_warn.fix.apply is not None
    res_warn.fix.apply()
    assert not leftover.exists()

    # Safety: resolve_within refuses path outside
    with pytest.raises(PathEscapeError):
        resolve_within(tmp_path / "outside_dir", [ctx.dirs.root])


def test_check_worktrees_orphans_and_safety(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)
    deps = _make_dummy_deps(tmp_path)

    orphan = ctx.dirs.worktrees / "orphan_worktree"
    orphan.mkdir(parents=True, exist_ok=True)

    res_warn = check_worktrees_orphans(ctx, deps)
    assert res_warn.status == CheckStatus.WARN
    assert res_warn.fix is not None
    assert res_warn.fix.apply is not None
    res_warn.fix.apply()
    assert not orphan.exists()


def test_check_processes_orphans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_dummy_ctx(tmp_path)
    deps = _make_dummy_deps(tmp_path)

    # Clean scenario
    assert check_processes_orphans(ctx, deps).status == CheckStatus.OK

    # Orphan process detected
    class _FakeProcess:
        def __init__(self, pid: int, cmdline_args: list[str]) -> None:
            self.pid = pid
            self._cmdline = cmdline_args
            self.info = {"pid": pid, "cmdline": cmdline_args}
            self.terminated = False

        def cmdline(self) -> list[str]:
            return self._cmdline

        def terminate(self) -> None:
            self.terminated = True

    fake_proc = _FakeProcess(9999, ["worker.exe", f"--data-dir={ctx.dirs.root}"])
    import psutil

    monkeypatch.setattr(psutil, "process_iter", lambda attrs: [fake_proc])

    res_warn = check_processes_orphans(ctx, deps)
    assert res_warn.status == CheckStatus.WARN
    assert res_warn.fix is not None
    assert res_warn.fix.apply is not None
    res_warn.fix.apply()
    assert fake_proc.terminated


def test_check_gates_config(tmp_path: Path) -> None:
    # Valid default gates
    ctx_ok = _make_dummy_ctx(tmp_path, gates=GatesPolicy())
    deps = _make_dummy_deps(tmp_path)
    assert check_gates_config(ctx_ok, deps).status == CheckStatus.OK

    # Invalid mode in policy file -> FAIL
    (tmp_path / "policy.toml").write_text("[gates]\nmutation_mode = 'invalid_mode'\n", encoding="utf-8")
    assert check_gates_config(ctx_ok, deps).status == CheckStatus.FAIL

    # Red team block_high without provider -> WARN (or FAIL with strict_mode)
    (tmp_path / "policy.toml").write_text(
        "[gates]\nred_team_mode = 'block_high'\nstrict_mode = false\n",
        encoding="utf-8",
    )
    assert check_gates_config(ctx_ok, deps).status == CheckStatus.WARN

    (tmp_path / "policy.toml").write_text(
        "[gates]\nred_team_mode = 'block_high'\nstrict_mode = true\n",
        encoding="utf-8",
    )
    assert check_gates_config(ctx_ok, deps).status == CheckStatus.FAIL


def test_tool_checks_and_strict_mode(tmp_path: Path) -> None:
    tool_deps = ToolDeps(
        tech_lock_loader=lambda: TechLock(
            schema_=1,
            generated_at="2026-01-01T00:00:00Z",
            policy_sha256="0" * 64,
            components=[
                Component(
                    id="semgrep",
                    kind="tool",
                    pinned="1.90.0",
                    pinned_released_at="2026-01-01T00:00:00Z",
                    latest_stable="1.90.0",
                    latest_released_at="2026-01-01T00:00:00Z",
                    status="CURRENT",
                    eol_date=None,
                    vulns=[],
                    license="LGPL-2.1",
                    windows=WindowsInfo(binary_artifact=True, native_build_required=False),
                    rejected_newer=[],
                    sources=[],
                    decision="keep",
                    adr=None,
                )
            ],
        ),
        npm_dir=None,
    )

    # Non-strict mode: tool missing -> WARN
    ctx_non_strict = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(127, "", "not found", False),
    )
    res_semgrep_warn = check_tools_semgrep(ctx_non_strict, tool_deps)
    assert res_semgrep_warn.status == CheckStatus.WARN

    res_gitleaks_warn = check_tools_gitleaks(ctx_non_strict, tool_deps)
    assert res_gitleaks_warn.status == CheckStatus.WARN

    res_sca_warn = check_tools_sca(ctx_non_strict, tool_deps)
    assert res_sca_warn.status == CheckStatus.WARN

    # Strict mode: tool missing -> FAIL
    ctx_strict = _make_dummy_ctx(
        tmp_path,
        gates=GatesPolicy(strict_mode=True),
        run_tool=lambda args, to: ToolOutput(127, "", "not found", False),
    )
    res_semgrep_fail = check_tools_semgrep(ctx_strict, tool_deps)
    assert res_semgrep_fail.status == CheckStatus.FAIL

    res_gitleaks_fail = check_tools_gitleaks(ctx_strict, tool_deps)
    assert res_gitleaks_fail.status == CheckStatus.FAIL

    res_sca_fail = check_tools_sca(ctx_strict, tool_deps)
    assert res_sca_fail.status == CheckStatus.FAIL

    # Tool version OK and mismatch
    ctx_match = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "semgrep 1.90.0\n", "", False),
    )
    assert check_tools_semgrep(ctx_match, tool_deps).status == CheckStatus.OK

    ctx_mismatch = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "semgrep 1.80.0\n", "", False),
    )
    res_mismatch = check_tools_semgrep(ctx_mismatch, tool_deps)
    assert res_mismatch.status == CheckStatus.WARN
    assert "version mismatch" in res_mismatch.cause

    # Gitleaks OK
    ctx_gl_ok = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "gitleaks v8.18.0\n", "", False),
    )
    assert check_tools_gitleaks(ctx_gl_ok, tool_deps).status == CheckStatus.OK

    # SCA OK
    ctx_sca_ok = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "pip-audit 2.7.0\n", "", False),
    )
    assert check_tools_sca(ctx_sca_ok, tool_deps).status == CheckStatus.OK

    # SBOM check (built-in OK)
    assert check_tools_sbom(ctx_sca_ok, tool_deps).status == CheckStatus.OK

    # Playwright check (present vs missing)
    ctx_pw_ok = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "Version 1.40.0\n", "", False),
    )
    assert check_tools_playwright(ctx_pw_ok, tool_deps).status == CheckStatus.OK
    assert check_tools_playwright(ctx_non_strict, tool_deps).status == CheckStatus.WARN

    # Mutation check (present vs missing)
    assert check_tools_mutation(ctx_pw_ok, tool_deps).status == CheckStatus.OK


def test_dependency_audit(tmp_path: Path) -> None:
    tool_deps = ToolDeps(
        tech_lock_loader=lambda: TechLock(
            schema_=1,
            generated_at="2026-01-01T00:00:00Z",
            policy_sha256="0" * 64,
            components=[],
        ),
        npm_dir=None,
    )

    # Clean audit -> OK
    ctx_ok = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, json.dumps({"dependencies": []}), "", False),
    )
    assert check_self_dependency_audit(ctx_ok, tool_deps).status == CheckStatus.OK

    # Moderate vulnerability -> WARN
    mod_json = json.dumps(
        {
            "dependencies": [
                {
                    "name": "mod-pkg",
                    "vulns": [{"id": "PYSEC-2026-002", "severity": "MODERATE"}],
                }
            ]
        }
    )
    ctx_mod = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(1, mod_json, "", False),
    )
    res_mod = check_self_dependency_audit(ctx_mod, tool_deps)
    assert res_mod.status == CheckStatus.WARN

    # Vulnerability audit -> FAIL on High
    vuln_json = json.dumps(
        {
            "dependencies": [
                {
                    "name": "insecure-pkg",
                    "vulns": [{"id": "PYSEC-2026-001", "severity": "HIGH"}],
                }
            ]
        }
    )
    ctx_vuln = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(1, vuln_json, "", False),
    )
    res_fail = check_self_dependency_audit(ctx_vuln, tool_deps)
    assert res_fail.status == CheckStatus.FAIL
    advisories = res_fail.data.get("advisories")
    assert isinstance(advisories, (list, tuple, str))
    assert "PYSEC-2026-001" in advisories

    # Missing pip-audit -> WARN
    ctx_missing = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(127, "", "not found", False),
    )
    assert check_self_dependency_audit(ctx_missing, tool_deps).status == CheckStatus.WARN

    # With npm_dir and npm audit
    npm_dir = tmp_path / "frontend"
    npm_dir.mkdir(parents=True, exist_ok=True)
    tool_deps_npm = ToolDeps(
        tech_lock_loader=lambda: TechLock(
            schema_=1,
            generated_at="2026-01-01T00:00:00Z",
            policy_sha256="0" * 64,
            components=[],
        ),
        npm_dir=npm_dir,
    )
    ctx_npm_missing = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: (
            ToolOutput(127, "", "not found", False) if "npm" in args else ToolOutput(0, "{}", "", False)
        ),
    )
    assert check_self_dependency_audit(ctx_npm_missing, tool_deps_npm).status == CheckStatus.WARN


def test_check_desktop_exe_bundle_missing_and_empty(tmp_path: Path) -> None:
    """Warn with build fix action when GladronCore.exe or tauri.conf.json is missing or empty."""
    res_missing = check_desktop_exe_bundle(tmp_path)
    assert res_missing.id == "desktop.exe"
    assert res_missing.group == "desktop"
    assert res_missing.status == CheckStatus.WARN
    assert res_missing.fix is not None
    assert "scripts/build_exe.ps1" in (res_missing.fix.command or "")

    conf_path = tmp_path / "src-tauri" / "tauri.conf.json"
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    conf_path.write_text('{"productName":"GladronCore"}\n', encoding="utf-8")

    exe_path = tmp_path / "GladronCore.exe"
    exe_path.write_bytes(b"")
    res_empty = check_desktop_exe_bundle(tmp_path)
    assert res_empty.status == CheckStatus.WARN

    exe_path.write_bytes(b"MZ")
    conf_path.unlink()
    res_no_conf = check_desktop_exe_bundle(tmp_path)
    assert res_no_conf.status == CheckStatus.WARN


def test_check_desktop_exe_bundle_present(tmp_path: Path) -> None:
    """Return OK when non-empty GladronCore.exe and src-tauri/tauri.conf.json both exist."""
    exe_path = tmp_path / "GladronCore.exe"
    exe_path.write_bytes(b"MZ-test-binary")
    conf_path = tmp_path / "src-tauri" / "tauri.conf.json"
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    conf_path.write_text('{"productName":"GladronCore"}\n', encoding="utf-8")

    res_ok = check_desktop_exe_bundle(tmp_path)
    assert res_ok.id == "desktop.exe"
    assert res_ok.group == "desktop"
    assert res_ok.status == CheckStatus.OK
    assert res_ok.cause == ""
    assert res_ok.fix is None

