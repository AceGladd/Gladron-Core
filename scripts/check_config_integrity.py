"""Configuration integrity guard for pyproject.toml and source pragmas."""

from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final


@dataclass(frozen=True, slots=True)
class IntegrityViolation:
    file: str
    rule: str
    message: str


ALLOWED_UNTYPED_MODULES: Final[frozenset[str]] = frozenset(
    {
        "PIL",
        "pystray",
        "psutil",
        "tree_sitter",
        "tree_sitter_python",
        "tree_sitter_typescript",
        "uiautomation",
        "winpty",
        "winrt",
        "windows_toasts",
        "mutmut",
    }
)

REQUIRED_RUFF_FAMILIES: Final[frozenset[str]] = frozenset(
    {"E", "F", "B", "S", "I", "UP", "PTH", "ASYNC"}
)

ALLOWED_PER_FILE_IGNORE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tests/**",
        "app/core/safe_exec.py",
        "app/workers/process.py",
        "app/launcher.py",
    }
)

FORBIDDEN_TEST_CALLS: Final[frozenset[str]] = frozenset(
    {
        "pytest.mark.skip",
        "pytest.mark.skipif",
        "pytest.mark.xfail",
        "pytest.skip",
        "pytest.xfail",
        "pytest.importorskip",
    }
)


def check_pyproject(path: Path) -> list[IntegrityViolation]:
    """Check pyproject.toml against non-negotiable configuration integrity rules."""
    violations: list[IntegrityViolation] = []
    if not path.is_file():
        return [IntegrityViolation(str(path), "MISSING_PYPROJECT", f"File not found: {path}")]

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError) as exc:
        return [IntegrityViolation(str(path), "INVALID_TOML", f"Failed to parse TOML: {exc}")]

    tool = data.get("tool", {})

    # 1. MYPY_STRICT
    mypy = tool.get("mypy", {})
    if mypy.get("strict") is not True:
        violations.append(
            IntegrityViolation(str(path), "MYPY_STRICT", "[tool.mypy] strict must be true")
        )

    # 2. MYPY_IGNORE_ERRORS
    if mypy.get("ignore_errors") is True:
        violations.append(
            IntegrityViolation(str(path), "MYPY_IGNORE_ERRORS", "ignore_errors = true in [tool.mypy]")
        )
    for ov in mypy.get("overrides", []):
        if isinstance(ov, dict) and ov.get("ignore_errors") is True:
            violations.append(
                IntegrityViolation(
                    str(path), "MYPY_IGNORE_ERRORS", "ignore_errors = true in [[tool.mypy.overrides]]"
                )
            )

    # 3. MYPY_OVERRIDE
    for ov in mypy.get("overrides", []):
        if not isinstance(ov, dict):
            continue
        raw_mod = ov.get("module")
        modules: list[str] = (
            [raw_mod]
            if isinstance(raw_mod, str)
            else (raw_mod if isinstance(raw_mod, list) else [])
        )
        if ov.get("ignore_missing_imports") is True:
            for m in modules:
                top_pkg = m.split(".")[0]
                if top_pkg not in ALLOWED_UNTYPED_MODULES:
                    violations.append(
                        IntegrityViolation(
                            str(path),
                            "MYPY_OVERRIDE",
                            f"Module '{m}' (top '{top_pkg}') has ignore_missing_imports=true but is not in ALLOWED_UNTYPED_MODULES",
                        )
                    )
        if ov.get("disallow_untyped_defs") is False:
            violations.append(
                IntegrityViolation(
                    str(path), "MYPY_OVERRIDE", "disallow_untyped_defs = false in override"
                )
            )
        if ov.get("check_untyped_defs") is False:
            violations.append(
                IntegrityViolation(
                    str(path), "MYPY_OVERRIDE", "check_untyped_defs = false in override"
                )
            )
        if ov.get("disallow_any_generics") is False:
            violations.append(
                IntegrityViolation(
                    str(path), "MYPY_OVERRIDE", "disallow_any_generics = false in override"
                )
            )

    # 4. RUFF_SELECT
    ruff = tool.get("ruff", {})
    lint = ruff.get("lint", {})
    select_list = lint.get("select", ruff.get("select", []))
    select_set = set(select_list) if isinstance(select_list, list) else set()
    missing_families = REQUIRED_RUFF_FAMILIES - select_set
    if missing_families:
        violations.append(
            IntegrityViolation(
                str(path),
                "RUFF_SELECT",
                f"Required ruff families missing from select: {sorted(missing_families)}",
            )
        )

    # 5. RUFF_IGNORE
    for sec, name in ((lint, "tool.ruff.lint"), (ruff, "tool.ruff")):
        ign = sec.get("ignore")
        if ign is not None and (not isinstance(ign, list) or len(ign) > 0):
            violations.append(
                IntegrityViolation(str(path), "RUFF_IGNORE", f"[{name}] ignore entry is forbidden")
            )
        ext_ign = sec.get("extend-ignore")
        if ext_ign is not None and (not isinstance(ext_ign, list) or len(ext_ign) > 0):
            violations.append(
                IntegrityViolation(
                    str(path), "RUFF_IGNORE", f"[{name}] extend-ignore entry is forbidden"
                )
            )

    # 6. RUFF_PER_FILE
    per_file = lint.get("per-file-ignores", {})
    if isinstance(per_file, dict):
        for key in per_file:
            if key not in ALLOWED_PER_FILE_IGNORE_KEYS:
                violations.append(
                    IntegrityViolation(
                        str(path),
                        "RUFF_PER_FILE",
                        f"per-file-ignores key '{key}' is not in ALLOWED_PER_FILE_IGNORE_KEYS",
                    )
                )

    # 7. PYTEST_ADDOPTS & 8. COV_THRESHOLD
    pytest_cfg = tool.get("pytest", {}).get("ini_options", {})
    addopts = str(pytest_cfg.get("addopts", ""))
    for opt in ("-p no:", "--ignore", "-k ", "--deselect", "--maxfail=0"):
        if opt in addopts:
            violations.append(
                IntegrityViolation(
                    str(path), "PYTEST_ADDOPTS", f"addopts contains forbidden option '{opt}'"
                )
            )

    cov_match = re.search(r"--cov-fail-under[=\s](\d+(?:\.\d+)?)", addopts)
    if not cov_match:
        violations.append(
            IntegrityViolation(str(path), "PYTEST_ADDOPTS", "addopts lacks required --cov-fail-under=")
        )
    else:
        threshold = float(cov_match.group(1))
        if threshold < 85.0:
            violations.append(
                IntegrityViolation(
                    str(path),
                    "COV_THRESHOLD",
                    f"--cov-fail-under value {threshold} is below required threshold 85",
                )
            )

    # 9. PYTEST_WARNINGS
    filterwarnings = pytest_cfg.get("filterwarnings")
    if (
        not isinstance(filterwarnings, list)
        or len(filterwarnings) == 0
        or filterwarnings[0] != "error"
    ):
        violations.append(
            IntegrityViolation(
                str(path),
                "PYTEST_WARNINGS",
                "pytest filterwarnings missing or first entry is not 'error'",
            )
        )

    # 10. PYTEST_MARKERS
    xfail_strict = pytest_cfg.get("xfail_strict")
    if xfail_strict is False or (
        isinstance(xfail_strict, str) and xfail_strict.strip().lower() == "false"
    ):
        violations.append(
            IntegrityViolation(
                str(path), "PYTEST_MARKERS", "xfail_strict = false is forbidden in pytest options"
            )
        )

    return violations


def _resolve_call_or_attr(node: ast.AST) -> str | None:
    """Extract dotted name from an Attribute, Name, or Call node."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _resolve_call_or_attr(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return _resolve_call_or_attr(node.func)
    return None


def check_source_pragmas(root: Path) -> list[IntegrityViolation]:
    """Scan *.py files under root/app and root/tests for forbidden pragma and skip usage."""
    violations: list[IntegrityViolation] = []
    py_files: list[Path] = []
    for sub in ("app", "tests"):
        sub_dir = root / sub
        if sub_dir.is_dir():
            py_files.extend(sorted(sub_dir.rglob("*.py")))

    for py_path in py_files:
        raw_bytes = py_path.read_bytes()

        # Tokenize comments
        try:
            tokens = list(tokenize.tokenize(io.BytesIO(raw_bytes).readline))
        except (tokenize.TokenError, SyntaxError) as exc:
            violations.append(
                IntegrityViolation(str(py_path), "SYNTAX_ERROR", f"Failed to tokenize: {exc}")
            )
            continue

        for tok in tokens:
            if tok.type == tokenize.COMMENT:
                comment = tok.string.strip()
                # TYPE_IGNORE_FORM: must carry error codes AND reason comment
                if re.search(r"#\s*type:\s*ignore", comment) and not re.search(
                    r"^#\s*type:\s*ignore\[[a-z0-9\-, ]+\]\s+#\s+\S.*$", comment
                ):
                    violations.append(
                        IntegrityViolation(
                            str(py_path),
                            "TYPE_IGNORE_FORM",
                            f"line {tok.start[0]}: type: ignore comment '{comment}' missing codes or reason",
                        )
                    )
                # Rule NOQA_FORM: must specify rule code
                if re.search(r"#\s*noqa(?!:\s*[A-Z]+\d+)", comment):
                    violations.append(
                        IntegrityViolation(
                            str(py_path),
                            "NOQA_FORM",
                            f"line {tok.start[0]}: noqa comment '{comment}' missing specific rule code",
                        )
                    )

        # AST test skip check
        rel = py_path.relative_to(root).as_posix()
        if (
            rel.startswith("tests/")
            and rel != "tests/conftest.py"
            and not rel.startswith("tests/support/")
        ):
            text = raw_bytes.decode("utf-8", errors="replace")
            try:
                tree = ast.parse(text, filename=str(py_path))
            except SyntaxError as exc:
                violations.append(
                    IntegrityViolation(
                        str(py_path), "SYNTAX_ERROR", f"Failed to parse AST: {exc}"
                    )
                )
                continue

            class _SkipVisitor(ast.NodeVisitor):
                def __init__(self, target_file: str) -> None:
                    self.target_file = target_file
                    self.found: list[IntegrityViolation] = []

                def _check(self, name: str | None, lineno: int) -> None:
                    if name in FORBIDDEN_TEST_CALLS:
                        self.found.append(
                            IntegrityViolation(
                                self.target_file,
                                "TEST_SKIP",
                                f"line {lineno}: test references forbidden '{name}'",
                            )
                        )

                def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                    for dec in node.decorator_list:
                        self._check(_resolve_call_or_attr(dec), dec.lineno)
                    self.generic_visit(node)

                def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                    for dec in node.decorator_list:
                        self._check(_resolve_call_or_attr(dec), dec.lineno)
                    self.generic_visit(node)

                def visit_ClassDef(self, node: ast.ClassDef) -> None:
                    for dec in node.decorator_list:
                        self._check(_resolve_call_or_attr(dec), dec.lineno)
                    self.generic_visit(node)

                def visit_Call(self, node: ast.Call) -> None:
                    self._check(_resolve_call_or_attr(node.func), node.lineno)
                    self.generic_visit(node)

            visitor = _SkipVisitor(str(py_path))
            visitor.visit(tree)
            violations.extend(visitor.found)

    return violations


def main(argv: Sequence[str] | None = None) -> int:
    """Run configuration integrity checks on backend."""
    parser = argparse.ArgumentParser(
        description="Verify pyproject.toml and source code integrity"
    )
    parser.add_argument(
        "--root",
        default="backend",
        help="Path to backend directory containing pyproject.toml (default: backend)",
    )
    args = parser.parse_args(args=list(argv) if argv is not None else None)

    root = Path(args.root)
    pyproject = root / "pyproject.toml"

    violations: list[IntegrityViolation] = []
    if not pyproject.is_file():
        violations.append(
            IntegrityViolation(str(pyproject), "MISSING_PYPROJECT", f"File not found: {pyproject}")
        )
    else:
        violations.extend(check_pyproject(pyproject))

    violations.extend(check_source_pragmas(root))

    for v in violations:
        print(f"{v.file}: {v.rule}: {v.message}")

    if violations:
        print(f"CONFIG INTEGRITY FAILED: {len(violations)}")
        return 1

    print("CONFIG INTEGRITY OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
