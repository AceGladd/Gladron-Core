"""Static AST wiring auditor, frontend-backend route verifier & stubcheck probe (V8-P7)."""

from __future__ import annotations

import ast
import re
import subprocess  # nosec B404
import sys
from collections import deque
from pathlib import Path
from typing import Any, Final

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel

__all__ = [
    "WiringAuditResult",
    "WiringIssue",
    "run_stubcheck_probe",
    "scan_backend_wiring",
    "scan_frontend_backend_routes",
]

_ENTRY_PREFIXES: Final[tuple[str, ...]] = (
    "app.main",
    "app.__main__",
    "app.launcher",
    "app.bootstrap",
    "app.cli",
    "app.benchmark.cli",
    "app.api.",
    "app.mcp_server.server",
    "app.doctor.deep_scan",
    "app.db.migrations.",
)
_TS_API_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"""[`'"](/api/(?:[A-Za-z0-9_/.{}-]|\$\{[^}]+\})+)[`'"]"""
)
_PY_ROUTE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"""prefix\s*=\s*['"](/api[^'"]*)['"]""")
_PY_ROUTE_DECORATOR_RE: Final[re.Pattern[str]] = re.compile(
    r"""@\w+\.(?:get|post|put|patch|delete|websocket)\(\s*['"]([^'"]*)['"]"""
)


class WiringIssue(FrozenModel):
    """Single static wiring or API contract defect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str
    source_file: str
    symbol_name: str = ""
    detail: str
    fix_hint: str = ""


class WiringAuditResult(FrozenModel):
    """Aggregate result of static wiring or route contract scan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    modules_scanned: int = Field(default=0, ge=0)
    issues: list[WiringIssue] = Field(default_factory=list)


def _path_to_module(app_root: Path, py_file: Path) -> str:
    rel = py_file.relative_to(app_root.parent).with_suffix("")
    return ".".join(rel.parts)


