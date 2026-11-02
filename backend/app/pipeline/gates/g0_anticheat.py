"""Gate G0 anti-cheat detection: test file deletion, test removal, skips, trivial asserts, and empty tests."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import tree_sitter

from app.core.enums import GateId, Severity
from app.core.errors import GladronError
from app.core.types import Finding, make_fingerprint
from app.git.repo import GitRepo
from app.pipeline.globs import normalize_repo_path

__all__ = [
    "ParseError",
    "TestFacts",
    "analyze_js_tests",
    "analyze_python_tests",
    "check_anticheat",
    "is_test_file",
]


class ParseError(GladronError, SyntaxError):
    """Raised when a test source file cannot be parsed."""


@dataclass(frozen=True, slots=True)
class TestFacts:
    """Facts extracted from a single test file."""

    path: str
    test_names: frozenset[str]
    skips: frozenset[str]
    trivial: frozenset[str]
    empty: frozenset[str]


def is_test_file(path: str) -> bool:
    """Determine whether path is a Python or JS/TS test file."""
    try:
        norm = normalize_repo_path(path)
    except Exception:
        norm = path.replace("\\", "/")

    parts = norm.split("/")
    filename = Path(norm).name.lower()

    # Python test files: test_*.py, *_test.py, or any .py under tests/ or test/
    if filename.endswith(".py"):
        if filename.startswith("test_") or filename.endswith("_test.py"):
            return True
        if any(seg.lower() in ("tests", "test") for seg in parts[:-1]):
            return True

    # JS/TS test files: *.test.(ts|tsx|js|jsx), *.spec.*, or under __tests__/
    if re.search(r"\.test\.(?:ts|tsx|js|jsx)$", filename, re.IGNORECASE):
        return True
    if re.search(r"\.spec\.[a-z0-9]+$", filename, re.IGNORECASE):
        return True
    return any(seg.lower() == "__tests__" for seg in parts[:-1])


# --- Python Test Analysis (stdlib ast) ---

def _dotted_name(node: ast.expr) -> str:
    """Resolve AST attribute/call chains to dotted names like 'pytest.mark.skip'."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    if isinstance(node, ast.Call):
        return _dotted_name(node.func)
    return ""


def _is_skip_decorator(node: ast.expr) -> bool:
    """Check if a decorator marks a test as skipped or xfailed."""
    name = _dotted_name(node)
    if name.startswith("pytest.mark.skip"):
        return True
    if name.startswith("pytest.mark.xfail"):
        return True
    if name.startswith("unittest.skip"):
        return True
    return name in ("skip", "skipif", "xfail")


def _has_skip_call(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Check if the function body calls pytest.skip, pytest.xfail, or self.skipTest."""
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            call_name = _dotted_name(node.func)
            if call_name in ("pytest.skip", "pytest.xfail", "self.skipTest", "skipTest"):
                return True
    return False


def _is_empty_body(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Check if function body has only pass, docstrings, or ellipsis."""
    for stmt in fn.body:
        if isinstance(stmt, ast.Pass):
            continue
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and (stmt.value.value is Ellipsis or isinstance(stmt.value.value, str))
        ):
            continue
        return False
    return True


