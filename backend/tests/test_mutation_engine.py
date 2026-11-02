"""Tests for AST Mutation Engine (pipeline/mutation.py)."""

from __future__ import annotations

import ast
from pathlib import Path

from app.codemap.blast_radius import Hunk
from app.pipeline.mutation import (
    OPERATORS,
    changed_lines_from_hunks,
    eligible_for_mutation,
    generate_mutants,
    mutation_score,
)

# --- 1. Operator Tests ---


def test_operator_compare_flip() -> None:
    """Verifies that compare_flip correctly flips comparison operators."""
    source = """\
def cmp_test(a, b):
    x = a < b
    y = a <= b
    z = a > b
    w = a >= b
    eq = a == b
    neq = a != b
    i = a is b
    inot = a is not b
    return 1
"""
    mutants = generate_mutants(
        source,
        "sample.py",
        range(1, 12),
        operators=["compare_flip"],
    )
    assert len(mutants) == 8
    sources = [m.mutated_source for m in mutants]
    assert any("a <= b" in s for s in sources)  # < -> <=
    assert any("a < b" in s for s in sources)  # <= -> <
    assert any("a >= b" in s for s in sources)  # > -> >=
    assert any("a > b" in s for s in sources)  # >= -> >
    assert any("a != b" in s for s in sources)  # == -> !=
    assert any("a == b" in s for s in sources)  # != -> ==
    assert any("a is not b" in s for s in sources)  # is -> is not
    assert any("a is b" in s for s in sources)  # is not -> is


def test_operator_compare_flip_chained() -> None:
    """Chained comparisons generate distinct mutants for each operator."""
    source = "def f(x):\n    return 1 < x < 10\n"
    mutants = generate_mutants(source, "sample.py", [2], operators=["compare_flip"])
    assert len(mutants) == 2
    assert mutants[0].mutant_id != mutants[1].mutant_id
    assert any("1 <= x < 10" in m.mutated_source for m in mutants)
    assert any("1 < x <= 10" in m.mutated_source for m in mutants)


def test_operator_bool_negate() -> None:
    """Verifies that bool_negate toggles True and False."""
    source = """\
def f():
    a = True
    b = False
    return a
"""
    mutants = generate_mutants(source, "sample.py", [2, 3], operators=["bool_negate"])
    assert len(mutants) == 2
    sources = [m.mutated_source for m in mutants]
    assert any("a = False" in s for s in sources)
    assert any("b = True" in s for s in sources)


def test_operator_bool_op_swap() -> None:
    """Verifies that bool_op_swap toggles and / or."""
    source = """\
def f(a, b):
    x = a and b
    y = a or b
    return x
"""
    mutants = generate_mutants(source, "sample.py", [2, 3], operators=["bool_op_swap"])
    assert len(mutants) == 2
    sources = [m.mutated_source for m in mutants]
    assert any("a or b" in s for s in sources)
    assert any("a and b" in s for s in sources)


def test_operator_const_change() -> None:
    """Verifies const_change for int, float, non-empty str, skipping None, empty str, and bool."""
    source = """\
def f():
    a = 42
    b = 3.14
    c = "hello"
    d = ""
    e = None
    g = True
    return a
"""
    mutants = generate_mutants(source, "sample.py", range(1, 10), operators=["const_change"])
    sources = [m.mutated_source for m in mutants]
    # 42 -> 43
    assert any("a = 43" in s for s in sources)
    # 3.14 -> 4.14
    assert any("b = 4.14" in s for s in sources)
    # "hello" -> "XXhello"
    assert any('c = "XXhello"' in s or "c = 'XXhello'" in s for s in sources)
    # No mutants for empty str, None, or bool
    assert not any('d = "XX"' in s or "d = 'XX'" in s for s in sources)
    assert not any("e = " in s and "None" not in s for s in sources)
    assert not any("g = 2" in s for s in sources)
    assert len(mutants) == 3


