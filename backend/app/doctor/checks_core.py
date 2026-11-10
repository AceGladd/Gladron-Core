"""Core diagnostic checks for Gladron system environment, runtimes, DB, and network (M12.1)."""

from __future__ import annotations

import ast
import contextlib
import importlib.metadata
import logging
import re
import shutil
import socket
import sys
from pathlib import Path
from typing import Final

from app.core.redactor import get_redactor
from app.doctor.engine import Check, CheckResult, CheckStatus, DoctorContext, FixAction, FunctionCheck
from app.techintel.tech_lock import load_lock

logger = logging.getLogger(__name__)

DECLARED_PACKAGES: Final[tuple[str, ...]] = (
    # RUNTIME
    "fastapi",
    "uvicorn",
    "websockets",
    "pydantic",
    "sqlalchemy",
    "alembic",
    "httpx",
    "watchdog",
    "keyring",
    "windows-toasts",
    "pystray",
    "pillow",
    "mcp",
    "tree-sitter",
    "tree-sitter-python",
    "tree-sitter-typescript",
    # RUNTIME_EXTRA
    "playwright",
    "psutil",
    "packaging",
    "jsonschema",
    # DEV
    "pytest",
    "pytest-asyncio",
    "pytest-cov",
    "hypothesis",
    "coverage",
    "ruff",
    "mypy",
    "bandit",
    "pip-audit",
    "types-psutil",
)


def get_declared_packages(repo_root: Path) -> tuple[str, ...]:
    """Load package list from scripts/make_requirements.py or fallback to DECLARED_PACKAGES."""
    make_req = repo_root / "scripts" / "make_requirements.py"
    if make_req.is_file():
        try:
            content = make_req.read_text(encoding="utf-8")
            tree = ast.parse(content)
            names: list[str] = []
            for stmt in tree.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and isinstance(stmt.value, ast.Tuple)
                    and any(
                        isinstance(target, ast.Name)
                        and target.id in ("RUNTIME", "RUNTIME_EXTRA", "DEV")
                        for target in stmt.targets
                    )
                ):
                    names.extend(
                        elt.value
                        for elt in stmt.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    )
            if names:
                return tuple(names)
        except (OSError, SyntaxError) as exc:
            logger.debug("Failed to read requirements script: %s", exc)
    return DECLARED_PACKAGES


def check_os_version(ctx: DoctorContext) -> CheckResult:
    """Verify host operating system build version."""
    ver_str = ctx.platform_version().strip()
    m = re.match(r"^10\.0\.(\d+)", ver_str)
    if not m:
        return CheckResult(
            id="os.version",
            title="Windows version",
            group="os",
            status=CheckStatus.FAIL,
            cause=f"unparsable OS version: {ver_str}",
            data={"platform_version": ver_str},
        )
    build = int(m.group(1))
    if build >= 22000:
        return CheckResult(
            id="os.version",
            title="Windows version",
            group="os",
            status=CheckStatus.OK,
            cause="",
            data={"build": build, "platform_version": ver_str},
        )
    if 19041 <= build < 22000:
        return CheckResult(
            id="os.version",
            title="Windows version",
            group="os",
            status=CheckStatus.WARN,
            cause="Windows 10 is not a target platform",
            data={"build": build, "platform_version": ver_str},
        )
    return CheckResult(
        id="os.version",
        title="Windows version",
        group="os",
        status=CheckStatus.FAIL,
        cause=f"unsupported Windows build {build} (< 19041)",
        data={"build": build, "platform_version": ver_str},
    )