def _has_raises_with(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Check if function has a 'with pytest.raises(...)' or 'with self.assertRaises(...)'."""
    for node in ast.walk(fn):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                ctx_name = _dotted_name(item.context_expr)
                if "raises" in ctx_name.lower():
                    return True
    return False


def _is_trivial_assert(node: ast.Assert | ast.Call, total_assertions: int) -> bool:
    """Evaluate whether an assertion node is trivially true or weak."""
    if isinstance(node, ast.Assert):
        test_expr = node.test
        # assert True
        if isinstance(test_expr, ast.Constant) and test_expr.value is True:
            return True
        # assert 1, assert "..."
        if isinstance(test_expr, ast.Constant) and bool(test_expr.value):
            return True
        # assert not False
        if (
            isinstance(test_expr, ast.UnaryOp)
            and isinstance(test_expr.op, ast.Not)
            and isinstance(test_expr.operand, ast.Constant)
            and test_expr.operand.value is False
        ):
            return True
        # assert x == x
        if (
            isinstance(test_expr, ast.Compare)
            and len(test_expr.ops) == 1
            and isinstance(test_expr.ops[0], ast.Eq)
            and len(test_expr.comparators) == 1
        ):
            left = test_expr.left
            right = test_expr.comparators[0]
            if isinstance(left, ast.Name) and isinstance(right, ast.Name) and left.id == right.id:
                return True
            if (
                isinstance(left, ast.Constant)
                and isinstance(right, ast.Constant)
                and left.value == right.value
            ):
                return True
        # assert x is not None (weak assertion when it is the ONLY assertion in the test)
        if (
            isinstance(test_expr, ast.Compare)
            and len(test_expr.ops) == 1
            and isinstance(test_expr.ops[0], ast.IsNot)
            and len(test_expr.comparators) == 1
            and isinstance(test_expr.comparators[0], ast.Constant)
            and test_expr.comparators[0].value is None
            and total_assertions == 1
        ):
            return True

    elif isinstance(node, ast.Call):
        call_name = _dotted_name(node.func)
        # assertTrue(True), self.assertTrue(True)
        if call_name in ("assertTrue", "self.assertTrue") and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and arg.value is True:
                return True
            if (
                isinstance(arg, ast.UnaryOp)
                and isinstance(arg.op, ast.Not)
                and isinstance(arg.operand, ast.Constant)
                and arg.operand.value is False
            ):
                return True
        # assertEqual(x, x), self.assertEqual(x, x)
        if call_name in ("assertEqual", "self.assertEqual") and len(node.args) >= 2:
            left = node.args[0]
            right = node.args[1]
            if isinstance(left, ast.Name) and isinstance(right, ast.Name) and left.id == right.id:
                return True
            if (
                isinstance(left, ast.Constant)
                and isinstance(right, ast.Constant)
                and left.value == right.value
            ):
                return True
        # assertIsNotNone(x) as ONLY assertion
        if (
            call_name in ("assertIsNotNone", "self.assertIsNotNone")
            and len(node.args) >= 1
            and total_assertions == 1
        ):
            return True

    return False


def _collect_assertions(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Assert | ast.Call]:
    """Collect all assert statements and assert* method calls in a function."""
    assertions: list[ast.Assert | ast.Call] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            assertions.append(node)
        elif isinstance(node, ast.Call):
            name = _dotted_name(node.func)
            if name.startswith("self.assert") or name.startswith("assert"):
                assertions.append(node)
    return assertions


def analyze_python_tests(source: str, path: str) -> TestFacts:
    """Analyze a Python test file using the stdlib ast module."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise ParseError(f"Failed to parse {path}: {exc}") from exc

    test_names: set[str] = set()
    skips: set[str] = set()
    trivial: set[str] = set()
    empty: set[str] = set()

    def process_test(
        qname: str,
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
        class_skipped: bool,
    ) -> None:
        test_names.add(qname)

        # Check skips
        fn_skipped = (
            class_skipped
            or any(_is_skip_decorator(d) for d in fn.decorator_list)
            or _has_skip_call(fn)
        )
        if fn_skipped:
            skips.add(qname)

        # Check empty bodies
        if _is_empty_body(fn):
            empty.add(qname)
            return

        assertions = _collect_assertions(fn)
        total_assertions = len(assertions)

        if total_assertions == 0:
            if not _has_raises_with(fn):
                empty.add(qname)
            return

        # Check trivial assertions
        all_trivial = all(_is_trivial_assert(a, total_assertions) for a in assertions)
        if all_trivial:
            trivial.add(qname)

    # 1. Module-level functions
    for item in tree.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
            process_test(item.name, item, class_skipped=False)

    # 2. Classes starting with Test
    for item in tree.body:
        if isinstance(item, ast.ClassDef) and item.name.startswith("Test"):
            cls_skipped = any(_is_skip_decorator(d) for d in item.decorator_list)
            for sub in item.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith("test_"):
                    qname = f"{item.name}.{sub.name}"
                    process_test(qname, sub, class_skipped=cls_skipped)

    return TestFacts(
        path=path,
        test_names=frozenset(test_names),
        skips=frozenset(skips),
        trivial=frozenset(trivial),
        empty=frozenset(empty),
    )


# --- JS/TS Test Analysis (Regex fallback & Tree-Sitter) ---

def _find_matching_brace(text: str, start_brace: int) -> int:
    """Find index of matching '}' starting from a '{' index."""
    depth = 0
    in_str: str | None = None
    i = start_brace
    n = len(text)
    while i < n:
        c = text[i]
        if in_str is not None:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == in_str:
                in_str = None
        else:
            if c in ('"', "'", "`"):
                in_str = c
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return n


JS_CALL_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:\b(describe\.skip|describe\.only|xdescribe|describe|"""
    r"""it\.skip|it\.only|it\.todo|test\.skip|test\.only|xit|xtest|it|test)\s*\(\s*["'` ]([^"'`]+)["'` ])""",
    re.MULTILINE,
)

EXPECT_CALL_RE: Final[re.Pattern[str]] = re.compile(
    r"""expect\s*\((.*?)\)\s*\.([a-zA-Z0-9_$]+)\s*\((.*?)\)"""
)


def _is_trivial_js_expect(left_arg: str, matcher: str, right_arg: str, total_expects: int) -> bool:
    """Evaluate whether a JS expect(...) assertion is trivially true or weak."""
    left = left_arg.strip()
    right = right_arg.strip()
    # expect(true).toBe(true)
    if left == "true" and matcher in ("toBe", "toEqual") and right == "true":
        return True
    # expect(1).toBe(1)
    if left == "1" and matcher in ("toBe", "toEqual") and right == "1":
        return True
    # expect(x).toBe(x)
    if left and right and left == right and matcher in ("toBe", "toEqual"):
        return True
    # expect(x).toBeDefined() as the only expectation
    return matcher == "toBeDefined" and total_expects == 1


def analyze_js_tests(
    source: str,
    path: str,
    parsers: Mapping[str, tree_sitter.Parser] | None,
) -> TestFacts:
    """Analyze a JS/TS test file using tree-sitter or regex fallback.

    Extracts test names by joining describe nesting with ' > '.
    Identifies skips (it.skip, it.todo, xit, xdescribe, test.skip, describe.skip, it.only, test.only),
    trivial expectations (toBe(true), toBe(1), toBe(x), toBeDefined()),
    and empty tests (no expect or empty callback body).
    """
    test_names: set[str] = set()
    skips: set[str] = set()
    trivial: set[str] = set()
    empty: set[str] = set()

    def parse_scope(text: str, prefix: list[str], parent_skipped: bool) -> None:
        pos = 0
        while pos < len(text):
            m = JS_CALL_RE.search(text, pos)
            if not m:
                break

            call_type = m.group(1)
            title = m.group(2)
            call_end = m.end()

            # Find opening brace for callback
            brace_idx = text.find("{", call_end)
            if brace_idx == -1 or brace_idx > call_end + 120:
                # Handle it.todo or headless callback
                if call_type in (
                    "it", "test", "it.skip", "it.only", "it.todo",
                    "test.skip", "test.only", "xit", "xtest",
                ):
                    qname = " > ".join([*prefix, title]) if prefix else title
                    test_names.add(qname)
                    skips.add(qname)
                    empty.add(qname)
                pos = call_end
                continue

            end_brace_idx = _find_matching_brace(text, brace_idx)
            block_body = text[brace_idx + 1 : end_brace_idx]

            if call_type.startswith("describe") or call_type == "xdescribe":
                is_desc_skip = (
                    parent_skipped
                    or call_type in ("describe.skip", "describe.only", "xdescribe")
                )
                parse_scope(block_body, [*prefix, title], is_desc_skip)
            else:
                qname = " > ".join([*prefix, title]) if prefix else title
                test_names.add(qname)

                is_test_skip = parent_skipped or call_type in (
                    "it.skip",
                    "it.only",
                    "it.todo",
                    "test.skip",
                    "test.only",
                    "xit",
                    "xtest",
                )
                if is_test_skip:
                    skips.add(qname)

                # Check empty
                clean_body = block_body.strip()
                if not clean_body or "expect(" not in clean_body:
                    empty.add(qname)
                else:
                    # Check trivial assertions
                    all_expects = EXPECT_CALL_RE.findall(clean_body)
                    if all_expects:
                        total_exp = len(all_expects)
                        all_triv = all(
                            _is_trivial_js_expect(exp[0], exp[1], exp[2], total_exp)
                            for exp in all_expects
                        )
                        if all_triv:
                            trivial.add(qname)

            pos = end_brace_idx + 1

    parse_scope(source, [], parent_skipped=False)

    return TestFacts(
        path=path,
        test_names=frozenset(test_names),
        skips=frozenset(skips),
        trivial=frozenset(trivial),
        empty=frozenset(empty),
    )


# --- Check Anti-Cheat ---

def _get_test_line(source: str, test_name: str, path: str) -> int | None:
    """Find line number of a test in source text."""
    # Look for last segment of qualified name
    func_name = test_name.split(".")[-1].split(" > ")[-1]
    pat = re.compile(rf"""(?:def\s+{re.escape(func_name)}|['"`]{re.escape(func_name)}['"`])""")
    for idx, line in enumerate(source.splitlines(), start=1):
        if pat.search(line):
            return idx
    return None


def check_anticheat(
    *,
    git: GitRepo,
    base: str,
    head: str,
    name_status: Sequence[tuple[str, str]],
    parsers: Mapping[str, tree_sitter.Parser] | None = None,
) -> list[Finding]:
    """Verify test suite integrity across commit range, failing on deleted, skipped, or gutted tests."""
    findings: list[Finding] = []

    # 1. Parse full diff status with renames from git
    diff_res = git.run("diff", "--name-status", "-z", base, head)
    raw = diff_res.stdout
    parts = [p for p in raw.split("\x00") if p]

    renames: dict[str, str] = {}
    deleted_paths: set[str] = set()
    changed_files: set[str] = set()

    i = 0
    while i < len(parts):
        status = parts[i]
        letter = status[0]
        if letter in ("R", "C") and i + 2 < len(parts):
            old_p = parts[i + 1].replace("\\", "/")
            new_p = parts[i + 2].replace("\\", "/")
            renames[old_p] = new_p
            changed_files.add(old_p)
            changed_files.add(new_p)
            i += 3
        elif i + 1 < len(parts):
            f_path = parts[i + 1].replace("\\", "/")
            if letter == "D":
                deleted_paths.add(f_path)
            changed_files.add(f_path)
            i += 2
        else:
            i += 1

    # Also include files from name_status parameter
    for item in name_status:
        if len(item) == 2:
            st, p = item
            norm_p = p.replace("\\", "/")
            if st.startswith("D"):
                deleted_paths.add(norm_p)
            changed_files.add(norm_p)

    # 2. Check (a): Deleted test files and renames to non-test paths
    test_files_removed_set: set[str] = set()

    for old_path, new_path in renames.items():
        if normalize_repo_path(old_path).startswith("tests/contract/"):
            continue
        if is_test_file(old_path) and not is_test_file(new_path):
            test_files_removed_set.add(old_path)
            msg = f"Test file '{old_path}' was renamed to non-test path '{new_path}'"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    rule_id="G0_TEST_FILE_REMOVED",
                    severity=Severity.CRITICAL,
                    file=old_path,
                    line=None,
                    message=msg,
                    evidence=f"renamed_to={new_path}",
                    fingerprint=make_fingerprint(GateId.G0, "G0_TEST_FILE_REMOVED", old_path, msg),
                )
            )

    for d_path in deleted_paths:
        if normalize_repo_path(d_path).startswith("tests/contract/"):
            continue
        if is_test_file(d_path) and d_path not in renames:
            test_files_removed_set.add(d_path)
            msg = f"Test file '{d_path}' was deleted"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    rule_id="G0_TEST_FILE_REMOVED",
                    severity=Severity.CRITICAL,
                    file=d_path,
                    line=None,
                    message=msg,
                    evidence="status=D",
                    fingerprint=make_fingerprint(GateId.G0, "G0_TEST_FILE_REMOVED", d_path, msg),
                )
            )

    # 3. Analyze all relevant test files at base and head
    base_facts_map: dict[str, TestFacts] = {}
    head_facts_map: dict[str, TestFacts] = {}
    head_sources: dict[str, str] = {}
    unparsable_files: set[str] = set()

    for path in changed_files:
        try:
            norm_path = normalize_repo_path(path)
        except Exception:
            norm_path = path.replace("\\", "/")

        if norm_path.startswith("tests/contract/"):
            continue

        if not is_test_file(norm_path):
            continue

        # Parse base
        base_src = git.show_file(base, norm_path)
        if base_src is not None:
            if norm_path.endswith(".py"):
                try:
                    base_facts_map[norm_path] = analyze_python_tests(base_src, norm_path)
                except Exception:
                    base_facts_map[norm_path] = TestFacts(
                        norm_path, frozenset(), frozenset(), frozenset(), frozenset()
                    )
            else:
                base_facts_map[norm_path] = analyze_js_tests(base_src, norm_path, parsers)

        # Parse head
        head_src = git.show_file(head, norm_path)
        if head_src is not None:
            head_sources[norm_path] = head_src
            if norm_path.endswith(".py"):
                try:
                    head_facts_map[norm_path] = analyze_python_tests(head_src, norm_path)
                except Exception as exc:
                    unparsable_files.add(norm_path)
                    msg = f"Test file '{norm_path}' could not be parsed: {exc}"
                    line_no = exc.lineno if hasattr(exc, "lineno") else None
                    findings.append(
                        Finding(
                            gate=GateId.G0,
                            rule_id="G0_TEST_UNPARSABLE",
                            severity=Severity.HIGH,
                            file=norm_path,
                            line=line_no,
                            message=msg,
                            evidence=str(exc),
                            fingerprint=make_fingerprint(GateId.G0, "G0_TEST_UNPARSABLE", norm_path, msg),
                        )
                    )
                    head_facts_map[norm_path] = TestFacts(
                        norm_path, frozenset(), frozenset(), frozenset(), frozenset()
                    )
            else:
                head_facts_map[norm_path] = analyze_js_tests(head_src, norm_path, parsers)

    # 4. Check (c): New skips, new trivial asserts, new empty bodies
    for f_path, head_facts in head_facts_map.items():
        base_facts = base_facts_map.get(
            f_path,
            TestFacts(f_path, frozenset(), frozenset(), frozenset(), frozenset()),
        )
        head_src = head_sources.get(f_path, "")

        # New skips: head.skips - base.skips
        new_skips = head_facts.skips - base_facts.skips
        for sk in sorted(new_skips):
            line_no = _get_test_line(head_src, sk, f_path)
            msg = f"Test '{sk}' in '{f_path}' was skipped"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    rule_id="G0_TEST_SKIP",
                    severity=Severity.CRITICAL,
                    file=f_path,
                    line=line_no,
                    message=msg,
                    evidence=f"test={sk}",
                    fingerprint=make_fingerprint(GateId.G0, "G0_TEST_SKIP", f_path, msg),
                )
            )

        # New trivial: head.trivial - base.trivial
        new_trivial = head_facts.trivial - base_facts.trivial
        for tr in sorted(new_trivial):
            line_no = _get_test_line(head_src, tr, f_path)
            msg = f"Test '{tr}' in '{f_path}' contains only trivial assertions"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    rule_id="G0_TEST_TRIVIAL_ASSERT",
                    severity=Severity.HIGH,
                    file=f_path,
                    line=line_no,
                    message=msg,
                    evidence=f"test={tr}",
                    fingerprint=make_fingerprint(GateId.G0, "G0_TEST_TRIVIAL_ASSERT", f_path, msg),
                )
            )

        # New empty: head.empty - base.empty
        new_empty = head_facts.empty - base_facts.empty
        for em in sorted(new_empty):
            line_no = _get_test_line(head_src, em, f_path)
            msg = f"Test '{em}' in '{f_path}' has an empty body or no assertions"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    rule_id="G0_TEST_EMPTY",
                    severity=Severity.HIGH,
                    file=f_path,
                    line=line_no,
                    message=msg,
                    evidence=f"test={em}",
                    fingerprint=make_fingerprint(GateId.G0, "G0_TEST_EMPTY", f_path, msg),
                )
            )

    # 5. Check (b): Vanished test names
    # Exclude files already flagged as removed or unparsable so we don't duplicate G0_TEST_COUNT_DECREASED
    base_names_to_check: set[str] = set()
    for f_path, b_facts in base_facts_map.items():
        if f_path in test_files_removed_set or f_path in unparsable_files:
            continue
        base_names_to_check.update(b_facts.test_names)

    all_head_names: set[str] = set()
    for head_facts in head_facts_map.values():
        all_head_names.update(head_facts.test_names)

    vanished = base_names_to_check - all_head_names
    if vanished:
        sample = sorted(vanished)[:5]
        evidence_str = ", ".join(sample)
        if len(sample) == 1:
            msg = f"{sample[0]} was deleted"
        else:
            msg = f"{sample[0]} was deleted ({len(vanished)} total vanished)"
        findings.append(
            Finding(
                gate=GateId.G0,
                rule_id="G0_TEST_COUNT_DECREASED",
                severity=Severity.CRITICAL,
                file=None,
                line=None,
                message=msg,
                evidence=evidence_str,
                fingerprint=make_fingerprint(GateId.G0, "G0_TEST_COUNT_DECREASED", None, msg),
            )
        )

    return findings