def test_operator_arith_swap() -> None:
    """Verifies arith_swap (+, -, *, /, //) and skipping + with str literals."""
    source = """\
def f(a, b):
    v1 = a + b
    v2 = a - b
    v3 = a * b
    v4 = a / b
    v5 = a // b
    s1 = "hello" + a
    s2 = b + "world"
    s3 = "foo" + "bar"
    return v1
"""
    mutants = generate_mutants(source, "sample.py", range(1, 12), operators=["arith_swap"])
    sources = [m.mutated_source for m in mutants]
    assert any("a - b" in s for s in sources)  # + -> -
    assert any("a + b" in s for s in sources)  # - -> +
    assert any("a / b" in s for s in sources)  # * -> /
    assert any("a * b" in s for s in sources)  # / -> *
    assert any("a * b" in s for s in sources)  # // -> *
    # Ensure str concatenation + is not swapped to -
    assert not any('"hello" - a' in s or "'hello' - a" in s for s in sources)
    assert not any('b - "world"' in s or "b - 'world'" in s for s in sources)
    assert not any('"foo" - "bar"' in s or "'foo' - 'bar'" in s for s in sources)
    assert len(mutants) == 5


def test_operator_return_none() -> None:
    """Verifies return_none replaces returned expression with None, skipping bare return and return None."""
    source = """\
def f(x):
    if x > 0:
        return x + 1
    if x < 0:
        return None
    return
"""
    mutants = generate_mutants(source, "sample.py", range(1, 10), operators=["return_none"])
    assert len(mutants) == 1
    assert "return None" in mutants[0].mutated_source


def test_operator_if_false() -> None:
    """Verifies if_false replaces if condition with False, skipping if False."""
    source = """\
def f(x):
    if x > 10:
        return 1
    if False:
        return 2
    return 0
"""
    mutants = generate_mutants(source, "sample.py", range(1, 10), operators=["if_false"])
    assert len(mutants) == 1
    assert "if False:" in mutants[0].mutated_source
    assert mutants[0].line == 2


def test_operator_call_remove() -> None:
    """Verifies call_remove replaces expression-statement calls with pass, leaving assignments intact."""
    source = """\
def f(x):
    logger.info("start")
    y = compute(x)
    return y
"""
    mutants = generate_mutants(source, "sample.py", range(1, 6), operators=["call_remove"])
    assert len(mutants) == 1
    assert "pass" in mutants[0].mutated_source
    assert "compute(x)" in mutants[0].mutated_source


def test_operator_in_flip() -> None:
    """Verifies in_flip swaps in and not in."""
    source = """\
def f(x, y):
    a = x in y
    b = x not in y
    return a
"""
    mutants = generate_mutants(source, "sample.py", range(1, 5), operators=["in_flip"])
    assert len(mutants) == 2
    sources = [m.mutated_source for m in mutants]
    assert any("x not in y" in s for s in sources)
    assert any("x in y" in s for s in sources)


# --- 2. Changed Lines & Exclusions Tests ---


def test_changed_lines_filter() -> None:
    """Only lines specified in changed_lines are mutated."""
    source = """\
def calc(a, b):
    x = a + b
    y = a * b
    return x
"""
    # Only line 3 (y = a * b) changed
    mutants = generate_mutants(source, "sample.py", [3], operators=["arith_swap"])
    assert len(mutants) == 1
    assert mutants[0].line == 3
    assert "a / b" in mutants[0].mutated_source
    assert "a - b" not in mutants[0].mutated_source


def test_exclusions_comprehensive() -> None:
    """Verifies exclusions: docstrings, type annotations, __all__, decorators, TYPE_CHECKING, test_*."""
    source = '''\
"""Module docstring."""
from typing import TYPE_CHECKING

__all__ = ["my_func", "CONSTANT"]
CONSTANT = 100

if TYPE_CHECKING:
    from app.types import CustomType
    TYPE_CONST = "type_val"

@custom_decorator(200)
def my_func(arg: int = 1) -> str:
    """Function docstring."""
    local_val: int = 2
    return "result"

def test_ignored():
    dummy = 999
    assert my_func(1) == "result"
'''
    mutants = generate_mutants(source, "sample.py", range(1, 30))
    sources = [m.mutated_source for m in mutants]

    # No docstrings mutated
    assert not any("XXModule docstring." in s for s in sources)
    assert not any("XXFunction docstring." in s for s in sources)

    # __all__ not mutated
    assert not any('__all__ = ["XX' in s or "__all__ = ['XX" in s for s in sources)

    # Decorator constant 200 not mutated
    assert not any("201" in s for s in sources)

    # TYPE_CHECKING block not mutated
    assert not any("XXtype_val" in s for s in sources)

    # test_* function not mutated
    assert not any("1000" in s for s in sources)

    # But runtime defaults and bodies ARE mutated:
    # arg default = 1 -> 2
    assert any("arg: int=2" in s or "arg: int = 2" in s for s in sources)
    # local_val = 2 -> 3
    assert any("local_val: int = 3" in s for s in sources)
    # CONSTANT = 100 -> 101
    assert any("CONSTANT = 101" in s for s in sources)
    # return "result" -> return "XXresult"
    assert any("XXresult" in s for s in sources)