def check_os_long_paths(ctx: DoctorContext) -> CheckResult:
    """Check whether Win32 LongPathsEnabled is set in the Windows registry."""
    out = ctx.run_tool(
        ["reg", "query", r"HKLM\SYSTEM\CurrentControlSet\Control\FileSystem", "/v", "LongPathsEnabled"],
        10.0,
    )
    if out.timed_out or out.returncode == 127:
        return CheckResult(
            id="os.long_paths",
            title="Win32 long paths",
            group="os",
            status=CheckStatus.WARN,
            cause="cannot read registry",
        )
    if "0x1" in out.stdout:
        return CheckResult(
            id="os.long_paths",
            title="Win32 long paths",
            group="os",
            status=CheckStatus.OK,
            cause="",
        )
    if "0x0" in out.stdout:
        cmd = (
            "Set-ItemProperty -Path "
            "'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\FileSystem' "
            "-Name 'LongPathsEnabled' -Value 1"
        )
        fix = FixAction(
            description="Enable Win32 long paths in registry",
            command=cmd,
            reversible=False,
            apply=None,
        )
        return CheckResult(
            id="os.long_paths",
            title="Win32 long paths",
            group="os",
            status=CheckStatus.WARN,
            cause="long paths are disabled in registry",
            fix=fix,
        )
    return CheckResult(
        id="os.long_paths",
        title="Win32 long paths",
        group="os",
        status=CheckStatus.WARN,
        cause="cannot read registry",
    )


def check_runtime_python(ctx: DoctorContext) -> CheckResult:
    """Verify running Python matches minimum 3.11 and locked minor version."""
    if (sys.version_info.major, sys.version_info.minor) < (3, 11):
        return CheckResult(
            id="runtime.python",
            title="Python runtime version",
            group="runtime",
            status=CheckStatus.FAIL,
            cause=f"Python 3.11+ required (found {sys.version_info.major}.{sys.version_info.minor})",
        )
    if not ctx.tech_lock_path.is_file():
        return CheckResult(
            id="runtime.python",
            title="Python runtime version",
            group="runtime",
            status=CheckStatus.WARN,
            cause="tech-lock has no python entry",
        )
    try:
        lock = load_lock(ctx.tech_lock_path)
        pinned = lock.pinned_version("python")
    except Exception:
        return CheckResult(
            id="runtime.python",
            title="Python runtime version",
            group="runtime",
            status=CheckStatus.WARN,
            cause="tech-lock has no python entry",
        )
    if not pinned:
        return CheckResult(
            id="runtime.python",
            title="Python runtime version",
            group="runtime",
            status=CheckStatus.WARN,
            cause="tech-lock has no python entry",
        )
    m = re.match(r"^(\d+)\.(\d+)", pinned)
    if not m:
        return CheckResult(
            id="runtime.python",
            title="Python runtime version",
            group="runtime",
            status=CheckStatus.WARN,
            cause=f"invalid python version in tech-lock: {pinned}",
        )
    pin_major, pin_minor = int(m.group(1)), int(m.group(2))
    if sys.version_info.major == pin_major and sys.version_info.minor == pin_minor:
        return CheckResult(
            id="runtime.python",
            title="Python runtime version",
            group="runtime",
            status=CheckStatus.OK,
            cause="",
            data={"version": f"{sys.version_info.major}.{sys.version_info.minor}", "pinned": pinned},
        )
    cause_msg = (
        f"Python minor mismatch: {sys.version_info.major}.{sys.version_info.minor} "
        f"vs locked {pin_major}.{pin_minor}"
    )
    return CheckResult(
        id="runtime.python",
        title="Python runtime version",
        group="runtime",
        status=CheckStatus.WARN,
        cause=cause_msg,
        data={"version": f"{sys.version_info.major}.{sys.version_info.minor}", "pinned": pinned},
    )


