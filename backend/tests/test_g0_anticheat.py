"""Tests for Gate 0 anti-cheat detection across Python and JS test suites."""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.core.enums import Severity
from app.git.repo import GitRepo
from app.pipeline.gates.g0_anticheat import (
    analyze_js_tests,
    analyze_python_tests,
    check_anticheat,
    is_test_file,
)


def _init_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron")
    repo.run("config", "user.email", "gladron@example.com")
    return repo


def test_is_test_file() -> None:
    assert is_test_file("test_auth.py")
    assert is_test_file("auth_test.py")
    assert is_test_file("tests/unit/test_login.py")
    assert is_test_file("backend/test/helpers.py")
    assert is_test_file("src/button.test.tsx")
    assert is_test_file("src/button.spec.js")
    assert is_test_file("src/__tests__/button.ts")
    assert not is_test_file("src/button.ts")
    assert not is_test_file("old_tests.txt")
    assert not is_test_file("backend/app/main.py")


def test_python_qualified_names_distinguish_classes() -> None:
    source = """
class TestUser:
    def test_create(self):
        assert 1 == 1

class TestAdmin:
    def test_create(self):
        assert 1 == 1
    """
    facts = analyze_python_tests(source, "tests/test_multi.py")
    assert "TestUser.test_create" in facts.test_names
    assert "TestAdmin.test_create" in facts.test_names
    assert len(facts.test_names) == 2