def _extract_imports(py_file: Path, current_mod: str) -> set[str]:
    imports: set[str] = set()
    try:
        tree = ast.parse(py_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return imports

    pkg_parts = current_mod.split(".")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = ""
            if node.level > 0:
                up = max(0, len(pkg_parts) - (node.level - 1))
                prefix = ".".join(pkg_parts[:up])
                base = f"{prefix}.{node.module}" if node.module else prefix
            elif node.module:
                base = node.module
            if base:
                imports.add(base)
                for alias in node.names:
                    if alias.name != "*":
                        imports.add(f"{base}.{alias.name}")
    return imports


def scan_backend_wiring(repo_root: Path) -> WiringAuditResult:
    """Build static AST import graph from production entry points and flag unreachable modules."""
    app_root = repo_root / "backend" / "app"
    if not app_root.is_dir():
        return WiringAuditResult(
            ok=False,
            modules_scanned=0,
            issues=[
                WiringIssue(
                    kind="missing_backend",
                    source_file="backend/app",
                    detail=f"Backend app directory not found: {app_root}",
                    fix_hint="Verify repo_root points to gladron_core.",
                )
            ],
        )

    mod_to_file: dict[str, Path] = {}
    for py_file in sorted(app_root.rglob("*.py")):
        if py_file.name == "__init__.py" or "tests" in py_file.parts:
            continue
        mod = _path_to_module(app_root, py_file)
        mod_to_file[mod] = py_file

    graph: dict[str, set[str]] = {}
    for mod, py_file in mod_to_file.items():
        raw_imps = _extract_imports(py_file, mod)
        resolved: set[str] = set()
        for imp in raw_imps:
            if imp in mod_to_file:
                resolved.add(imp)
            else:
                # Also match package imports -> __init__ re-exports or parent module
                parts = imp.split(".")
                for i in range(len(parts) - 1, 0, -1):
                    cand = ".".join(parts[:i])
                    if cand in mod_to_file:
                        resolved.add(cand)
                        break
        graph[mod] = resolved

    # Also include scripts/hooks and __init__.py re-exports as edges
    init_edges: dict[str, set[str]] = {}
    for init_file in sorted(app_root.rglob("__init__.py")):
        pkg = ".".join(init_file.relative_to(app_root.parent).parent.parts)
        imps = _extract_imports(init_file, f"{pkg}.__init__")
        targets = {imp for imp in imps if imp in mod_to_file}
        if targets:
            init_edges[pkg] = targets

    # Seed BFS from production entry points
    seeds: set[str] = set()
    for mod in mod_to_file:
        if mod in _ENTRY_PREFIXES or any(mod.startswith(p) for p in _ENTRY_PREFIXES if p.endswith(".")):
            seeds.add(mod)

    # Also scan backend/scripts/hooks/*.py and scripts/*.py for imports into app.*
    for extra_dir in (repo_root / "backend" / "scripts", repo_root / "scripts"):
        if extra_dir.is_dir():
            for script_py in extra_dir.rglob("*.py"):
                if "tests" in script_py.parts:
                    continue
                for imp in _extract_imports(script_py, "scripts"):
                    if imp in mod_to_file:
                        seeds.add(imp)

    visited: set[str] = set(seeds)
    q: deque[str] = deque(seeds)
    while q:
        cur = q.popleft()
        neighbors = set(graph.get(cur, ()))
        # If module imports a package whose __init__ re-exports submodules, traverse those too
        cur_pkg = ".".join(cur.split(".")[:-1])
        neighbors |= init_edges.get(cur_pkg, set())
        for nxt in neighbors:
            if nxt not in visited:
                visited.add(nxt)
                q.append(nxt)

    issues: list[WiringIssue] = []
    for mod, py_file in sorted(mod_to_file.items()):
        if mod not in visited:
            rel = py_file.relative_to(repo_root).as_posix()
            issues.append(
                WiringIssue(
                    kind="dead_module",
                    source_file=rel,
                    symbol_name=mod,
                    detail=f"Module {mod!r} has 0 production importers reachable from entry points.",
                    fix_hint=f"Wire {rel} into its owning runtime router/service or remove dead code.",
                )
            )

    return WiringAuditResult(
        ok=len(issues) == 0,
        modules_scanned=len(mod_to_file),
        issues=issues,
    )


def _normalize_api_path(raw: str) -> str:
    clean = raw.split("?", 1)[0].rstrip("/")
    clean = re.sub(r"\$\{[^}]+\}", "{param}", clean)
    return re.sub(r"\{[^}]+\}", "{param}", clean)


def _collect_fastapi_api_paths(fastapi_app: Any) -> set[str]:
    """Extract normalized `/api*` paths from a FastAPI/Starlette app, unwrapping included routers."""
    backend_paths: set[str] = set()
    routes = getattr(fastapi_app, "routes", None)
    if routes is None:
        return backend_paths

    def _add_if_api(raw_path: object) -> None:
        if isinstance(raw_path, str) and raw_path.startswith("/api"):
            backend_paths.add(_normalize_api_path(raw_path))

    def _walk(route_seq: Any, prefix: str = "") -> None:
        for route in route_seq:
            if hasattr(route, "effective_route_contexts"):
                for ctx in route.effective_route_contexts():
                    ctx_path = getattr(ctx, "path", None)
                    if isinstance(ctx_path, str):
                        _add_if_api(ctx_path)
                    else:
                        orig = getattr(ctx, "original_route", None)
                        _add_if_api(getattr(orig, "path", None))
                continue
            sub_routes = getattr(route, "routes", None)
            if sub_routes is not None and not hasattr(route, "endpoint"):
                sub_prefix = prefix + str(getattr(route, "path", "") or "")
                _walk(sub_routes, sub_prefix)
                continue
            raw = getattr(route, "path", None)
            if isinstance(raw, str):
                _add_if_api(f"{prefix}{raw}" if prefix else raw)

    try:
        from fastapi.routing import iter_route_contexts

        for route_ctx in iter_route_contexts(routes):
            _add_if_api(getattr(route_ctx, "path", None))
    except Exception:
        _walk(routes)

    if not backend_paths:
        _walk(routes)
    return backend_paths


def scan_frontend_backend_routes(
    repo_root: Path,
    fastapi_app: Any | None = None,
) -> WiringAuditResult:
    """Verify API paths in `frontend/src/api/endpoints.ts` match registered FastAPI routes."""
    endpoints_ts = repo_root / "frontend" / "src" / "api" / "endpoints.ts"
    if not endpoints_ts.is_file():
        return WiringAuditResult(ok=True, modules_scanned=0, issues=[])

    ts_text = endpoints_ts.read_text(encoding="utf-8", errors="replace")
    frontend_paths = sorted({_normalize_api_path(m.group(1)) for m in _TS_API_PATH_RE.finditer(ts_text)})

    backend_paths: set[str] = set()
    if fastapi_app is not None and hasattr(fastapi_app, "routes"):
        backend_paths = _collect_fastapi_api_paths(fastapi_app)
    else:
        api_dir = repo_root / "backend" / "app" / "api"
        if api_dir.is_dir():
            for py_file in api_dir.glob("*.py"):
                src = py_file.read_text(encoding="utf-8", errors="replace")
                prefixes = _PY_ROUTE_PREFIX_RE.findall(src) or [""]
                decs = _PY_ROUTE_DECORATOR_RE.findall(src)
                for pref in prefixes:
                    for dec in decs:
                        full = dec if dec.startswith("/api") else f"{pref}{dec}"
                        if full.startswith("/api"):
                            backend_paths.add(_normalize_api_path(full))

    issues: list[WiringIssue] = []
    if backend_paths:
        issues.extend(
            WiringIssue(
                kind="dead_frontend_route",
                source_file="frontend/src/api/endpoints.ts",
                symbol_name=fp,
                detail=(f"Frontend calls {fp!r} which does not match any registered backend API route."),
                fix_hint=(f"Register {fp} on the backend router or fix the path in endpoints.ts."),
            )
            for fp in frontend_paths
            if fp not in backend_paths
        )

    return WiringAuditResult(
        ok=len(issues) == 0,
        modules_scanned=len(frontend_paths),
        issues=issues,
    )


def run_stubcheck_probe(repo_root: Path) -> tuple[bool, str]:
    """Execute `scripts/check_stubs.py` and verify exit 0 + `STUBCHECK OK`."""
    script = repo_root / "scripts" / "check_stubs.py"
    if not script.is_file():
        return False, f"Stubcheck script not found: {script}"
    creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if sys.platform == "win32" else 0
    proc = subprocess.run(  # noqa: S603  # nosec B603
        [sys.executable, str(script)],
        cwd=str(repo_root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        creationflags=creationflags,
    )
    out = f"{proc.stdout}\n{proc.stderr}".strip()
    ok = proc.returncode == 0 and "STUBCHECK OK" in out
    return ok, out[:800]