def check_runtime_node(ctx: DoctorContext) -> CheckResult:
    """Verify Node.js executable presence and locked version."""
    out = ctx.run_tool(["node", "--version"], 10.0)
    if out.timed_out or out.returncode == 127 or "not found" in out.stderr.lower():
        return CheckResult(
            id="runtime.node",
            title="Node.js runtime",
            group="runtime",
            status=CheckStatus.WARN,
            cause="node executable not found",
        )
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out.stdout)
    if not m:
        return CheckResult(
            id="runtime.node",
            title="Node.js runtime",
            group="runtime",
            status=CheckStatus.WARN,
            cause=f"unable to parse node version from: {out.stdout.strip()[:60]}",
        )
    actual_triple = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    actual_str = f"{actual_triple[0]}.{actual_triple[1]}.{actual_triple[2]}"
    pinned_triple: tuple[int, int, int] | None = None
    pinned_str: str | None = None
    if ctx.tech_lock_path.is_file():
        with contextlib.suppress(Exception):
            lock = load_lock(ctx.tech_lock_path)
            pinned_str = lock.pinned_version("node")
            if pinned_str:
                pm = re.search(r"(\d+)\.(\d+)\.(\d+)", pinned_str)
                if pm:
                    pinned_triple = (int(pm.group(1)), int(pm.group(2)), int(pm.group(3)))
    if pinned_triple is None:
        return CheckResult(
            id="runtime.node",
            title="Node.js runtime",
            group="runtime",
            status=CheckStatus.OK,
            cause="",
            data={"version": actual_str},
        )
    if actual_triple == pinned_triple:
        return CheckResult(
            id="runtime.node",
            title="Node.js runtime",
            group="runtime",
            status=CheckStatus.OK,
            cause="",
            data={"version": actual_str, "pinned": pinned_str},
        )
    return CheckResult(
        id="runtime.node",
        title="Node.js runtime",
        group="runtime",
        status=CheckStatus.WARN,
        cause=f"node version mismatch: {actual_str} vs locked {pinned_str}",
        data={"version": actual_str, "pinned": pinned_str},
    )


def check_runtime_git(ctx: DoctorContext) -> CheckResult:
    """Verify Git executable presence and locked version."""
    out = ctx.run_tool(["git", "--version"], 10.0)
    if out.timed_out or out.returncode == 127 or "not found" in out.stderr.lower():
        return CheckResult(
            id="runtime.git",
            title="Git runtime",
            group="runtime",
            status=CheckStatus.FAIL,
            cause="git executable not found",
        )
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out.stdout)
    if not m:
        return CheckResult(
            id="runtime.git",
            title="Git runtime",
            group="runtime",
            status=CheckStatus.WARN,
            cause=f"unable to parse git version from: {out.stdout.strip()[:60]}",
        )
    actual_triple = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    actual_str = f"{actual_triple[0]}.{actual_triple[1]}.{actual_triple[2]}"
    pinned_triple: tuple[int, int, int] | None = None
    pinned_str: str | None = None
    if ctx.tech_lock_path.is_file():
        with contextlib.suppress(Exception):
            lock = load_lock(ctx.tech_lock_path)
            pinned_str = lock.pinned_version("git") or lock.pinned_version("git-for-windows")
            if pinned_str:
                pm = re.search(r"(\d+)\.(\d+)\.(\d+)", pinned_str)
                if pm:
                    pinned_triple = (int(pm.group(1)), int(pm.group(2)), int(pm.group(3)))
    if pinned_triple is None:
        return CheckResult(
            id="runtime.git",
            title="Git runtime",
            group="runtime",
            status=CheckStatus.OK,
            cause="",
            data={"version": actual_str},
        )
    if actual_triple == pinned_triple:
        return CheckResult(
            id="runtime.git",
            title="Git runtime",
            group="runtime",
            status=CheckStatus.OK,
            cause="",
            data={"version": actual_str, "pinned": pinned_str},
        )
    return CheckResult(
        id="runtime.git",
        title="Git runtime",
        group="runtime",
        status=CheckStatus.WARN,
        cause=f"git version mismatch: {actual_str} vs locked {pinned_str}",
        data={"version": actual_str, "pinned": pinned_str},
    )