# --- 3. Determinism & Round-Robin Fairness ---


def test_mutant_determinism() -> None:
    """Identical runs produce identical mutants and mutant_ids."""
    source = """\
def f(x, y):
    if x > 0:
        return x + y
    return 0
"""
    run1 = generate_mutants(source, "mod.py", range(1, 6))
    run2 = generate_mutants(source, "mod.py", range(1, 6))

    assert len(run1) == len(run2)
    for m1, m2 in zip(run1, run2, strict=True):
        assert m1.mutant_id == m2.mutant_id
        assert m1.line == m2.line
        assert m1.operator == m2.operator
        assert m1.description == m2.description
        assert m1.mutated_source == m2.mutated_source


def test_round_robin_fairness_prevents_starvation() -> None:
    """Round-robin operator selection ensures smaller operators are not starved by arith_swap."""
    # Create 100 arith_swap opportunities and 3 compare_flip opportunities
    lines = ["def big_func():", "    total = 0"]
    lines.extend(f"    total = total + {i}" for i in range(100))
    lines.append("    c1 = total == 100")
    lines.append("    c2 = total < 200")
    lines.append("    c3 = total > 300")
    lines.append("    return total")
    source = "\n".join(lines) + "\n"

    # Select at most 40 mutants
    mutants = generate_mutants(source, "big.py", range(1, len(lines) + 2), max_per_file=40)
    assert len(mutants) == 40

    compare_mutants = [m for m in mutants if m.operator == "compare_flip"]
    arith_mutants = [m for m in mutants if m.operator == "arith_swap"]

    # All 3 compare_flip mutants must be included!
    assert len(compare_mutants) == 3
    # Remaining 37 are distributed across arith_swap / other available operators
    assert len(arith_mutants) > 0
    assert len(compare_mutants) + len(arith_mutants) <= 40


def test_mutated_source_valid_ast_parse() -> None:
    """Every generated mutant produces valid Python code parseable by ast.parse."""
    source = """\
def complex_fn(a, b, c):
    if a > 0 and b < 10:
        x = a + b * c // 2
        print("debug:", x)
        return x
    elif c in [1, 2, 3]:
        return None
    return 0
"""
    mutants = generate_mutants(source, "complex.py", range(1, 15), max_per_file=50)
    assert len(mutants) > 0
    for m in mutants:
        parsed = ast.parse(m.mutated_source)
        assert isinstance(parsed, ast.Module)


# --- 4. eligible_for_mutation Matrix ---


