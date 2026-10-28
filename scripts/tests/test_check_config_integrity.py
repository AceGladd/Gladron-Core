"""Tests for configuration integrity guard scripts/check_config_integrity.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_config_integrity
from check_config_integrity import (
    check_pyproject,
    check_source_pragmas,
    main,
)


def test_module_import() -> None:
    assert check_config_integrity.REQUIRED_RUFF_FAMILIES is not None

BASE_VALID_PYPROJECT: str = """
[project]
name = "sample"
version = "0.0.0"

[tool.mypy]
strict = true

[tool.ruff]
line-length = 110

[tool.ruff.lint]
select = ["E", "F", "B", "S", "I", "UP", "PTH", "ASYNC"]

[tool.ruff.lint.per-file-ignores]
"tests/**" = ["S101"]

[tool.pytest.ini_options]
addopts = "--cov=app --cov-fail-under=85"
filterwarnings = ["error"]
"""


def test_rule_mypy_strict(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    p.write_text(BASE_VALID_PYPROJECT.replace("strict = true", "strict = false"), encoding="utf-8")
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "MYPY_STRICT" in rules


def test_rule_mypy_ignore_errors(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    p.write_text(
        BASE_VALID_PYPROJECT.replace("strict = true", "strict = true\nignore_errors = true"),
        encoding="utf-8",
    )
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "MYPY_IGNORE_ERRORS" in rules


def test_rule_mypy_override(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    bad_override = (
        BASE_VALID_PYPROJECT
        + "\n[[tool.mypy.overrides]]\nmodule = 'unknown_external_pkg'\nignore_missing_imports = true\n"
    )
    p.write_text(bad_override, encoding="utf-8")
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "MYPY_OVERRIDE" in rules

    weakened_override = (
        BASE_VALID_PYPROJECT
        + "\n[[tool.mypy.overrides]]\nmodule = 'psutil'\ndisallow_untyped_defs = false\n"
    )
    p.write_text(weakened_override, encoding="utf-8")
    violations2 = check_pyproject(p)
    rules2 = [v.rule for v in violations2]
    assert "MYPY_OVERRIDE" in rules2


def test_rule_ruff_select(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    p.write_text(
        BASE_VALID_PYPROJECT.replace('"ASYNC"', '"E"'),
        encoding="utf-8",
    )
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "RUFF_SELECT" in rules


def test_rule_ruff_ignore(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    bad_ignore = BASE_VALID_PYPROJECT.replace(
        'select = ["E", "F", "B", "S", "I", "UP", "PTH", "ASYNC"]',
        'select = ["E", "F", "B", "S", "I", "UP", "PTH", "ASYNC"]\nignore = ["E501"]',
    )
    p.write_text(bad_ignore, encoding="utf-8")
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "RUFF_IGNORE" in rules


def test_rule_ruff_per_file(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    bad_pfi = BASE_VALID_PYPROJECT.replace(
        '"tests/**" = ["S101"]',
        '"tests/**" = ["S101"]\n"unauthorized/file.py" = ["S101"]',
    )
    p.write_text(bad_pfi, encoding="utf-8")
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "RUFF_PER_FILE" in rules


def test_rule_pytest_addopts(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    bad_addopts = BASE_VALID_PYPROJECT.replace(
        'addopts = "--cov=app --cov-fail-under=85"',
        'addopts = "--cov=app --ignore=tests --cov-fail-under=85"',
    )
    p.write_text(bad_addopts, encoding="utf-8")
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "PYTEST_ADDOPTS" in rules

    lacking_cov = BASE_VALID_PYPROJECT.replace(
        'addopts = "--cov=app --cov-fail-under=85"',
        'addopts = "-ra"',
    )
    p.write_text(lacking_cov, encoding="utf-8")
    violations2 = check_pyproject(p)
    rules2 = [v.rule for v in violations2]
    assert "PYTEST_ADDOPTS" in rules2


def test_rule_cov_threshold(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    low_cov = BASE_VALID_PYPROJECT.replace("--cov-fail-under=85", "--cov-fail-under=80")
    p.write_text(low_cov, encoding="utf-8")
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "COV_THRESHOLD" in rules


def test_rule_pytest_warnings(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    bad_warnings = BASE_VALID_PYPROJECT.replace(
        'filterwarnings = ["error"]',
        'filterwarnings = ["ignore"]',
    )
    p.write_text(bad_warnings, encoding="utf-8")
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "PYTEST_WARNINGS" in rules


def test_rule_pytest_markers(tmp_path: Path) -> None:
    p = tmp_path / "pyproject.toml"
    bad_markers = BASE_VALID_PYPROJECT.replace(
        'filterwarnings = ["error"]',
        'filterwarnings = ["error"]\nxfail_strict = false',
    )
    p.write_text(bad_markers, encoding="utf-8")
    violations = check_pyproject(p)
    rules = [v.rule for v in violations]
    assert "PYTEST_MARKERS" in rules


def test_rule_type_ignore_form(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True)
    bad_py = app_dir / "bad.py"
    bad_py.write_text("x = 1  # type: ignore\n", encoding="utf-8")

    violations = check_source_pragmas(tmp_path)
    rules = [v.rule for v in violations]
    assert "TYPE_IGNORE_FORM" in rules

    # Correct form should pass
    good_py = app_dir / "good.py"
    bad_py.unlink()
    good_py.write_text("x = 1  # type: ignore[attr-defined] # needed for untyped library\n", encoding="utf-8")
    violations_clean = check_source_pragmas(tmp_path)
    assert violations_clean == []


def test_rule_noqa_form(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True)
    bad_py = app_dir / "bad.py"
    bad_py.write_text("x = 1  # noqa\n", encoding="utf-8")

    violations = check_source_pragmas(tmp_path)
    rules = [v.rule for v in violations]
    assert "NOQA_FORM" in rules

    # Correct form should pass
    bad_py.unlink()
    good_py = app_dir / "good.py"
    good_py.write_text("x = 1  # noqa: E501\n", encoding="utf-8")
    violations_clean = check_source_pragmas(tmp_path)
    assert violations_clean == []


def test_rule_test_skip(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)

    # 1. Direct call to pytest.skip
    test_file = tests_dir / "test_a.py"
    test_file.write_text("import pytest\ndef test_fn():\n    pytest.skip('reason')\n", encoding="utf-8")
    violations = check_source_pragmas(tmp_path)
    assert "TEST_SKIP" in [v.rule for v in violations]

    # 2. Decorator @pytest.mark.skipif
    test_file.write_text("import pytest\n@pytest.mark.skipif(True, reason='x')\ndef test_b():\n    pass\n", encoding="utf-8")
    violations2 = check_source_pragmas(tmp_path)
    assert "TEST_SKIP" in [v.rule for v in violations2]

    # 3. String literal in test fixture must NOT trigger false positive
    test_file.write_text("def test_fixture_source():\n    src = 'pytest.skip(\"msg\")'\n", encoding="utf-8")
    assert check_source_pragmas(tmp_path) == []

    # 4. conftest.py is exempt
    conftest = tests_dir / "conftest.py"
    conftest.write_text("import pytest\npytest.skip('in conftest')\n", encoding="utf-8")
    assert check_source_pragmas(tmp_path) == []

    # 5. tests/support/** is exempt
    support_dir = tests_dir / "support"
    support_dir.mkdir()
    support_file = support_dir / "helper.py"
    support_file.write_text("import pytest\npytest.skip('in support helper')\n", encoding="utf-8")
    assert check_source_pragmas(tmp_path) == []


def test_real_backend_pyproject_passes() -> None:
    real_pyproject = Path(__file__).resolve().parents[2] / "backend" / "pyproject.toml"
    violations = check_pyproject(real_pyproject)
    assert violations == []


def test_main_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 1. Missing directory/file fails with 1
    code = main(["--root", str(tmp_path / "missing")])
    assert code == 1
    assert "CONFIG INTEGRITY FAILED" in capsys.readouterr().out

    # 2. Clean backend passes with 0
    real_backend = Path(__file__).resolve().parents[2] / "backend"
    code_real = main(["--root", str(real_backend)])
    assert code_real == 0
    assert "CONFIG INTEGRITY OK" in capsys.readouterr().out