def check_git_identity(ctx: DoctorContext) -> CheckResult:
    """Verify Git user.name and user.email configuration."""
    name_out = ctx.run_tool(["git", "config", "user.name"], 10.0)
    email_out = ctx.run_tool(["git", "config", "user.email"], 10.0)
    has_name = name_out.returncode == 0 and bool(name_out.stdout.strip())
    has_email = email_out.returncode == 0 and bool(email_out.stdout.strip())
    if has_name and has_email:
        return CheckResult(
            id="git.identity",
            title="Git identity",
            group="git",
            status=CheckStatus.OK,
            cause="",
            data={"user.name": name_out.stdout.strip(), "user.email": email_out.stdout.strip()},
        )
    fix = FixAction(
        description="Configure git identity",
        command='git config --global user.name "<your name>"',
        reversible=False,
        apply=None,
    )
    return CheckResult(
        id="git.identity",
        title="Git identity",
        group="git",
        status=CheckStatus.WARN,
        cause="git user.name or user.email not configured",
        fix=fix,
    )


def check_venv_packages(ctx: DoctorContext) -> CheckResult:
    """Verify virtualenv installed packages match tech-lock and pip check passes."""
    packages = get_declared_packages(ctx.repo_root)
    lock = None
    if ctx.tech_lock_path.is_file():
        with contextlib.suppress(Exception):
            lock = load_lock(ctx.tech_lock_path)

    missing: list[str] = []
    mismatches: list[str] = []
    for pkg in packages:
        try:
            actual_ver = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            missing.append(pkg)
            continue
        if lock is not None:
            pinned = lock.pinned_version(pkg)
            if pinned is not None and actual_ver != pinned:
                mismatches.append(f"{pkg} ({actual_ver} != {pinned})")

    if missing:
        return CheckResult(
            id="venv.packages",
            title="Virtualenv packages",
            group="runtime",
            status=CheckStatus.FAIL,
            cause=f"missing packages: {', '.join(missing[:5])}",
            data={"missing": missing},
        )

    pip_out = ctx.run_tool([sys.executable, "-m", "pip", "check"], 30.0)
    pip_failed = pip_out.returncode != 0
    if mismatches:
        cause = f"version mismatches: {', '.join(mismatches[:5])}"
        if pip_failed:
            cause += "; pip check failed"
        return CheckResult(
            id="venv.packages",
            title="Virtualenv packages",
            group="runtime",
            status=CheckStatus.WARN,
            cause=cause,
            data={"mismatches": mismatches, "pip_check": pip_out.stdout.strip()},
        )
    if pip_failed:
        return CheckResult(
            id="venv.packages",
            title="Virtualenv packages",
            group="runtime",
            status=CheckStatus.WARN,
            cause="pip check reported broken dependencies",
            data={"pip_check": pip_out.stdout.strip()},
        )
    return CheckResult(
        id="venv.packages",
        title="Virtualenv packages",
        group="runtime",
        status=CheckStatus.OK,
        cause="",
    )


def check_db_integrity(ctx: DoctorContext) -> CheckResult:
    """Run SQLite integrity_check on the application database."""
    if not ctx.dirs.db_path.is_file():
        return CheckResult(
            id="db.integrity",
            title="Database integrity",
            group="db",
            status=CheckStatus.WARN,
            cause="database not created yet",
        )
    try:
        import sqlite3

        posix_path = ctx.dirs.db_path.as_posix()
        uri = f"file:{posix_path}?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            cursor = conn.cursor()
            cursor.execute("PRAGMA integrity_check;")
            rows = cursor.fetchall()
            if rows == [("ok",)]:
                return CheckResult(
                    id="db.integrity",
                    title="Database integrity",
                    group="db",
                    status=CheckStatus.OK,
                    cause="",
                )
            issues = "; ".join(str(r[0]) for r in rows)
            return CheckResult(
                id="db.integrity",
                title="Database integrity",
                group="db",
                status=CheckStatus.FAIL,
                cause=f"integrity check failed: {issues}",
            )
    except Exception as exc:
        return CheckResult(
            id="db.integrity",
            title="Database integrity",
            group="db",
            status=CheckStatus.FAIL,
            cause=f"sqlite error: {type(exc).__name__}",
        )