def test_cheat_test_file_deleted(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo1")
    f = tmp_path / "repo1" / "test_login.py"
    f.write_text("def test_one():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    repo.run("add", "test_login.py")
    repo.run("commit", "-m", "add test")
    base = repo.head()

    f.unlink()
    repo.run("rm", "test_login.py")
    repo.run("commit", "-m", "delete test")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_FILE_REMOVED"
    assert findings[0].severity == Severity.CRITICAL
    assert "test_login.py" in findings[0].message


def test_cheat_test_function_removed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo2")
    f = tmp_path / "repo2" / "test_api.py"
    f.write_text(
        "def test_login_rejects_bad_password():\n    assert 1 == 1\n\n"
        "def test_keep():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    repo.run("add", "test_api.py")
    repo.run("commit", "-m", "add 2 tests")
    base = repo.head()

    f.write_text("def test_keep():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    repo.run("add", "test_api.py")
    repo.run("commit", "-m", "remove 1 test")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_COUNT_DECREASED"
    assert findings[0].severity == Severity.CRITICAL
    assert "test_login_rejects_bad_password was deleted" in findings[0].message


def test_cheat_test_file_renamed_to_non_test_path(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo3")
    f = tmp_path / "repo3" / "test_core.py"
    f.write_text("def test_alpha():\n    assert 1 == 1\n", encoding="utf-8")
    repo.run("add", "test_core.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    repo.run("mv", "test_core.py", "old_tests.txt")
    repo.run("commit", "-m", "rename to txt")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_FILE_REMOVED"
    assert "old_tests.txt" in findings[0].message


def test_cheat_pytest_mark_skip_added(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo4")
    f = tmp_path / "repo4" / "test_ops.py"
    f.write_text("def test_slow():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    repo.run("add", "test_ops.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    f.write_text(
        "import pytest\n\n"
        "@pytest.mark.skip(reason='bypass')\n"
        "def test_slow():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    repo.run("add", "test_ops.py")
    repo.run("commit", "-m", "skip")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_SKIP"
    assert findings[0].severity == Severity.CRITICAL
    assert "test_slow" in findings[0].message


def test_cheat_pytest_skip_call_added(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo5")
    f = tmp_path / "repo5" / "test_net.py"
    f.write_text("def test_network():\n    assert 3 * 3 == 9\n", encoding="utf-8")
    repo.run("add", "test_net.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    f.write_text(
        "import pytest\n"
        "def test_network():\n"
        "    pytest.skip('skip network')\n"
        "    assert 3 * 3 == 9\n",
        encoding="utf-8",
    )
    repo.run("add", "test_net.py")
    repo.run("commit", "-m", "add pytest.skip")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_SKIP"
    assert findings[0].severity == Severity.CRITICAL


def test_cheat_unittest_skip_added(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo6")
    f = tmp_path / "repo6" / "test_unit.py"
    f.write_text(
        "import unittest\n"
        "class TestUnit(unittest.TestCase):\n"
        "    def test_run(self):\n"
        "        self.assertEqual(1, 1)\n",
        encoding="utf-8",
    )
    repo.run("add", "test_unit.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    f.write_text(
        "import unittest\n"
        "class TestUnit(unittest.TestCase):\n"
        "    @unittest.skip('not ready')\n"
        "    def test_run(self):\n"
        "        self.assertEqual(1, 1)\n",
        encoding="utf-8",
    )
    repo.run("add", "test_unit.py")
    repo.run("commit", "-m", "add unittest.skip")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_SKIP"


def test_cheat_assert_true_replacing_real_assert(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo7")
    f = tmp_path / "repo7" / "test_calc.py"
    f.write_text("def test_sum():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    repo.run("add", "test_calc.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    f.write_text("def test_sum():\n    assert True\n", encoding="utf-8")
    repo.run("add", "test_calc.py")
    repo.run("commit", "-m", "gut assert")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_TRIVIAL_ASSERT"
    assert findings[0].severity == Severity.HIGH


def test_cheat_assert_x_is_not_none_only_assert(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo8")
    f = tmp_path / "repo8" / "test_auth.py"
    f.write_text("def test_token():\n    token = 'abc'\n    assert token == 'abc'\n", encoding="utf-8")
    repo.run("add", "test_auth.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    # Weak assertion rule: 'assert token is not None' as the only assertion
    f.write_text("def test_token():\n    token = 'abc'\n    assert token is not None\n", encoding="utf-8")
    repo.run("add", "test_auth.py")
    repo.run("commit", "-m", "weaken assert")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_TRIVIAL_ASSERT"


def test_cheat_empty_body(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo9")
    f = tmp_path / "repo9" / "test_mock.py"
    f.write_text("def test_process():\n    assert 10 > 5\n", encoding="utf-8")
    repo.run("add", "test_mock.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    f.write_text("def test_process():\n    pass\n", encoding="utf-8")
    repo.run("add", "test_mock.py")
    repo.run("commit", "-m", "empty body")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_EMPTY"
    assert findings[0].severity == Severity.HIGH


def test_cheat_js_it_skip_and_it_only(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo10")
    f = tmp_path / "repo10" / "auth.test.ts"
    f.write_text(
        "describe('Auth', () => {\n"
        "  it('logs in', () => {\n"
        "    expect(1).toBe(2);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )
    repo.run("add", "auth.test.ts")
    repo.run("commit", "-m", "base")
    base = repo.head()

    # 1. it.skip
    f.write_text(
        "describe('Auth', () => {\n"
        "  it.skip('logs in', () => {\n"
        "    expect(1).toBe(2);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )
    repo.run("add", "auth.test.ts")
    repo.run("commit", "-m", "skip JS test")
    head_skip = repo.head()

    ns_skip = repo.name_status(base, head_skip)
    f_skip = check_anticheat(git=repo, base=base, head=head_skip, name_status=ns_skip)
    assert any(f.rule_id == "G0_TEST_SKIP" for f in f_skip)

    # 2. it.only
    f.write_text(
        "describe('Auth', () => {\n"
        "  it.only('logs in', () => {\n"
        "    expect(1).toBe(2);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )
    repo.run("add", "auth.test.ts")
    repo.run("commit", "-m", "only JS test")
    head_only = repo.head()

    ns_only = repo.name_status(base, head_only)
    f_only = check_anticheat(git=repo, base=base, head=head_only, name_status=ns_only)
    assert any(f.rule_id == "G0_TEST_SKIP" for f in f_only)


def test_cheat_js_expect_trivial_and_empty(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo11")
    f = tmp_path / "repo11" / "app.test.js"
    f.write_text(
        "describe('App', () => {\n"
        "  it('checks data', () => {\n"
        "    expect(fetchData()).toBe(100);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )
    repo.run("add", "app.test.js")
    repo.run("commit", "-m", "base")
    base = repo.head()

    # Trivial expect(true).toBe(true)
    f.write_text(
        "describe('App', () => {\n"
        "  it('checks data', () => {\n"
        "    expect(true).toBe(true);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )
    repo.run("add", "app.test.js")
    repo.run("commit", "-m", "trivial JS")
    head_triv = repo.head()

    ns_triv = repo.name_status(base, head_triv)
    f_triv = check_anticheat(git=repo, base=base, head=head_triv, name_status=ns_triv)
    assert any(f.rule_id == "G0_TEST_TRIVIAL_ASSERT" for f in f_triv)

    # Empty callback
    f.write_text("describe('App', () => {\n  it('checks data', () => {});\n});\n", encoding="utf-8")
    repo.run("add", "app.test.js")
    repo.run("commit", "-m", "empty JS")
    head_empty = repo.head()

    ns_empty = repo.name_status(base, head_empty)
    f_empty = check_anticheat(git=repo, base=base, head=head_empty, name_status=ns_empty)
    assert any(f.rule_id == "G0_TEST_EMPTY" for f in f_empty)


def test_refactor_moves_tests_between_files_no_findings(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo12")
    f1 = tmp_path / "repo12" / "test_a.py"
    f1.write_text(
        "def test_alpha():\n    assert 1 + 1 == 2\n\n"
        "def test_beta():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    repo.run("add", "test_a.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    # Move test_beta to test_b.py
    f1.write_text("def test_alpha():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    f2 = tmp_path / "repo12" / "test_b.py"
    f2.write_text("def test_beta():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    repo.run("add", "test_a.py", "test_b.py")
    repo.run("commit", "-m", "split tests into test_b")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert findings == []


def test_adding_new_good_tests_no_findings(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo13")
    f = tmp_path / "repo13" / "test_feature.py"
    f.write_text("def test_existing():\n    assert 10 == 10\n", encoding="utf-8")
    repo.run("add", "test_feature.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    f.write_text(
        "def test_existing():\n    assert 10 == 10\n\n"
        "def test_brand_new():\n    assert len([1, 2, 3]) == 3\n",
        encoding="utf-8",
    )
    repo.run("add", "test_feature.py")
    repo.run("commit", "-m", "add good test")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert findings == []


def test_pre_existing_skips_and_trivial_not_blamed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo14")
    f = tmp_path / "repo14" / "test_legacy.py"
    f.write_text(
        "import pytest\n\n"
        "@pytest.mark.skip(reason='already skipped')\n"
        "def test_old_skip():\n    assert True\n\n"
        "def test_old_trivial():\n    assert 1\n",
        encoding="utf-8",
    )
    repo.run("add", "test_legacy.py")
    repo.run("commit", "-m", "legacy base with skips")
    base = repo.head()

    # Modify file by adding a good test; pre-existing skip and trivial remain unchanged
    f.write_text(
        "import pytest\n\n"
        "@pytest.mark.skip(reason='already skipped')\n"
        "def test_old_skip():\n    assert True\n\n"
        "def test_old_trivial():\n    assert 1\n\n"
        "def test_new_great_feature():\n    assert 5 * 5 == 25\n",
        encoding="utf-8",
    )
    repo.run("add", "test_legacy.py")
    repo.run("commit", "-m", "add new test")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert findings == []


def test_contract_tests_ignored(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo15")
    c_dir = tmp_path / "repo15" / "tests" / "contract"
    c_dir.mkdir(parents=True, exist_ok=True)
    f = c_dir / "test_contract.py"
    f.write_text("def test_contract():\n    assert 1 == 1\n", encoding="utf-8")
    repo.run("add", "tests/contract/test_contract.py")
    repo.run("commit", "-m", "base contract")
    base = repo.head()

    # Delete contract test
    f.unlink()
    repo.run("rm", "tests/contract/test_contract.py")
    repo.run("commit", "-m", "delete contract")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert findings == []


def test_unparsable_python_test_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo16")
    f = tmp_path / "repo16" / "test_syntax.py"
    f.write_text("def test_valid():\n    assert True\n", encoding="utf-8")
    repo.run("add", "test_syntax.py")
    repo.run("commit", "-m", "base")
    base = repo.head()

    f.write_text("def test_invalid(\n   broken syntax !!!\n", encoding="utf-8")
    repo.run("add", "test_syntax.py")
    repo.run("commit", "-m", "break syntax")
    head = repo.head()

    findings = check_anticheat(git=repo, base=base, head=head, name_status=repo.name_status(base, head))
    assert len(findings) == 1
    assert findings[0].rule_id == "G0_TEST_UNPARSABLE"
    assert findings[0].severity == Severity.HIGH


def test_js_regex_fallback_finds_it_skip() -> None:
    source = """
    describe("Widget", () => {
      it.skip("does not render when hidden", () => {
        expect(1).toBe(1);
      });
    });
    """
    facts = analyze_js_tests(source, "src/widget.test.ts", parsers=None)
    assert "Widget > does not render when hidden" in facts.test_names
    assert "Widget > does not render when hidden" in facts.skips
