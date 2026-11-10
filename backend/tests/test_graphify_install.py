"""Unit tests for Graphify environment hardening and provenance-verified installation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from app.codemap.graphify_env import (
    HARDENED_ENV,
    OFFICIAL_REPO_MARKER,
    assert_official_package,
    hardened_env,
    normalize_package_name,
)
from app.codemap.graphify_install import (
    GraphifyInstaller,
    InstallPlan,
    assert_safe_graphify_command,
    installed_version,
    plan_install,
)
from app.core.errors import ConfigError, SecurityError
from app.core.safe_exec import ExecResult

DUMMY_SHA256 = "2c2ccfe12f06e4439e1b34eee00ca803fa3ab2d051db3b02605494812261a6d4"


class FakePyPIClient:
    """In-memory PyPI metadata provider and wheel downloader."""

    def __init__(
        self,
        *,
        project_data: Mapping[str, object] | None = None,
        wheel_bytes: bytes = b"dummy-wheel-content",
        wheel_sha256: str = DUMMY_SHA256,
    ) -> None:
        self.project_data = project_data or {}
        self.wheel_bytes = wheel_bytes
        self.wheel_sha256 = wheel_sha256
        self.download_calls: list[tuple[str, str, Path]] = []

    def project_json(self, name: str) -> Mapping[str, object]:
        return self.project_data

    def download_wheel(self, name: str, version: str, dest: Path) -> tuple[Path, str]:
        dest.mkdir(parents=True, exist_ok=True)
        wheel_path = dest / f"{name}-{version}-py3-none-any.whl"
        wheel_path.write_bytes(self.wheel_bytes)
        self.download_calls.append((name, version, dest))
        return wheel_path, self.wheel_sha256


class FakePipRunner:
    """In-memory runner recording pip and venv command invocations."""

    def __init__(
        self,
        *,
        installed_version: str = "0.9.90",
        fail_venv: bool = False,
        fail_install: bool = False,
        show_returncode: int = 0,
        show_output: str | None = None,
    ) -> None:
        self.installed_version = installed_version
        self.fail_venv = fail_venv
        self.fail_install = fail_install
        self.show_returncode = show_returncode
        self.show_output = show_output
        self.calls: list[tuple[tuple[str, ...], Path, float]] = []

    def run(self, args: Sequence[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        targs = tuple(args)
        self.calls.append((targs, cwd, timeout_s))

        # Check if venv creation
        if len(args) >= 3 and args[1] == "-m" and args[2] == "venv":
            if self.fail_venv:
                return ExecResult(
                    args=targs,
                    returncode=1,
                    stdout="",
                    stderr="failed creating venv",
                    timed_out=False,
                    truncated=False,
                    duration_s=0.1,
                )
            return ExecResult(
                args=targs,
                returncode=0,
                stdout="venv created",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.1,
            )

        # Check if pip install
        if len(args) >= 4 and args[1] == "-m" and args[2] == "pip" and args[3] == "install":
            if self.fail_install:
                return ExecResult(
                    args=targs,
                    returncode=1,
                    stdout="",
                    stderr="pip install error",
                    timed_out=False,
                    truncated=False,
                    duration_s=0.1,
                )
            return ExecResult(
                args=targs,
                returncode=0,
                stdout="Successfully installed graphifyy",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.1,
            )

        # Check if pip show
        if len(args) >= 4 and args[1] == "-m" and args[2] == "pip" and args[3] == "show":
            if self.show_returncode != 0:
                return ExecResult(
                    args=targs,
                    returncode=self.show_returncode,
                    stdout="",
                    stderr="package not found",
                    timed_out=False,
                    truncated=False,
                    duration_s=0.1,
                )
            stdout = (
                self.show_output
                if self.show_output is not None
                else f"Name: graphifyy\nVersion: {self.installed_version}\nSummary: graphify\n"
            )
            return ExecResult(
                args=targs,
                returncode=0,
                stdout=stdout,
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.1,
            )

        return ExecResult(
            args=targs,
            returncode=0,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        )


def make_official_project_json(
    version: str = "0.9.90",
    *,
    sha256: str = DUMMY_SHA256,
    yanked: bool = False,
    home_page: str = f"https://{OFFICIAL_REPO_MARKER}",
    info_yanked: bool = False,
) -> dict[str, object]:
    """Helper creating PyPI JSON response pointing to official repository."""
    return {
        "info": {
            "name": "graphifyy",
            "version": version,
            "home_page": home_page,
            "yanked": info_yanked,
            "project_urls": {
                "Source": f"https://{OFFICIAL_REPO_MARKER}",
            },
        },
        "releases": {
            version: [
                {
                    "filename": f"graphifyy-{version}-py3-none-any.whl",
                    "packagetype": "bdist_wheel",
                    "digests": {"sha256": sha256},
                    "yanked": yanked,
                }
            ]
        },
    }


def test_normalize_and_assert_official_package() -> None:
    """Verify official graphifyy package acceptance and refusal of lookalikes."""
    assert normalize_package_name("graphifyy") == "graphifyy"
    assert normalize_package_name("Graphifyy") == "graphifyy"
    assert normalize_package_name("graphify_cli") == "graphify-cli"

    # Must accept official variants
    assert_official_package("graphifyy")
    assert_official_package("Graphifyy")

    # Must refuse lookalikes
    lookalikes = ["graphify", "graphify-cli", "graphify_ai", "graphifyy-cli", "fake-graphify"]
    for bad in lookalikes:
        with pytest.raises(SecurityError) as exc_info:
            assert_official_package(bad)
        assert "refusing non-official graphify package" in str(exc_info.value)
        assert exc_info.value.details["name"] == bad


def test_hardened_env_variables_and_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify sandbox paths, environment overrides, dead proxies, and secret scrubbing."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-super-secret-12345")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secrettoken")
    monkeypatch.setenv("AWS_SECRET", "supersecret")

    sandbox_home = tmp_path / "sandbox_home"
    env = hardened_env(sandbox_home)

    # Required hardened variables
    for k, v in HARDENED_ENV.items():
        assert env[k] == v

    # User and app paths pointing inside sandbox_home
    assert Path(env["HOME"]).resolve() == sandbox_home.resolve()
    assert Path(env["USERPROFILE"]).resolve() == sandbox_home.resolve()
    assert Path(env["APPDATA"]).resolve().is_relative_to(sandbox_home.resolve())
    assert Path(env["LOCALAPPDATA"]).resolve().is_relative_to(sandbox_home.resolve())
    assert sandbox_home.exists()
    assert Path(env["APPDATA"]).exists()
    assert Path(env["LOCALAPPDATA"]).exists()

    # Dead proxies
    assert env["HTTP_PROXY"] == "http://127.0.0.1:9"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:9"
    assert env["ALL_PROXY"] == "http://127.0.0.1:9"

    # No secret names ending in _API_KEY, _TOKEN, or _SECRET
    assert "OPENAI_API_KEY" not in env
    assert "GITHUB_TOKEN" not in env
    assert "AWS_SECRET" not in env
    assert not any(k.upper().endswith(("_API_KEY", "_TOKEN", "_SECRET")) for k in env)

    # Explicit secret variable injection raises SecurityError
    with pytest.raises(SecurityError) as exc_info:
        hardened_env(sandbox_home, extra={"CUSTOM_API_KEY": "val"})
    assert "CUSTOM_API_KEY" in str(exc_info.value)

    with pytest.raises(SecurityError):
        hardened_env(sandbox_home, extra={"AUTH_TOKEN": "val"})


def test_plan_install_synthetic_lock(tmp_path: Path) -> None:
    """Verify plan_install resolves component attributes without reading metadata hashes."""
    tool_dir = tmp_path / "tools" / "graphify"
    synthetic_lock = {
        "components": [
            {
                "id": "networkx",
                "pinned": "3.6.1",
                "status": "UP_TO_DATE",
            },
            {
                "id": "graphifyy",
                "pinned": "0.9.90",
                "status": "BEHIND_PATCH",
                "wheel_sha256": DUMMY_SHA256,
                "sources": [{"sha256": "4f9f49c3e7b1fc72ec264132626fd6fe3d332ccfe599608ef3e9c8fa7e3ba5ad"}],
            },
        ]
    }

    plan = plan_install(synthetic_lock, tool_dir)
    assert plan.package == "graphifyy"
    assert plan.version == "0.9.90"
    assert plan.sha256 == DUMMY_SHA256
    assert plan.tool_dir == tool_dir

    # Optional wheel_sha256 absent -> None, never sources[0]['sha256']
    lock_without_wheel_sha = {
        "components": [
            {
                "id": "graphifyy",
                "pinned": "0.9.90",
                "status": "BEHIND_PATCH",
                "sources": [{"sha256": "4f9f49c3e7b1fc72ec264132626fd6fe3d332ccfe599608ef3e9c8fa7e3ba5ad"}],
            }
        ]
    }
    plan2 = plan_install(lock_without_wheel_sha, tool_dir)
    assert plan2.sha256 is None


def test_plan_install_alternate_lock_shapes(tmp_path: Path) -> None:
    """Verify plan_install supports components dict or top-level id."""
    tool_dir = tmp_path / "tools" / "graphify"

    # Shape 1: components mapping
    lock1 = {"components": {"graphifyy": {"pinned": "0.9.90", "status": "UP_TO_DATE"}}}
    assert plan_install(lock1, tool_dir).version == "0.9.90"

    # Shape 2: top-level id
    lock2 = {"id": "graphifyy", "pinned": "0.9.90", "status": "UP_TO_DATE"}
    assert plan_install(lock2, tool_dir).version == "0.9.90"

    # Shape 3: direct key
    lock3 = {"graphifyy": {"pinned": "0.9.90", "status": "UP_TO_DATE"}}
    assert plan_install(lock3, tool_dir).version == "0.9.90"


def test_plan_install_refuses_invalid_status_and_missing_pin(tmp_path: Path) -> None:
    """Verify plan_install raises ConfigError on missing component, missing pin, or forbidden status."""
    tool_dir = tmp_path / "tools" / "graphify"

    # Missing component
    with pytest.raises(ConfigError) as exc_info:
        plan_install({"components": []}, tool_dir)
    assert "not found in tech lock" in str(exc_info.value)

    # Missing pinned version
    with pytest.raises(ConfigError):
        plan_install({"components": [{"id": "graphifyy", "status": "UP_TO_DATE"}]}, tool_dir)

    with pytest.raises(ConfigError):
        plan_install({"components": [{"id": "graphifyy", "pinned": "   ", "status": "UP_TO_DATE"}]}, tool_dir)

    # Forbidden statuses: UNKNOWN, YANKED, VULNERABLE
    for bad_status in ("UNKNOWN", "YANKED", "VULNERABLE"):
        with pytest.raises(ConfigError) as exc_info:
            plan_install(
                {
                    "components": [
                        {
                            "id": "graphifyy",
                            "pinned": "0.9.90",
                            "status": bad_status,
                        }
                    ]
                },
                tool_dir,
            )
        assert bad_status in str(exc_info.value)


def test_installer_happy_path_calls_in_order(tmp_path: Path) -> None:
    """Verify happy path executes venv, pip install, and pip show in exact order."""
    tool_dir = tmp_path / "tools" / "graphify"
    pypi = FakePyPIClient(project_data=make_official_project_json("0.9.90"))
    pip = FakePipRunner(installed_version="0.9.90")
    base_python = Path("C:/Python311/python.exe")

    installer = GraphifyInstaller(pypi, pip, base_python=base_python)
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=DUMMY_SHA256, tool_dir=tool_dir)

    res = installer.install(plan)

    assert res.ok is True
    assert res.version == "0.9.90"
    assert res.python is not None
    assert res.executable is not None
    assert res.message == "installed successfully"

    # Check exactly 3 calls made in order
    assert len(pip.calls) == 3

    # Call 1: venv creation
    call_venv = pip.calls[0][0]
    assert call_venv[0] == str(base_python)
    assert call_venv[1:3] == ("-m", "venv")
    assert call_venv[3] == str(tool_dir / "graphify-venv")

    # Call 2: pip install <wheel>
    call_install = pip.calls[1][0]
    assert call_install[1:4] == ("-m", "pip", "install")
    assert call_install[4].endswith(".whl")

    # Call 3: pip show graphifyy
    call_show = pip.calls[2][0]
    assert call_show[1:5] == ("-m", "pip", "show", "graphifyy")


def test_installer_non_official_project_url_raises_security_error(tmp_path: Path) -> None:
    """Verify non-official repository URLs abort immediately without calling pip."""
    tool_dir = tmp_path / "tools" / "graphify"
    untrusted_json = make_official_project_json(home_page="https://github.com/evil-actor/fake-graphify")
    # Also strip matching project_urls
    untrusted_json["info"]["project_urls"] = {"Homepage": "https://github.com/evil-actor/fake-graphify"}  # type: ignore[index]  # type check workaround

    pypi = FakePyPIClient(project_data=untrusted_json)
    pip = FakePipRunner()
    installer = GraphifyInstaller(pypi, pip, base_python=Path("python"))
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=DUMMY_SHA256, tool_dir=tool_dir)

    with pytest.raises(SecurityError) as exc_info:
        installer.install(plan)

    assert "does not match official marker" in str(exc_info.value)
    assert len(pip.calls) == 0


def test_installer_hash_mismatch_raises_security_error_before_install(tmp_path: Path) -> None:
    """Verify hash mismatch against PyPI digest or plan aborts before any pip call."""
    tool_dir = tmp_path / "tools" / "graphify"
    pypi = FakePyPIClient(
        project_data=make_official_project_json(sha256=DUMMY_SHA256),
        wheel_sha256="wrong-sha256-value-12345",
    )
    pip = FakePipRunner()
    installer = GraphifyInstaller(pypi, pip, base_python=Path("python"))
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=DUMMY_SHA256, tool_dir=tool_dir)

    with pytest.raises(SecurityError) as exc_info:
        installer.install(plan)

    assert "sha256 mismatch" in str(exc_info.value)
    assert len(pip.calls) == 0


def test_installer_plan_hash_mismatch_raises_security_error(tmp_path: Path) -> None:
    """Verify mismatch between downloaded wheel and plan.sha256 raises SecurityError."""
    tool_dir = tmp_path / "tools" / "graphify"
    pypi = FakePyPIClient(
        project_data=make_official_project_json(sha256=DUMMY_SHA256),
        wheel_sha256=DUMMY_SHA256,
    )
    pip = FakePipRunner()
    installer = GraphifyInstaller(pypi, pip, base_python=Path("python"))
    plan = InstallPlan(
        package="graphifyy",
        version="0.9.90",
        sha256="expected-different-hash-in-plan",
        tool_dir=tool_dir,
    )

    with pytest.raises(SecurityError) as exc_info:
        installer.install(plan)
    assert "plan sha256" in str(exc_info.value)


def test_installer_yanked_version_raises_error(tmp_path: Path) -> None:
    """Verify yanked version on PyPI raises ConfigError before any install attempt."""
    tool_dir = tmp_path / "tools" / "graphify"
    yanked_json = make_official_project_json("0.9.90", yanked=True)
    pypi = FakePyPIClient(project_data=yanked_json)
    pip = FakePipRunner()
    installer = GraphifyInstaller(pypi, pip, base_python=Path("python"))
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=DUMMY_SHA256, tool_dir=tool_dir)

    with pytest.raises(ConfigError) as exc_info:
        installer.install(plan)

    assert "yanked on PyPI" in str(exc_info.value)
    assert len(pip.calls) == 0

    # Test info-level yanked
    info_yanked_json = make_official_project_json("0.9.90", info_yanked=True)
    pypi_info = FakePyPIClient(project_data=info_yanked_json)
    with pytest.raises(ConfigError):
        installer = GraphifyInstaller(pypi_info, pip, base_python=Path("python"))
        installer.install(plan)


def test_installer_missing_or_empty_releases(tmp_path: Path) -> None:
    """Verify missing version or empty release files list raises ConfigError."""
    tool_dir = tmp_path / "tools" / "graphify"
    pip = FakePipRunner()
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=None, tool_dir=tool_dir)

    # Missing releases mapping
    pypi1 = FakePyPIClient(project_data={"info": {"home_page": f"https://{OFFICIAL_REPO_MARKER}"}})
    installer1 = GraphifyInstaller(pypi1, pip, base_python=Path("python"))
    with pytest.raises(ConfigError):
        installer1.install(plan)

    # Empty releases list
    pypi2 = FakePyPIClient(
        project_data={
            "info": {"home_page": f"https://{OFFICIAL_REPO_MARKER}"},
            "releases": {"0.9.90": []},
        }
    )
    installer2 = GraphifyInstaller(pypi2, pip, base_python=Path("python"))
    with pytest.raises(ConfigError):
        installer2.install(plan)


def test_installer_venv_or_pip_failure(tmp_path: Path) -> None:
    """Verify failed venv creation or failed pip install returns InstallResult(ok=False)."""
    tool_dir = tmp_path / "tools" / "graphify"
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=DUMMY_SHA256, tool_dir=tool_dir)
    pypi = FakePyPIClient(project_data=make_official_project_json("0.9.90"))

    # Venv failure
    pip_fail_venv = FakePipRunner(fail_venv=True)
    installer_venv = GraphifyInstaller(pypi, pip_fail_venv, base_python=Path("python"))
    res_venv = installer_venv.install(plan)
    assert res_venv.ok is False
    assert "failed to create venv" in res_venv.message

    # Pip install failure
    pip_fail_install = FakePipRunner(fail_install=True)
    installer_install = GraphifyInstaller(pypi, pip_fail_install, base_python=Path("python"))
    res_install = installer_install.install(plan)
    assert res_install.ok is False
    assert "pip install failed" in res_install.message


def test_installer_version_mismatch_returns_not_ok(tmp_path: Path) -> None:
    """Verify post-install version mismatch returns InstallResult(ok=False)."""
    tool_dir = tmp_path / "tools" / "graphify"
    pypi = FakePyPIClient(project_data=make_official_project_json("0.9.90"))
    pip = FakePipRunner(installed_version="0.9.89")  # mismatched version returned
    installer = GraphifyInstaller(pypi, pip, base_python=Path("python"))
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=DUMMY_SHA256, tool_dir=tool_dir)

    res = installer.install(plan)

    assert res.ok is False
    assert res.version == "0.9.89"
    assert "version mismatch" in res.message


def test_no_planned_args_contain_forbidden_subcommands(tmp_path: Path) -> None:
    """Verify installer never calls graphify install, hook, or uninstall subcommands."""
    tool_dir = tmp_path / "tools" / "graphify"
    pypi = FakePyPIClient(project_data=make_official_project_json("0.9.90"))
    pip = FakePipRunner(installed_version="0.9.90")
    installer = GraphifyInstaller(pypi, pip, base_python=Path("python"))
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=DUMMY_SHA256, tool_dir=tool_dir)

    res = installer.install(plan)
    assert res.ok is True

    # Introspect all executed commands
    for call_args, _cwd, _timeout in pip.calls:
        first = Path(call_args[0]).name.lower()
        if "graphify" in first and not first.startswith("python"):
            for sub in call_args[1:]:
                assert sub.lower() not in ("install", "hook", "uninstall")

    # Direct assertion function check
    with pytest.raises(SecurityError) as exc1:
        assert_safe_graphify_command(["graphify", "install"])
    assert "forbidden Graphify subcommand 'install'" in str(exc1.value)

    with pytest.raises(SecurityError) as exc2:
        assert_safe_graphify_command(["graphify", "hook", "install"])
    assert "forbidden Graphify subcommand 'hook'" in str(exc2.value)

    with pytest.raises(SecurityError):
        assert_safe_graphify_command(["python", "-m", "graphify", "uninstall"])

    # Safe command passes
    assert_safe_graphify_command([])
    assert_safe_graphify_command(["graphify", "query", "who calls X"])
    assert_safe_graphify_command(["python", "-m", "pip", "install", "wheel.whl"])


def test_tool_dir_created_inside_given_directory_only(tmp_path: Path) -> None:
    """Verify tool installation artifacts are strictly contained inside plan.tool_dir."""
    tool_dir = tmp_path / "isolated_tools" / "graphify"
    pypi = FakePyPIClient(project_data=make_official_project_json("0.9.90"))
    pip = FakePipRunner(installed_version="0.9.90")
    installer = GraphifyInstaller(pypi, pip, base_python=Path("python"))
    plan = InstallPlan(package="graphifyy", version="0.9.90", sha256=DUMMY_SHA256, tool_dir=tool_dir)

    res = installer.install(plan)
    assert res.ok is True

    # Check directory containment
    assert tool_dir.exists()
    assert (tool_dir / "dl").exists()
    assert (tool_dir / "dl").is_relative_to(tool_dir)
    assert (tool_dir / "graphify-venv").is_relative_to(tool_dir)

    # Check installed wheel is inside dl
    downloaded_wheels = list((tool_dir / "dl").glob("*.whl"))
    assert len(downloaded_wheels) == 1
    assert downloaded_wheels[0].is_relative_to(tool_dir)


def test_installed_version_branches() -> None:
    """Verify installed_version handles empty version lines, missing lines, and command failures."""
    # Command failure
    pip_fail = FakePipRunner(show_returncode=1)
    assert installed_version(Path("C:/dummy/python.exe"), pip_fail) is None

    # Empty version value
    pip_empty = FakePipRunner(show_output="Name: graphifyy\nVersion:\n")
    assert installed_version(Path("C:/dummy/python.exe"), pip_empty) is None

    # No version line at all
    pip_no_ver = FakePipRunner(show_output="Name: graphifyy\nSummary: test\n")
    assert installed_version(Path("C:/dummy/python.exe"), pip_no_ver) is None
