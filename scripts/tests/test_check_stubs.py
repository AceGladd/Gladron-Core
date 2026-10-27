"""Unit tests for check_stubs anti-stub detector."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_stubs


def test_function_body_pass() -> None:
    source = "def foo() -> None:\n    pass\n"
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 1
    assert violations[0].rule == "STUB_BODY"


def test_function_docstring_only() -> None:
    source = 'def foo() -> None:\n    """Docstring only."""\n'
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 1
    assert violations[0].rule == "STUB_BODY"


def test_function_body_ellipsis() -> None:
    source = "def foo() -> None:\n    ...\n"
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 1
    assert violations[0].rule == "STUB_BODY"


def test_function_raises_not_implemented() -> None:
    source = 'def foo() -> None:\n    raise NotImplementedError("x")\n'
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 1
    assert violations[0].rule == "STUB_BODY"


def test_method_decorated_abstractmethod() -> None:
    source = (
        "from abc import abstractmethod\n"
        "class C:\n"
        "    @abstractmethod\n"
        "    def foo(self) -> None:\n"
        "        pass\n"
    )
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 0


def test_method_in_protocol_with_ellipsis() -> None:
    source = (
        "from typing import Protocol\n"
        "class P(Protocol):\n"
        "    def foo(self) -> None:\n"
        "        ...\n"
    )
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 0


def test_silent_except() -> None:
    source = (
        "try:\n"
        "    int('bad')\n"
        "except Exception:\n"
        "    pass\n"
    )
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 1
    assert violations[0].rule == "SILENT_EXCEPT"


def test_comment_markers_and_phrases() -> None:
    source_marker = "x = 1  # " + "TODO: later\n"
    violations_marker = check_stubs.scan_python_source(source_marker, "sample.py")
    assert len(violations_marker) == 1
    assert violations_marker[0].rule == "MARKER"

    source_phrase = "x = 1  # " + "implement this later\n"
    violations_phrase = check_stubs.scan_python_source(source_phrase, "sample.py")
    assert len(violations_phrase) == 1
    assert violations_phrase[0].rule == "PHRASE"


def test_fully_implemented_function_with_normal_comment() -> None:
    source = (
        "# Regular descriptive note\n"
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
    )
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 0


def test_pragma_allowed_stub() -> None:
    source = (
        "def hook() -> None:  # stubcheck: allow(abstract hook by design)\n"
        "    pass\n"
    )
    violations = check_stubs.scan_python_source(source, "sample.py")
    assert len(violations) == 0


def test_fixtures_directory_skipped(tmp_path: Path) -> None:
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    bad_file = fixtures_dir / "bad.py"
    bad_file.write_text("def bad():\n    pass\n", encoding="utf-8")
    violations = check_stubs.scan_paths([tmp_path])
    assert len(violations) == 0


def test_main_cli_execution(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ret_clean = check_stubs.main([str(tmp_path)])
    captured_clean = capsys.readouterr()
    assert ret_clean == 0
    assert "STUBCHECK OK" in captured_clean.out

    bad_file = tmp_path / "stub.py"
    bad_file.write_text("def bad():\n    pass\n", encoding="utf-8")
    ret_bad = check_stubs.main([str(tmp_path)])
    captured_bad = capsys.readouterr()
    assert ret_bad == 1
    assert "STUBCHECK FAILED" in captured_bad.out


def test_typescript_comment_marker_and_string_literal() -> None:
    ts_with_marker = "const a = 1; // " + "TODO fix\n"
    violations_marker = check_stubs.scan_text_source(ts_with_marker, "test.ts", "clike")
    assert len(violations_marker) == 1
    assert violations_marker[0].rule == "MARKER"

    ts_with_code = 'const input = <input placeholder="Search" />;\n'
    violations_code = check_stubs.scan_text_source(ts_with_code, "test.ts", "clike")
    assert len(violations_code) == 0


def test_python_syntax_error() -> None:
    source = "def broken(\n"
    violations = check_stubs.scan_python_source(source, "syntax_err.py")
    assert len(violations) == 1
    assert violations[0].rule == "SYNTAX"
