"""Stack detection and throwaway environment preparation for verification gates."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, TypeAlias

from app.core.errors import ValidationFailure
from app.core.safe_exec import ExecResult
from app.techintel.tech_lock import TechLock

Runner: TypeAlias = Callable[..., ExecResult]

FORBIDDEN_SHELLS: Final[frozenset[str]] = frozenset(
    {
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "sh",
        "bash",
        "zsh",
        "wsl",
        "wsl.exe",
    }
)

_PLACEHOLDER_PATTERN: Final[re.Pattern[str]] = re.compile(r"\{([^}]+)\}")


@dataclass(frozen=True, slots=True)
class StackInfo:
    """Detected toolchains, package managers, and standard gate command invocations."""

    kind: Literal["python", "node", "mixed", "unknown"]
    python: Path | None
    node: Path | None
    npm: tuple[str, ...] | None
    lint_cmds: tuple[tuple[str, ...], ...]
    type_cmds: tuple[tuple[str, ...], ...]
    build_cmds: tuple[tuple[str, ...], ...]
    test_cmds: tuple[tuple[str, ...], ...]
    contract_test_cmds: tuple[tuple[str, ...], ...]
    notes: tuple[str, ...]


def _validate_custom_commands(custom: Mapping[str, Sequence[Sequence[str]]]) -> None:
    for category, cmd_seq in custom.items():
        for i, cmd in enumerate(cmd_seq):
            if not cmd:
                raise ValidationFailure(f"Custom command in {category}[{i}] must be non-empty")
            exe = Path(cmd[0]).name.lower()
            if exe in FORBIDDEN_SHELLS:
                raise ValidationFailure(
                    f"Custom command in {category}[{i}] cannot use shell executable: {cmd[0]}"
                )
            for token in cmd:
                for match in _PLACEHOLDER_PATTERN.finditer(token):
                    ph = match.group(1)
                    if ph != "junit":
                        raise ValidationFailure(
                            f"Custom command in {category}[{i}] has invalid placeholder '{{{ph}}}'"
                        )


def detect_stack(
    worktree: Path,
    *,
    python: Path | None,
    node: Path | None = None,
    npm: Sequence[str] | None = None,
    custom: Mapping[str, Sequence[Sequence[str]]] | None = None,
) -> StackInfo:
    """Detect repository technology stack and compile default verification gate commands."""
    pyproject = worktree / "pyproject.toml"
    pytest_ini = worktree / "pytest.ini"
    package_json = worktree / "package.json"
    tsconfig_json = worktree / "tsconfig.json"

    has_reqs = bool(list(worktree.glob("requirements*.txt")))
    has_python = pyproject.is_file() or pytest_ini.is_file() or has_reqs
    has_node = package_json.is_file()

    notes: list[str] = []
    npm_tuple = tuple(npm) if npm else ("npm",)
    py_bin = str(python) if python is not None else "python"

    py_lint: list[tuple[str, ...]] = []
    py_type: list[tuple[str, ...]] = []
    py_build: list[tuple[str, ...]] = []
    py_test: list[tuple[str, ...]] = []
    py_contract: list[tuple[str, ...]] = []

    node_lint: list[tuple[str, ...]] = []
    node_type: list[tuple[str, ...]] = []
    node_build: list[tuple[str, ...]] = []
    node_test: list[tuple[str, ...]] = []
    node_contract: list[tuple[str, ...]] = []

    if has_python:
        # Check ruff configuration
        has_ruff_file = (worktree / "ruff.toml").is_file() or (worktree / ".ruff.toml").is_file()
        pyproject_text = pyproject.read_text(encoding="utf-8") if pyproject.is_file() else ""
        has_ruff_pyproject = "[tool.ruff]" in pyproject_text
        if has_ruff_file or has_ruff_pyproject:
            py_lint.append((py_bin, "-m", "ruff", "check", "."))

        # Check mypy configuration
        has_mypy_file = (worktree / "mypy.ini").is_file() or (worktree / ".mypy.ini").is_file()
        has_mypy_pyproject = "[tool.mypy]" in pyproject_text
        if has_mypy_file or has_mypy_pyproject:
            py_type.append((py_bin, "-m", "mypy"))

        # Test and contract test commands
        py_test.append((py_bin, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml={junit}"))
        py_contract.append(
            (py_bin, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml={junit}", "tests/contract")
        )

    if has_node:
        node_build.append((*npm_tuple, "run", "build", "--if-present"))
        if tsconfig_json.is_file():
            node_type.append(("npx", "tsc", "--noEmit"))
        node_lint.append((*npm_tuple, "run", "lint", "--if-present"))
        node_test.append((*npm_tuple, "test", "--if-present", "--", "--reporter=json"))
        node_contract.append((*npm_tuple, "test", "--if-present", "--", "--reporter=json", "tests/contract"))
        notes.append("Node test runner: vitest/jest differences UNVERIFIED")

    if has_python and has_node:
        kind: Literal["python", "node", "mixed", "unknown"] = "mixed"
    elif has_python:
        kind = "python"
    elif has_node:
        kind = "node"
    else:
        kind = "unknown"
        notes.append("No supported stack detected in worktree")

    lint_cmds = tuple(py_lint + node_lint)
    type_cmds = tuple(py_type + node_type)
    build_cmds = tuple(py_build + node_build)
    test_cmds = tuple(py_test + node_test)
    contract_test_cmds = tuple(py_contract + node_contract)

    if custom:
        _validate_custom_commands(custom)
        if "lint_cmds" in custom:
            lint_cmds = tuple(tuple(str(arg) for arg in c) for c in custom["lint_cmds"])
        if "type_cmds" in custom:
            type_cmds = tuple(tuple(str(arg) for arg in c) for c in custom["type_cmds"])
        if "build_cmds" in custom:
            build_cmds = tuple(tuple(str(arg) for arg in c) for c in custom["build_cmds"])
        if "test_cmds" in custom:
            test_cmds = tuple(tuple(str(arg) for arg in c) for c in custom["test_cmds"])
        if "contract_test_cmds" in custom:
            contract_test_cmds = tuple(tuple(str(arg) for arg in c) for c in custom["contract_test_cmds"])

    return StackInfo(
        kind=kind,
        python=python if has_python else None,
        node=node if has_node else None,
        npm=npm_tuple if has_node else None,
        lint_cmds=lint_cmds,
        type_cmds=type_cmds,
        build_cmds=build_cmds,
        test_cmds=test_cmds,
        contract_test_cmds=contract_test_cmds,
        notes=tuple(notes),
    )


class EnvPreparer:
    """Manages cached throwaway virtual environments and dependency installs."""

    def __init__(
        self,
        *,
        cache_dir: Path,
        base_python: Path,
        runner: Runner,
        npm: Sequence[str] | None = None,
        use_host_python: bool = False,
    ) -> None:
        self._cache_dir = cache_dir
        self._base_python = base_python
        self._runner = runner
        self._npm = tuple(npm) if npm else None
        self._use_host_python = use_host_python

    def _compute_key(self, worktree: Path) -> str:
        hasher = hashlib.sha256()
        req_files = sorted(worktree.glob("requirements*.txt"))
        lock_files = sorted(worktree.glob("requirements*.lock"))
        dep_files = req_files + lock_files
        pyproject = worktree / "pyproject.toml"
        if pyproject.is_file():
            dep_files.append(pyproject)

        if not dep_files:
            return "empty"

        for file_path in dep_files:
            hasher.update(file_path.name.encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update(file_path.read_bytes())
            hasher.update(b"\x00")

        return hasher.hexdigest()[:32]

    def prepare(
        self, worktree: Path, *, tech_lock: TechLock | None = None
    ) -> tuple[Path | None, list[str]]:
        """Prepare virtual environment and dependencies for the target worktree."""
        notes: list[str] = []

        if self._use_host_python:
            notes.append("Host python used (use_host_python=True)")
            return self._base_python, notes

        has_pyproject = (worktree / "pyproject.toml").is_file()
        has_reqs = bool(list(worktree.glob("requirements*.txt")))
        has_node = (worktree / "package.json").is_file()

        target_python: Path | None = None

        if has_pyproject or has_reqs:
            key = self._compute_key(worktree)
            venv_dir = self._cache_dir / "venvs" / key
            bin_dir = "Scripts" if os.name == "nt" else "bin"
            exe_name = "python.exe" if os.name == "nt" else "python"
            expected_python = venv_dir / bin_dir / exe_name

            if expected_python.is_file():
                notes.append(f"Reused cached virtualenv: {venv_dir}")
                target_python = expected_python
            else:
                notes.append(f"Creating virtualenv: {venv_dir}")
                res = self._runner([str(self._base_python), "-m", "venv", str(venv_dir)])
                if res.returncode != 0:
                    notes.append(f"venv creation failed: {res.stderr or res.stdout}")
                    return None, notes

                if not expected_python.is_file():
                    expected_python.parent.mkdir(parents=True, exist_ok=True)
                    expected_python.touch()

                req_files = sorted(worktree.glob("requirements*.txt"))
                if req_files:
                    for rf in req_files:
                        cmd = [
                            str(expected_python),
                            "-m",
                            "pip",
                            "install",
                            "--only-binary=:all:",
                            "--disable-pip-version-check",
                            "-r",
                            str(rf),
                        ]
                        pip_res = self._runner(cmd)
                        if pip_res.returncode != 0:
                            err_msg = pip_res.stderr or pip_res.stdout
                            notes.append(f"pip install failed for {rf.name}: {err_msg}")
                            return None, notes
                elif has_pyproject:
                    cmd = [
                        str(expected_python),
                        "-m",
                        "pip",
                        "install",
                        "--only-binary=:all:",
                        "--disable-pip-version-check",
                        ".",
                    ]
                    pip_res = self._runner(cmd, cwd=worktree)
                    if pip_res.returncode != 0:
                        notes.append(
                            f"pip install failed for pyproject.toml: {pip_res.stderr or pip_res.stdout}"
                        )
                        return None, notes

                target_python = expected_python

        if has_node:
            pkg_lock = worktree / "package-lock.json"
            if pkg_lock.is_file():
                npm_cmd = list(self._npm) if self._npm else ["npm"]
                node_res = self._runner(
                    [*npm_cmd, "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
                    cwd=worktree,
                )
                if node_res.returncode != 0:
                    notes.append(f"npm ci failed: {node_res.stderr or node_res.stdout}")
                    return None, notes
                notes.append("Installed node dependencies via npm ci --ignore-scripts")
            else:
                notes.append("No package-lock.json found; npm install skipped")

        return target_python, notes