def test_eligible_for_mutation_matrix(tmp_path: Path) -> None:
    """Comprehensive test matrix for eligible_for_mutation."""
    protected = ["core/security/*", "config/**"]

    # Non-Python files
    assert not eligible_for_mutation("app/script.js", protected)
    assert not eligible_for_mutation("docs/README.md", protected)
    assert not eligible_for_mutation("data.json", protected)

    # Test files
    assert not eligible_for_mutation("tests/test_unit.py", protected)
    assert not eligible_for_mutation("app/foo_test.py", protected)
    assert not eligible_for_mutation("app/test_foo.py", protected)
    assert not eligible_for_mutation("backend/tests/core.py", protected)

    # Protected paths
    assert not eligible_for_mutation("core/security/keys.py", protected)
    assert not eligible_for_mutation("config/settings.py", protected)

    # Migrations
    assert not eligible_for_mutation("migrations/0001_initial.py", protected)
    assert not eligible_for_mutation("backend/app/migrations/env.py", protected)

    # __init__.py non-existent
    assert not eligible_for_mutation("nonexistent/__init__.py", protected)

    # __init__.py empty
    empty_init = tmp_path / "empty_pkg" / "__init__.py"
    empty_init.parent.mkdir(parents=True, exist_ok=True)
    empty_init.write_text("", encoding="utf-8")
    assert not eligible_for_mutation(str(empty_init), protected)

    # __init__.py docstring only
    doc_init = tmp_path / "doc_pkg" / "__init__.py"
    doc_init.parent.mkdir(parents=True, exist_ok=True)
    doc_init.write_text('"""Package initialization."""\n', encoding="utf-8")
    assert not eligible_for_mutation(str(doc_init), protected)

    # __init__.py pass only
    pass_init = tmp_path / "pass_pkg" / "__init__.py"
    pass_init.parent.mkdir(parents=True, exist_ok=True)
    pass_init.write_text("pass\n", encoding="utf-8")
    assert not eligible_for_mutation(str(pass_init), protected)

    # __init__.py with actual code
    code_init = tmp_path / "code_pkg" / "__init__.py"
    code_init.parent.mkdir(parents=True, exist_ok=True)
    code_init.write_text('__version__ = "1.0.0"\nfrom .api import router\n', encoding="utf-8")
    assert eligible_for_mutation(str(code_init), protected)

    # Normal python module
    assert eligible_for_mutation("app/services/calculator.py", protected)
    assert eligible_for_mutation("backend/app/pipeline/verifier.py", protected)


# --- 5. changed_lines_from_hunks & mutation_score ---


def test_changed_lines_from_hunks() -> None:
    """Collects line numbers across new-side hunk ranges with path normalization."""
    hunks = [
        Hunk(file="app/main.py", start=10, end=12),
        Hunk(file="app\\main.py", start=20, end=20),
        Hunk(file="app/other.py", start=1, end=5),
        Hunk(file="app/main.py", start=50, end=45),  # Inverted hunk (deletion only)
    ]
    lines = changed_lines_from_hunks(hunks, "app/main.py")
    assert lines == {10, 11, 12, 20}

    lines_other = changed_lines_from_hunks(hunks, "app/other.py")
    assert lines_other == {1, 2, 3, 4, 5}

    lines_none = changed_lines_from_hunks(hunks, "app/missing.py")
    assert lines_none == set()


def test_mutation_score_calculations() -> None:
    """Verifies mutation_score formula and total=0 edge case."""
    # 0 total -> 1.0
    assert mutation_score(0, 0, 0) == 1.0

    # (8 + 0) / 10 = 0.8
    assert mutation_score(8, 2, 0) == 0.8

    # (5 + 5) / 10 = 1.0
    assert mutation_score(5, 0, 5) == 1.0

    # (0 + 0) / 10 = 0.0
    assert mutation_score(0, 10, 0) == 0.0

    # (7 + 1) / 10 = 0.8
    assert mutation_score(7, 2, 1) == 0.8


# --- 6. Edge Cases & Syntax Errors ---


def test_syntax_error_returns_empty() -> None:
    """Invalid python source returns empty list without raising."""
    bad_source = "def broken(:::\n    invalid_syntax = [[("
    assert generate_mutants(bad_source, "bad.py", [1, 2]) == []


def test_empty_source_and_inputs() -> None:
    """Empty source, empty changed lines, or max_per_file <= 0 returns empty list."""
    assert generate_mutants("", "empty.py", [1]) == []
    assert generate_mutants("x = 1\n", "sample.py", []) == []
    assert generate_mutants("x = 1\n", "sample.py", [1], max_per_file=0) == []
    assert generate_mutants("x = 1\n", "sample.py", [1], max_per_file=-5) == []


def test_operators_tuple_completeness() -> None:
    """OPERATORS contains all 9 required operator names in exact order."""
    expected = (
        "compare_flip",
        "bool_negate",
        "bool_op_swap",
        "const_change",
        "arith_swap",
        "return_none",
        "if_false",
        "call_remove",
        "in_flip",
    )
    assert expected == OPERATORS
