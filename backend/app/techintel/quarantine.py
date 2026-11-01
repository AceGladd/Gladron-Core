"""Isolated quarantine runner for evaluating untrusted package installations."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from app.core.errors import ValidationFailure
from app.core.ids import new_id
from app.core.paths import resolve_within
from app.core.redactor import get_redactor
from app.core.safe_exec import ExecResult, safe_run
from app.techintel.registries.base import NAME_RE

Runner = Callable[..., ExecResult]

VERSION_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._+!-]{1,64}$")
PROXY_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^(HTTP|HTTPS|NO|ALL)_PROXY$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class QuarantineResult:
    """Outcome of installing and smoke testing a package in quarantine."""

    ok: bool
    ecosystem: str
    name: str
    version: str
    installed_size_bytes: int | None
    native_build_detected: bool
    install_scripts_detected: bool
    import_ok: bool | None
    duration_s: float
    log_excerpt: str
    reasons: tuple[str, ...]


def default_import_name(name: str, *, ecosystem: str = "pypi") -> str:
    """Derive standard import/require identifier for a package name.

    For pypi: strips version specs, lowercases, and replaces '-' and '.' with '_'.
    For npm: returns the name unchanged.
    """
    if ecosystem == "npm" or name.startswith("@"):
        return name

    base = re.split(r"[<>=~! \t]", name)[0].strip().lower()
    return base.replace("-", "_").replace(".", "_")


def _dir_size_bytes(path: Path) -> int:
    """Calculate total size in bytes of all files in a directory tree."""
    if not path.is_dir():
        return 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                continue
    return total


def _cleanup_dir(path: Path) -> bool:
    """Delete a directory tree, retrying up to 3 times for antivirus locks."""
    if not path.exists():
        return True
    for attempt in range(3):
        try:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
            return True
        except OSError:
            if attempt < 2:
                time.sleep(0.2)
    return False


def _get_venv_python(venv_dir: Path) -> Path:
    """Locate the Python executable within a virtual environment."""
    scripts_py = venv_dir / "Scripts" / "python.exe"
    if scripts_py.exists():
        return scripts_py
    bin_py = venv_dir / "bin" / "python"
    if bin_py.exists():
        return bin_py
    return scripts_py if os.name == "nt" else bin_py


def _get_site_packages(venv_dir: Path) -> Path:
    """Locate site-packages directory within a virtual environment."""
    lib_sp = venv_dir / "Lib" / "site-packages"
    if lib_sp.is_dir():
        return lib_sp
    for candidate in venv_dir.glob("**/site-packages"):
        if candidate.is_dir():
            return candidate
    return lib_sp


class Quarantine:
    """Executes sandboxed installation and import verification for packages."""

    def __init__(
        self,
        *,
        root: Path,
        base_python: Path,
        node: Path | None = None,
        npm: Sequence[str] | None = None,
        runner: Runner = safe_run,
        passthrough_env: Mapping[str, str] | None = None,
        timeout_s: float = 300.0,
    ) -> None:
        self.root = root.resolve()
        self.base_python = base_python.resolve()
        self.node = node.resolve() if node is not None else None
        self.npm = tuple(npm) if npm is not None else None
        self.runner = runner
        self.timeout_s = timeout_s

        self.passthrough_env: dict[str, str] = {}
        if passthrough_env is not None:
            for k, v in passthrough_env.items():
                if not PROXY_KEY_RE.fullmatch(k):
                    raise ValidationFailure(f"passthrough_env key {k!r} is not an allowed proxy variable")
                self.passthrough_env[k] = v

    def run(
        self,
        ecosystem: Literal["pypi", "npm"],
        name: str,
        version: str,
        *,
        import_name: str | None = None,
    ) -> QuarantineResult:
        """Run quarantine installation and validation for a package."""
        if not isinstance(name, str) or not NAME_RE.fullmatch(name) or ".." in name:
            raise ValidationFailure(f"Invalid package name: {name!r}")
        if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
            raise ValidationFailure(f"Invalid package version: {version!r}")

        self.root.mkdir(parents=True, exist_ok=True)
        unique_id = new_id()
        work_dir = resolve_within(self.root / unique_id, [self.root])
        work_dir.mkdir(parents=True, exist_ok=True)

        start_time = time.monotonic()
        logs: list[str] = []
        reasons: list[str] = []
        cleanup_ok = False

        try:
            if ecosystem == "pypi":
                return self._run_pypi(
                    work_dir=work_dir,
                    name=name,
                    version=version,
                    import_name=import_name,
                    start_time=start_time,
                    logs=logs,
                    reasons=reasons,
                )
            if ecosystem == "npm":
                return self._run_npm(
                    work_dir=work_dir,
                    name=name,
                    version=version,
                    import_name=import_name,
                    start_time=start_time,
                    logs=logs,
                    reasons=reasons,
                )
            raise ValidationFailure(f"Unsupported ecosystem: {ecosystem!r}")
        finally:
            cleanup_ok = _cleanup_dir(work_dir)
            if not cleanup_ok:
                reasons.append("failed to delete quarantine directory")

    def _format_excerpt(self, logs: Sequence[str]) -> str:
        combined = "\n".join(logs)
        tail = combined[-1500:] if len(combined) > 1500 else combined
        return get_redactor().redact(tail)

    def _run_pypi(
        self,
        *,
        work_dir: Path,
        name: str,
        version: str,
        import_name: str | None,
        start_time: float,
        logs: list[str],
        reasons: list[str],
    ) -> QuarantineResult:
        venv_dir = work_dir / "venv"

        # 1. base_python -m venv <dir>/venv
        venv_res = self.runner(
            [str(self.base_python), "-m", "venv", str(venv_dir)],
            cwd=work_dir,
            timeout_s=self.timeout_s,
            extra_env=self.passthrough_env,
        )
        logs.append(venv_res.stdout)
        logs.append(venv_res.stderr)

        if venv_res.timed_out:
            reasons.append("timeout")
            return QuarantineResult(
                ok=False,
                ecosystem="pypi",
                name=name,
                version=version,
                installed_size_bytes=None,
                native_build_detected=False,
                install_scripts_detected=False,
                import_ok=None,
                duration_s=time.monotonic() - start_time,
                log_excerpt=self._format_excerpt(logs),
                reasons=tuple(reasons),
            )

        if venv_res.returncode != 0:
            reasons.append("venv creation failed")
            return QuarantineResult(
                ok=False,
                ecosystem="pypi",
                name=name,
                version=version,
                installed_size_bytes=None,
                native_build_detected=False,
                install_scripts_detected=False,
                import_ok=None,
                duration_s=time.monotonic() - start_time,
                log_excerpt=self._format_excerpt(logs),
                reasons=tuple(reasons),
            )

        site_packages = _get_site_packages(venv_dir)
        baseline_size = _dir_size_bytes(site_packages)
        venv_py = _get_venv_python(venv_dir)

        # 2. <venv python> -m pip install --only-binary=:all:
        #    --disable-pip-version-check --no-input <name>==<version>
        pip_args = [
            str(venv_py),
            "-m",
            "pip",
            "install",
            "--only-binary=:all:",
            "--disable-pip-version-check",
            "--no-input",
            f"{name}=={version}",
        ]
        pip_res = self.runner(
            pip_args,
            cwd=work_dir,
            timeout_s=self.timeout_s,
            extra_env=self.passthrough_env,
        )
        logs.append(pip_res.stdout)
        logs.append(pip_res.stderr)

        if pip_res.timed_out:
            reasons.append("timeout")
            return QuarantineResult(
                ok=False,
                ecosystem="pypi",
                name=name,
                version=version,
                installed_size_bytes=None,
                native_build_detected=False,
                install_scripts_detected=False,
                import_ok=None,
                duration_s=time.monotonic() - start_time,
                log_excerpt=self._format_excerpt(logs),
                reasons=tuple(reasons),
            )

        combined_pip_out = f"{pip_res.stdout}\n{pip_res.stderr}"
        out_lower = combined_pip_out.lower()
        if (
            "could not find a version that satisfies" in out_lower
            or "no matching distribution" in out_lower
            or "no binary" in out_lower
        ):
            reasons.append("no binary wheel for this platform")
            return QuarantineResult(
                ok=False,
                ecosystem="pypi",
                name=name,
                version=version,
                installed_size_bytes=None,
                native_build_detected=True,
                install_scripts_detected=False,
                import_ok=None,
                duration_s=time.monotonic() - start_time,
                log_excerpt=self._format_excerpt(logs),
                reasons=tuple(reasons),
            )

        if pip_res.returncode != 0:
            reasons.append("pip install failed")
            return QuarantineResult(
                ok=False,
                ecosystem="pypi",
                name=name,
                version=version,
                installed_size_bytes=None,
                native_build_detected=False,
                install_scripts_detected=False,
                import_ok=None,
                duration_s=time.monotonic() - start_time,
                log_excerpt=self._format_excerpt(logs),
                reasons=tuple(reasons),
            )

        installed_size = max(0, _dir_size_bytes(site_packages) - baseline_size)

        # 4. Smoke import
        target = import_name if import_name is not None else default_import_name(name, ecosystem="pypi")
        import_res = self.runner(
            [str(venv_py), "-c", f"import {target}"],
            cwd=work_dir,
            timeout_s=self.timeout_s,
            extra_env=self.passthrough_env,
        )
        logs.append(import_res.stdout)
        logs.append(import_res.stderr)

        import_ok = False
        if import_res.timed_out:
            reasons.append("timeout")
        elif import_res.returncode == 0:
            import_ok = True
        else:
            reasons.append("import failed")

        ok = import_ok is True
        return QuarantineResult(
            ok=ok,
            ecosystem="pypi",
            name=name,
            version=version,
            installed_size_bytes=installed_size,
            native_build_detected=False,
            install_scripts_detected=False,
            import_ok=import_ok,
            duration_s=time.monotonic() - start_time,
            log_excerpt=self._format_excerpt(logs),
            reasons=tuple(reasons),
        )

    def _run_npm(
        self,
        *,
        work_dir: Path,
        name: str,
        version: str,
        import_name: str | None,
        start_time: float,
        logs: list[str],
        reasons: list[str],
    ) -> QuarantineResult:
        if self.node is None or not self.npm:
            raise ValidationFailure("node and npm are required for npm quarantine")

        # 1. Write minimal package.json
        pkg_json = work_dir / "package.json"
        pkg_json.write_text('{"name":"quarantine","version":"0.0.0","private":true}\n', encoding="utf-8")

        # 2. Run npm install
        npm_args = [
            *list(self.npm),
            "install",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--no-package-lock",
            f"{name}@{version}",
        ]
        npm_res = self.runner(
            npm_args,
            cwd=work_dir,
            timeout_s=self.timeout_s,
            extra_env=self.passthrough_env,
        )
        logs.append(npm_res.stdout)
        logs.append(npm_res.stderr)

        if npm_res.timed_out:
            reasons.append("timeout")
            return QuarantineResult(
                ok=False,
                ecosystem="npm",
                name=name,
                version=version,
                installed_size_bytes=None,
                native_build_detected=False,
                install_scripts_detected=False,
                import_ok=None,
                duration_s=time.monotonic() - start_time,
                log_excerpt=self._format_excerpt(logs),
                reasons=tuple(reasons),
            )

        if npm_res.returncode != 0:
            reasons.append("npm install failed")
            return QuarantineResult(
                ok=False,
                ecosystem="npm",
                name=name,
                version=version,
                installed_size_bytes=None,
                native_build_detected=False,
                install_scripts_detected=False,
                import_ok=None,
                duration_s=time.monotonic() - start_time,
                log_excerpt=self._format_excerpt(logs),
                reasons=tuple(reasons),
            )

        # 3. Inspect installed package metadata
        pkg_dir = work_dir / "node_modules" / name
        installed_pkg_json = pkg_dir / "package.json"

        install_scripts_detected = False
        native_build_detected = False

        if installed_pkg_json.is_file():
            try:
                pkg_data = json.loads(installed_pkg_json.read_text(encoding="utf-8"))
                if isinstance(pkg_data, dict):
                    scripts = pkg_data.get("scripts")
                    if isinstance(scripts, dict):
                        detected_scripts = [
                            s for s in ("preinstall", "install", "postinstall")
                            if s in scripts
                        ]
                        if detected_scripts:
                            install_scripts_detected = True
                            reasons.append(f"install scripts detected: {', '.join(detected_scripts)}")

                    if pkg_data.get("gypfile") is True:
                        native_build_detected = True
                        reasons.append("native build detected")
            except (json.JSONDecodeError, OSError):
                reasons.append("failed to parse package.json")

        if (pkg_dir / "binding.gyp").is_file():
            native_build_detected = True
            if "native build detected" not in reasons:
                reasons.append("native build detected")

        if pkg_dir.is_dir():
            installed_size = _dir_size_bytes(pkg_dir)
        else:
            installed_size = _dir_size_bytes(work_dir / "node_modules")

        # 4. Smoke test via node require
        target = import_name if import_name is not None else default_import_name(name, ecosystem="npm")
        node_res = self.runner(
            [str(self.node), "-e", f"require('{target}')"],
            cwd=work_dir,
            timeout_s=self.timeout_s,
            extra_env=self.passthrough_env,
        )
        logs.append(node_res.stdout)
        logs.append(node_res.stderr)

        import_ok: bool | None = None
        if node_res.timed_out:
            reasons.append("timeout")
            import_ok = False
        elif node_res.returncode == 0:
            import_ok = True
        else:
            import_ok = False
            reasons.append("require() failed (ESM/browser-only?)")

        # ok is True unless native build or install scripts were detected
        ok = not native_build_detected and not install_scripts_detected
        return QuarantineResult(
            ok=ok,
            ecosystem="npm",
            name=name,
            version=version,
            installed_size_bytes=installed_size,
            native_build_detected=native_build_detected,
            install_scripts_detected=install_scripts_detected,
            import_ok=import_ok,
            duration_s=time.monotonic() - start_time,
            log_excerpt=self._format_excerpt(logs),
            reasons=tuple(reasons),
        )
