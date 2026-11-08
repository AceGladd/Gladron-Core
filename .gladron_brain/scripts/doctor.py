"""Gladron diagnostic health and integrity engine CLI.

This script is what `gladron doctor` runs (the launcher and the README use that exact command).
Fixes are CLI-only; the API exposes read-only status and ASCII table views.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Bootstrap import path to locate backend package
backend_dir = Path(__file__).resolve().parents[2] / "backend"
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.codemap.provider import GraphSummary  # noqa: E402
from app.core.config import default_data_dir, ensure_data_dirs, load_settings  # noqa: E402
from app.core.errors import GladronError, ValidationFailure, VaultUnavailableError  # noqa: E402
from app.core.security import SecretVault  # noqa: E402
from app.core.types import ProbeResult  # noqa: E402
from app.db.models_core import Project  # noqa: E402
from app.db.session import make_engine, make_session_factory  # noqa: E402
from app.doctor.checks_core import core_checks  # noqa: E402
from app.doctor.checks_project import ProjectDeps, project_checks  # noqa: E402
from app.doctor.checks_tools import ToolDeps, tool_checks  # noqa: E402
from app.doctor.engine import (  # noqa: E402
    Check,
    CheckResult,
    CheckStatus,
    DoctorContext,
    DoctorEngine,
    FunctionCheck,
    apply_fixes,
)
from app.memory.brain_store import BrainStore  # noqa: E402
from app.techintel.tech_lock import TechLock, load_lock  # noqa: E402

logger = logging.getLogger(__name__)


def build_default_context(data_dir: Path | None = None) -> DoctorContext:
    """Construct standard diagnostic context from active settings, data directories, and database."""
    root_data = data_dir if data_dir is not None else default_data_dir()
    dirs = ensure_data_dirs(root_data)
    settings = load_settings(data_dir=root_data)

    repo_root = Path(__file__).resolve().parents[2]
    tech_lock_path = repo_root / "tech-lock.json"

    session_factory: sessionmaker[Session] | None = None
    if dirs.db_path.is_file():
        try:
            db_engine = make_engine(dirs.db_path)
            session_factory = make_session_factory(db_engine)
        except (sqlite3.Error, OSError, GladronError, SQLAlchemyError) as exc:
            logger.debug("Failed opening gladron database: %s", exc)

    def _project_ids() -> Sequence[str]:
        if session_factory is not None:
            try:
                with session_factory() as session:
                    rows = session.query(Project.id).all()
                    return tuple(str(r[0]) for r in rows)
            except (sqlite3.Error, OSError, GladronError, SQLAlchemyError) as exc:
                logger.debug("Failed querying project ids: %s", exc)
        if dirs.projects.is_dir():
            return tuple(p.name for p in dirs.projects.iterdir() if p.is_dir())
        return ()

    return DoctorContext(
        settings=settings,
        dirs=dirs,
        repo_root=repo_root,
        tech_lock_path=tech_lock_path,
        session_factory=session_factory,
        project_ids=_project_ids,
    )


def _build_project_deps(ctx: DoctorContext) -> ProjectDeps:
    """Build real collaborators bag for project diagnostic checks."""
    vault: SecretVault | None = None
    try:
        vault = SecretVault(index_path=ctx.dirs.root / "vault_index.json")
    except (VaultUnavailableError, GladronError, OSError) as exc:
        logger.debug("SecretVault unavailable: %s", exc)

    def _brain_for(pid: str) -> BrainStore:
        brain_path = ctx.dirs.projects / pid / ".gladron_brain"
        return BrainStore(brain_path)

    def _model_registry_age() -> timedelta | None:
        cache_file = ctx.dirs.cache / "models.json"
        if cache_file.is_file():
            try:
                mtime = datetime.fromtimestamp(cache_file.stat().st_mtime, tz=UTC)
                return ctx.clock() - mtime
            except OSError:
                return None
        return None

    def _adapter_probes() -> Mapping[str, ProbeResult]:
        probes: dict[str, ProbeResult] = {}
        try:
            from app.workers.agy_headless import AgyHeadlessAdapter, load_agy_facts

            facts = load_agy_facts()
            probes["agy_headless"] = AgyHeadlessAdapter(facts=facts).probe()
        except (GladronError, OSError, RuntimeError) as exc:
            probes["agy_headless"] = ProbeResult(
                name="agy_headless", ok=False, detail=str(exc)
            )
        probes["generic_cli"] = ProbeResult(
            name="generic_cli", ok=False, detail="No generic CLI manifest configured"
        )
        return probes

    def _get_registered_repos() -> Mapping[str, Path]:
        repos: dict[str, Path] = {}
        if ctx.session_factory is not None:
            try:
                with ctx.session_factory() as session:
                    projects = session.query(Project).all()
                    for p in projects:
                        repos[p.id] = Path(p.target_repo_path)
                    return repos
            except (sqlite3.Error, OSError, GladronError, SQLAlchemyError) as exc:
                logger.debug("Failed querying project repos: %s", exc)
        return repos

    registered_repos_map = _get_registered_repos()

    def _repo_for(pid: str) -> Path:
        return registered_repos_map.get(pid, ctx.dirs.projects / pid)

    def _codemap_status(pid: str) -> GraphSummary | None:
        meta_file = ctx.dirs.projects / pid / ".gladron_brain" / "codemap.json"
        if meta_file.is_file():
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return GraphSummary.model_validate(data)
            except (json.JSONDecodeError, OSError, ValidationFailure):
                return None
        return None

    def _codemap_provider_probes() -> Mapping[str, ProbeResult]:
        probes: dict[str, ProbeResult] = {}
        try:
            from app.codemap.graphify_provider import GraphifyProvider, load_facts

            facts = load_facts()
            provider = GraphifyProvider(
                command_prefix=[sys.executable, "-m", "graphify"],
                facts=facts,
                sandbox_home=ctx.dirs.root / "sandbox",
            )
            ok, reason = provider.probe()
            probes["graphify"] = ProbeResult(name="graphify", ok=ok, detail=reason)
        except (GladronError, OSError, RuntimeError) as exc:
            probes["graphify"] = ProbeResult(name="graphify", ok=False, detail=str(exc))
        try:
            from app.codemap.builtin_python import BuiltinAstProvider

            builtin_probe = BuiltinAstProvider().probe()
            probes["builtin"] = ProbeResult(
                name="builtin", ok=builtin_probe.ok, detail=builtin_probe.detail
            )
        except (GladronError, OSError, RuntimeError) as exc:
            probes["builtin"] = ProbeResult(name="builtin", ok=False, detail=str(exc))
        return probes

    def _hook_secret_ok(pid: str) -> bool:
        repo_path = _repo_for(pid)
        token_file = repo_path / ".git" / "gladron-push-token"
        return token_file.is_file()

    def _install_hooks_for_probe(path: Path) -> None:
        from app.git.hooks import render_pre_push

        hooks_dir = path / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "pre-push").write_text(render_pre_push(), encoding="utf-8")

    def _reinstall_hooks(pid: str) -> None:
        from app.git.hooks import render_pre_push

        repo_path = _repo_for(pid)
        hooks_dir = repo_path / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "pre-push").write_text(render_pre_push(), encoding="utf-8")

    def _radar_last_refresh() -> datetime | None:
        radar_file = ctx.dirs.cache / "techintel_radar.json"
        if radar_file.is_file():
            try:
                return datetime.fromtimestamp(radar_file.stat().st_mtime, tz=UTC)
            except OSError:
                return None
        return None

    return ProjectDeps(
        brain_for=_brain_for,
        vault=vault,
        model_registry_age=_model_registry_age,
        adapter_probes=_adapter_probes,
        repo_for=_repo_for,
        registered_repos=lambda: registered_repos_map,
        codemap_status=_codemap_status,
        codemap_provider_probes=_codemap_provider_probes,
        hook_secret_ok=_hook_secret_ok,
        install_hooks_for_probe=_install_hooks_for_probe,
        reinstall_hooks=_reinstall_hooks,
        codemap_env={"GRAPHIFY_BACKEND": "none", "GRAPHIFY_QUERY_LOG_DISABLE": "1"},
        radar_last_refresh=_radar_last_refresh,
    )


def _build_tool_deps(ctx: DoctorContext) -> ToolDeps:
    """Build real collaborators bag for external tool diagnostic checks."""

    def _tech_lock_loader() -> TechLock:
        return load_lock(ctx.tech_lock_path)

    npm_dir: Path | None = None
    frontend_dir = ctx.repo_root / "frontend"
    if frontend_dir.is_dir() and (frontend_dir / "package.json").is_file():
        npm_dir = frontend_dir

    return ToolDeps(tech_lock_loader=_tech_lock_loader, npm_dir=npm_dir)


def _make_fallback_check(id_: str, title_: str, group_: str, cause_: str) -> Check:
    def _fn(c: DoctorContext) -> CheckResult:
        return CheckResult(
            id=id_,
            title=title_,
            group=group_,
            status=CheckStatus.WARN,
            cause=cause_,
        )

    return FunctionCheck(
        id=id_,
        title=title_,
        group=group_,
        quick=True,
        fn=_fn,
    )


def build_engine(ctx: DoctorContext) -> DoctorEngine:
    """Assemble DoctorEngine containing all core, project, and tool checks."""
    checks: list[Check] = []

    # 1. Core checks
    try:
        checks.extend(core_checks())
    except (GladronError, OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.debug("Failed constructing core checks: %s", exc)
        checks.append(
            _make_fallback_check(
                "core.health",
                "Core runtime checks",
                "core",
                f"{type(exc).__name__} unavailable",
            )
        )

    # 2. Project checks
    try:
        proj_deps = _build_project_deps(ctx)
        checks.extend(project_checks(proj_deps))
    except (GladronError, OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.debug("Failed constructing project checks: %s", exc)
        checks.append(
            _make_fallback_check(
                "project.checks",
                "Project checks",
                "project",
                f"{type(exc).__name__} unavailable",
            )
        )

    # 3. Tool checks
    try:
        tool_deps = _build_tool_deps(ctx)
        checks.extend(tool_checks(tool_deps))
    except (GladronError, OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.debug("Failed constructing tool checks: %s", exc)
        checks.append(
            _make_fallback_check(
                "tools.checks",
                "Tool checks",
                "tools",
                f"{type(exc).__name__} unavailable",
            )
        )

    return DoctorEngine(checks)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for Gladron doctor health diagnostics."""
    parser = argparse.ArgumentParser(
        description="Gladron diagnostic health and integrity engine CLI",
        prog="gladron doctor",
    )
    parser.add_argument(
        "--quick", action="store_true", help="Run only fast diagnostic checks"
    )
    parser.add_argument("--json", action="store_true", help="Output only JSON report")
    parser.add_argument(
        "--only",
        action="append",
        dest="only",
        default=None,
        metavar="ID",
        help="Run only specific check id (repeatable)",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Prompt to apply available remediation for warnings and failures",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Gladron data directory override",
    )

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 3

    try:
        ctx = build_default_context(data_dir=args.data_dir)
        engine = build_engine(ctx)
        report = engine.run(ctx, quick=args.quick, only=args.only)
    except ValidationFailure as exc:
        sys.stderr.write(f"Validation error: {exc}\n")
        return 3
    except (GladronError, OSError, RuntimeError, TypeError, ValueError) as exc:
        sys.stderr.write(f"Doctor engine error: {exc}\n")
        return 3

    if args.fix:

        def confirm_fix(res: CheckResult) -> bool:
            fix = res.fix
            if fix is None:
                return False
            sys.stdout.write(f"\n[{res.id}] {res.title}\n")
            sys.stdout.write(f"Description: {fix.description}\n")
            sys.stdout.write(f"Command:     {fix.command}\n")
            if not sys.stdin.isatty():
                sys.stdout.write("Apply? [y/N]: N (non-interactive)\n")
                return False
            try:
                ans = input("Apply? [y/N]: ").strip().lower()
                return ans in ("y", "yes")
            except (EOFError, OSError):
                return False

        outcomes = apply_fixes(report, confirm=confirm_fix)
        if outcomes and not args.json:
            sys.stdout.write("\nFix outcomes:\n")
            for out in outcomes:
                applied_str = "APPLIED" if out.applied else "SKIPPED"
                sys.stdout.write(f"  [{out.check_id}] {applied_str}: {out.message}\n")

    if args.json:
        sys.stdout.write(report.to_json())
    else:
        sys.stdout.write(report.to_table())

    if report.overall == CheckStatus.FAIL:
        return 2
    if report.overall == CheckStatus.WARN:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