def check_db_migration(ctx: DoctorContext) -> CheckResult:
    """Verify database revision equals Alembic head revision."""
    if not ctx.dirs.db_path.is_file():
        return CheckResult(
            id="db.migration",
            title="Database migration",
            group="db",
            status=CheckStatus.WARN,
            cause="database not created yet",
        )
    try:
        from alembic.script import ScriptDirectory

        from app.db.migrate import alembic_config, current_revision
        from app.db.session import sqlite_url

        cfg = alembic_config(sqlite_url(ctx.dirs.db_path))
        script = ScriptDirectory.from_config(cfg)
        head = script.get_current_head()
        cur = current_revision(ctx.dirs.db_path)
        if cur is not None:
            try:
                script.get_revision(cur)
            except Exception:
                return CheckResult(
                    id="db.migration",
                    title="Database migration",
                    group="db",
                    status=CheckStatus.FAIL,
                    cause=f"unknown alembic revision: {cur}",
                )
        if cur == head:
            return CheckResult(
                id="db.migration",
                title="Database migration",
                group="db",
                status=CheckStatus.OK,
                cause="",
                data={"revision": cur},
            )

        has_migrate_flag = False
        main_py = ctx.repo_root / "backend" / "app" / "__main__.py"
        if main_py.is_file():
            main_text = main_py.read_text(encoding="utf-8")
            if "--migrate" in main_text:
                has_migrate_flag = True
        fix_command = "python -m app --migrate" if has_migrate_flag else "alembic upgrade head"
        fix = FixAction(
            description="Run database migrations to head",
            command=fix_command,
            reversible=False,
            apply=None,
        )
        return CheckResult(
            id="db.migration",
            title="Database migration",
            group="db",
            status=CheckStatus.WARN,
            cause=f"migration behind head ({cur} != {head})",
            fix=fix,
            data={"current": cur, "head": head},
        )
    except Exception as exc:
        return CheckResult(
            id="db.migration",
            title="Database migration",
            group="db",
            status=CheckStatus.FAIL,
            cause=f"migration check failed: {type(exc).__name__}",
        )


def check_events_chain(ctx: DoctorContext) -> CheckResult:
    """Verify hash chain integrity across all project event logs."""
    pids = list(ctx.project_ids())
    if not pids:
        return CheckResult(
            id="events.chain",
            title="Event log hash chain integrity",
            group="events",
            status=CheckStatus.OK,
            cause="no projects to verify",
        )
    if ctx.session_factory is None:
        return CheckResult(
            id="events.chain",
            title="Event log hash chain integrity",
            group="events",
            status=CheckStatus.WARN,
            cause="no session factory configured",
        )
    from app.core.event_log import EventLog

    event_log = EventLog(ctx.dirs.root / "events", get_redactor())
    with ctx.session_factory() as session:
        for pid in pids:
            res = event_log.verify_chain(session, pid)
            if not res.ok:
                short_pid = pid[:8]
                return CheckResult(
                    id="events.chain",
                    title="Event log hash chain integrity",
                    group="events",
                    status=CheckStatus.FAIL,
                    cause=f"chain broken in project {short_pid}: bad seq {res.first_bad_seq}",
                    data={"project_id": pid, "first_bad_seq": res.first_bad_seq, "reason": res.reason},
                )
    return CheckResult(
        id="events.chain",
        title="Event log hash chain integrity",
        group="events",
        status=CheckStatus.OK,
        cause="",
        data={"projects_checked": len(pids)},
    )


