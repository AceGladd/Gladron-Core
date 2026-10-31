"""Isolated installer for the Graphify code map tool."""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from app.codemap.graphify_env import OFFICIAL_REPO_MARKER, assert_official_package
from app.core.errors import ConfigError, SecurityError
from app.core.safe_exec import ExecResult

FORBIDDEN_GRAPHIFY_SUBCOMMANDS: Final[tuple[str, ...]] = ("install", "hook", "uninstall")


@dataclass(frozen=True, slots=True)
class InstallPlan:
    """Specification of an installation target from tech-lock."""

    package: str
    version: str
    sha256: str | None
    tool_dir: Path


@dataclass(frozen=True, slots=True)
class InstallResult:
    """Outcome of an installation attempt."""

    ok: bool
    version: str | None
    python: Path | None
    executable: Path | None
    message: str


class PyPIClient(Protocol):
    """Protocol for fetching PyPI metadata and package wheels."""

    def project_json(self, name: str) -> Mapping[str, object]:
        ...

    def download_wheel(self, name: str, version: str, dest: Path) -> tuple[Path, str]:
        ...


class PipRunner(Protocol):
    """Protocol for running pip commands safely in an isolated environment."""

    def run(self, args: Sequence[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        ...


def assert_safe_graphify_command(args: Sequence[str]) -> None:
    """Ensure no Graphify CLI invocation uses forbidden subcommands (install, hook, uninstall)."""
    if not args:
        return
    first = Path(args[0]).name.lower()
    is_graphify_cli = "graphify" in first and not first.startswith("python")
    is_graphify_module = len(args) >= 3 and args[1] == "-m" and "graphify" in args[2].lower()
    if is_graphify_cli or is_graphify_module:
        subargs = args[1:] if is_graphify_cli else args[3:]
        for sub in subargs:
            if sub.lower() in FORBIDDEN_GRAPHIFY_SUBCOMMANDS:
                raise SecurityError(
                    f"forbidden Graphify subcommand '{sub}'",
                    details={"args": list(args), "subcommand": sub},
                )


def plan_install(lock: Mapping[str, object], tool_dir: Path) -> InstallPlan:
    """Derive an InstallPlan from a parsed tech-lock.json component table."""
    target_comp: Mapping[str, object] | None = None
    components = lock.get("components")
    if isinstance(components, Sequence):
        for c in components:
            if isinstance(c, Mapping) and c.get("id") == "graphifyy":
                target_comp = c
                break
    elif isinstance(components, Mapping):
        c = components.get("graphifyy")
        if isinstance(c, Mapping):
            target_comp = c
    elif lock.get("id") == "graphifyy":
        target_comp = lock
    elif "graphifyy" in lock and isinstance(lock["graphifyy"], Mapping):
        target_comp = lock["graphifyy"]

    if target_comp is None:
        raise ConfigError(
            "component 'graphifyy' not found in tech lock",
            details={"lock_keys": list(lock.keys())},
        )

    pinned = target_comp.get("pinned")
    if not isinstance(pinned, str) or not pinned.strip():
        raise ConfigError("component 'graphifyy' missing valid 'pinned' version in tech lock")
    version = pinned.strip()

    status = str(target_comp.get("status", "")).strip().upper()
    if status in ("UNKNOWN", "YANKED", "VULNERABLE"):
        raise ConfigError(
            f"component 'graphifyy' status '{status}' is not permitted for install",
            details={"status": status, "version": version},
        )

    wheel_sha256_raw = target_comp.get("wheel_sha256")
    sha256: str | None = None
    if isinstance(wheel_sha256_raw, str) and wheel_sha256_raw.strip():
        sha256 = wheel_sha256_raw.strip().lower()

    return InstallPlan(
        package="graphifyy",
        version=version,
        sha256=sha256,
        tool_dir=tool_dir,
    )


def installed_version(python: Path, runner: PipRunner) -> str | None:
    """Query the version of graphifyy installed in a virtualenv via pip show."""
    res = runner.run(
        [str(python), "-m", "pip", "show", "graphifyy"],
        cwd=python.parent,
        timeout_s=30.0,
    )
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        if line.lower().startswith("version:"):
            _, _, ver = line.partition(":")
            v = ver.strip()
            if v:
                return v
    return None


class GraphifyInstaller:
    """Manages secure provenance-verified installation of graphify into an isolated venv."""

    def __init__(
        self,
        pypi: PyPIClient,
        pip: PipRunner,
        *,
        base_python: Path,
        cli_entry: Sequence[str] = ("graphify",),
        timeout_s: float = 120.0,
    ) -> None:
        self._pypi = pypi
        self._pip = pip
        self._base_python = base_python
        self._cli_entry = tuple(cli_entry)
        self._timeout_s = timeout_s

    def install(self, plan: InstallPlan) -> InstallResult:
        """Execute the full 8-step verification and installation sequence."""
        # 1. Official package name check
        assert_official_package(plan.package)

        # 2. PyPI project info and official repo marker verification
        project_data = self._pypi.project_json(plan.package)
        info = project_data.get("info")
        urls_to_check: list[str] = []
        if isinstance(info, Mapping):
            hp = info.get("home_page")
            if isinstance(hp, str) and hp.strip():
                urls_to_check.append(hp.strip())
            proj_urls = info.get("project_urls")
            if isinstance(proj_urls, Mapping):
                urls_to_check.extend(
                    val.strip() for val in proj_urls.values() if isinstance(val, str) and val.strip()
                )
            elif isinstance(proj_urls, Sequence):
                urls_to_check.extend(
                    val.strip() for val in proj_urls if isinstance(val, str) and val.strip()
                )

        marker = OFFICIAL_REPO_MARKER.lower()
        if not any(marker in u.lower() for u in urls_to_check):
            raise SecurityError(
                f"project {plan.package} repository URL does not match official marker: "
                f"{OFFICIAL_REPO_MARKER}",
                details={
                    "package": plan.package,
                    "marker": OFFICIAL_REPO_MARKER,
                    "checked_urls": urls_to_check,
                },
            )

        # 3. Pinned version exists and not yanked
        releases = project_data.get("releases")
        if not isinstance(releases, Mapping) or plan.version not in releases:
            raise ConfigError(
                f"version {plan.version} not found in PyPI releases for {plan.package}",
                details={"package": plan.package, "version": plan.version},
            )

        release_files = releases[plan.version]
        if not isinstance(release_files, Sequence) or len(release_files) == 0:
            raise ConfigError(
                f"version {plan.version} has no release files on PyPI",
                details={"package": plan.package, "version": plan.version},
            )

        is_yanked = any(
            isinstance(f, Mapping) and (f.get("yanked") is True or bool(f.get("yanked_reason")))
            for f in release_files
        )
        if isinstance(info, Mapping) and info.get("yanked") is True:
            is_yanked = True
        if is_yanked:
            raise ConfigError(
                f"version {plan.version} of {plan.package} is yanked on PyPI",
                details={"package": plan.package, "version": plan.version},
            )

        # 4. Download wheel and verify hash against PyPI and plan
        dl_dir = plan.tool_dir / "dl"
        dl_dir.mkdir(parents=True, exist_ok=True)
        wheel_path, downloaded_sha256 = self._pypi.download_wheel(plan.package, plan.version, dl_dir)

        pypi_sha256: str | None = None
        for f in release_files:
            if isinstance(f, Mapping):
                fname = f.get("filename")
                digests = f.get("digests")
                digest_val = digests.get("sha256") if isinstance(digests, Mapping) else f.get("sha256")
                if fname == wheel_path.name and digest_val:
                    pypi_sha256 = str(digest_val).lower().strip()
                    break
                if fname and str(fname).endswith(".whl") and digest_val and pypi_sha256 is None:
                    pypi_sha256 = str(digest_val).lower().strip()

        actual_sha = downloaded_sha256.lower().strip()
        if pypi_sha256 is not None and actual_sha != pypi_sha256:
            raise SecurityError(
                f"downloaded wheel sha256 mismatch with PyPI digest: "
                f"expected {pypi_sha256}, got {actual_sha}",
                details={"expected": pypi_sha256, "actual": actual_sha, "file": str(wheel_path)},
            )

        if plan.sha256 is not None and actual_sha != plan.sha256.lower().strip():
            raise SecurityError(
                f"downloaded wheel sha256 mismatch with plan sha256: "
                f"expected {plan.sha256}, got {actual_sha}",
                details={"expected": plan.sha256, "actual": actual_sha, "file": str(wheel_path)},
            )

        # 5. Create the venv at tool_dir/"graphify-venv"
        venv_dir = plan.tool_dir / "graphify-venv"
        venv_cmd = [str(self._base_python), "-m", "venv", str(venv_dir)]
        assert_safe_graphify_command(venv_cmd)
        venv_res = self._pip.run(venv_cmd, cwd=plan.tool_dir, timeout_s=self._timeout_s)
        if venv_res.timed_out or venv_res.returncode != 0:
            return InstallResult(
                ok=False,
                version=None,
                python=None,
                executable=None,
                message=f"failed to create venv: {venv_res.stderr or venv_res.stdout or 'timeout'}",
            )

        if sys.platform == "win32":
            venv_python = venv_dir / "Scripts" / "python.exe"
        else:
            venv_python = venv_dir / "bin" / "python"
        if (venv_dir / "Scripts" / "python.exe").exists():
            venv_python = venv_dir / "Scripts" / "python.exe"
        elif (venv_dir / "bin" / "python").exists():
            venv_python = venv_dir / "bin" / "python"

        # 6. pip install <wheel>
        install_cmd = [str(venv_python), "-m", "pip", "install", str(wheel_path)]
        assert_safe_graphify_command(install_cmd)
        install_res = self._pip.run(install_cmd, cwd=plan.tool_dir, timeout_s=self._timeout_s)
        if install_res.timed_out or install_res.returncode != 0:
            return InstallResult(
                ok=False,
                version=None,
                python=venv_python,
                executable=None,
                message=f"pip install failed: {install_res.stderr or install_res.stdout or 'timeout'}",
            )

        # 7. Check installed version with pip show
        actual_ver = installed_version(venv_python, self._pip)
        if actual_ver != plan.version:
            return InstallResult(
                ok=False,
                version=actual_ver,
                python=venv_python,
                executable=None,
                message=f"version mismatch: expected {plan.version}, got {actual_ver}",
            )

        # 8. Locate CLI entry point
        entry_name = self._cli_entry[0] if self._cli_entry else "graphify"
        if sys.platform == "win32":
            candidate_exe = venv_dir / "Scripts" / f"{entry_name}.exe"
        else:
            candidate_exe = venv_dir / "bin" / entry_name

        if (venv_dir / "Scripts" / f"{entry_name}.exe").exists():
            executable: Path | None = venv_dir / "Scripts" / f"{entry_name}.exe"
        elif (venv_dir / "bin" / entry_name).exists():
            executable = venv_dir / "bin" / entry_name
        else:
            executable = candidate_exe

        return InstallResult(
            ok=True,
            version=actual_ver,
            python=venv_python,
            executable=executable,
            message="installed successfully",
        )