def check_api_bind(ctx: DoctorContext) -> CheckResult:
    """Verify API host configuration and probe port availability / health endpoint."""
    if str(ctx.settings.api_host) != "127.0.0.1":
        return CheckResult(
            id="api.bind",
            title="API socket bind and health",
            group="api",
            status=CheckStatus.FAIL,
            cause=f"api_host must be 127.0.0.1 (got {ctx.settings.api_host})",
        )
    port = ctx.settings.api_port
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", port))
        is_open = True
    except (OSError, TimeoutError):
        is_open = False
    finally:
        s.close()

    if not is_open:
        return CheckResult(
            id="api.bind",
            title="API socket bind and health",
            group="api",
            status=CheckStatus.OK,
            cause="port is free",
            data={"host": "127.0.0.1", "port": port},
        )

    try:
        import httpx

        resp = httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=0.5)
        if resp.status_code == 200 and resp.json() == {"status": "ok"}:
            return CheckResult(
                id="api.bind",
                title="API socket bind and health",
                group="api",
                status=CheckStatus.OK,
                cause="gladron is running",
                data={"host": "127.0.0.1", "port": port},
            )
        return CheckResult(
            id="api.bind",
            title="API socket bind and health",
            group="api",
            status=CheckStatus.FAIL,
            cause="port in use by another program",
            data={"host": "127.0.0.1", "port": port, "status_code": resp.status_code},
        )
    except Exception:
        return CheckResult(
            id="api.bind",
            title="API socket bind and health",
            group="api",
            status=CheckStatus.FAIL,
            cause="port in use by another program",
            data={"host": "127.0.0.1", "port": port},
        )


def check_disk_space(ctx: DoctorContext) -> CheckResult:
    """Verify available filesystem disk space."""
    target_dir = ctx.dirs.root if ctx.dirs.root.exists() else ctx.dirs.root.parent
    if not target_dir.exists():
        target_dir = Path.cwd()
    usage = shutil.disk_usage(target_dir)
    free_gb = usage.free / (1024**3)
    data = {"free_bytes": usage.free, "free_gb": round(free_gb, 2)}
    if free_gb >= 5.0:
        return CheckResult(
            id="disk.space",
            title="Disk space",
            group="disk",
            status=CheckStatus.OK,
            cause="",
            data=data,
        )
    if free_gb >= 1.0:
        return CheckResult(
            id="disk.space",
            title="Disk space",
            group="disk",
            status=CheckStatus.WARN,
            cause=f"low disk space: {free_gb:.1f} GB free",
            data=data,
        )
    return CheckResult(
        id="disk.space",
        title="Disk space",
        group="disk",
        status=CheckStatus.FAIL,
        cause=f"critical disk space: {free_gb:.1f} GB free (< 1 GB)",
        data=data,
    )


def core_checks() -> list[Check]:
    """Return all standard diagnostic checks."""
    return [
        FunctionCheck(
            id="os.version",
            title="Windows version",
            group="os",
            quick=True,
            fn=check_os_version,
        ),
        FunctionCheck(
            id="os.long_paths",
            title="Win32 long paths",
            group="os",
            quick=True,
            fn=check_os_long_paths,
        ),
        FunctionCheck(
            id="runtime.python",
            title="Python runtime version",
            group="runtime",
            quick=True,
            fn=check_runtime_python,
        ),
        FunctionCheck(
            id="runtime.node",
            title="Node.js runtime",
            group="runtime",
            quick=True,
            fn=check_runtime_node,
        ),
        FunctionCheck(
            id="runtime.git",
            title="Git runtime",
            group="runtime",
            quick=True,
            fn=check_runtime_git,
        ),
        FunctionCheck(
            id="git.identity",
            title="Git identity",
            group="git",
            quick=True,
            fn=check_git_identity,
        ),
        FunctionCheck(
            id="venv.packages",
            title="Virtualenv packages",
            group="runtime",
            quick=False,
            fn=check_venv_packages,
        ),
        FunctionCheck(
            id="db.integrity",
            title="Database integrity",
            group="db",
            quick=True,
            fn=check_db_integrity,
        ),
        FunctionCheck(
            id="db.migration",
            title="Database migration",
            group="db",
            quick=True,
            fn=check_db_migration,
        ),
        FunctionCheck(
            id="events.chain",
            title="Event log hash chain integrity",
            group="events",
            quick=False,
            fn=check_events_chain,
        ),
        FunctionCheck(
            id="api.bind",
            title="API socket bind and health",
            group="api",
            quick=True,
            fn=check_api_bind,
        ),
        FunctionCheck(
            id="disk.space",
            title="Disk space",
            group="disk",
            quick=True,
            fn=check_disk_space,
        ),
    ]
