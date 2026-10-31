"""Tests for Python AST skeletonizer."""

from __future__ import annotations

import ast

from app.codemap.skeleton import count_body_lines_removed, skeletonize_python

GOLDEN_25_LINE_SOURCE = '''\
"""Module docstring for golden test."""

from __future__ import annotations
import os

MAX_LIMIT: int = 100
DEFAULT_LABEL = "alpha"

class WidgetService:
    """Service widget manager."""

    port: int

    def __init__(self, port: int = 8080) -> None:
        self.port = port
        self._secret = "hidden"

    def execute(self) -> None:
        print(f"Widget on {self.port}")
        return None

def compute_total(a: int, b: int) -> int:
    """Compute sum total."""
    result = a + b
    return result
'''

EXPECTED_GOLDEN_SKELETON = '''\
"""Module docstring for golden test."""

MAX_LIMIT: int = 100
DEFAULT_LABEL = 'alpha'

class WidgetService:
    """Service widget manager."""

    port: int

    def __init__(self, port: int = 8080) -> None:
        ...

    def execute(self) -> None:
        ...

def compute_total(a: int, b: int) -> int:
    """Compute sum total."""
    ...
'''


_LONG_DOC = (
    "This is a very long docstring line designed specifically to test truncation "
    "when exceeding the maximum document characters limit for docstrings in the skeletonizer."
)

REALISTIC_SOURCE = f'''\
"""{_LONG_DOC}"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, Sequence
from dataclasses import dataclass

if TYPE_CHECKING:
    from sys import stdout

API_VERSION: Final[str] = "v2"
MAX_ITEMS: int = 50
LONG_CONST: str = (
    "this literal string is intentionally crafted to be way longer than sixty characters in length"
)
CACHE_MAP = {{"a": 1, "b": 2}}
COMPLEX_OBJECT = object()
_PRIVATE_CONST = 999

class Greeter(Protocol):
    """Greeter protocol definition."""

    def greet(self, name: str) -> str:
        ...

@dataclass
class Account:
    """User account details."""

    account_id: str
    balance: float
    _auth_hash: str = "sensitive"

    @property
    def is_active(self) -> bool:
        """Check active state."""
        return self.balance >= 0.0

    @staticmethod
    def create_guest() -> Account:
        return Account(account_id="guest", balance=0.0)

    def __repr__(self) -> str:
        return f"Account({{self.account_id}})"

    async def _internal_sync(self) -> None:
        pass

@app.get("/x")
async def fetch_records(
    query: str,
    filters: dict[str, list[int] | None] | None = None,
    options: dict[str, str] = {{"region": "us-east-1", "az": "us-east-1a", "extra": "setting_exceeding_40"}},
    *,
    timeout: float = 30.0,
) -> Sequence[str] | None:
    """Fetch matching records."""
    # SECRET_BODY_MARKER
    def nested_processor(val: str) -> str:
        # SECRET_BODY_MARKER in nested
        return val.strip()

    data = ["rec1", "rec2"]
    return [nested_processor(d) for d in data]

def _helper(code: int) -> bool:
    """Private helper function."""
    return code == 0
'''


def test_golden_25_line_module() -> None:
    """Test exact golden output for a 25-line module."""
    raw_lines = GOLDEN_25_LINE_SOURCE.strip().splitlines()
    assert len(raw_lines) == 25

    skeleton = skeletonize_python(GOLDEN_25_LINE_SOURCE)
    assert skeleton == EXPECTED_GOLDEN_SKELETON
    ast.parse(skeleton)


def test_realistic_module_features() -> None:
    """Verify all realistic module features are rendered accurately."""
    skeleton = skeletonize_python(REALISTIC_SOURCE, include_private=False, max_doc_chars=120)

    # 1. SECRET_BODY_MARKER must never appear anywhere in the skeleton
    assert "SECRET_BODY_MARKER" not in skeleton

    # 2. Module docstring truncated at 120 chars
    first_line = skeleton.splitlines()[0]
    assert first_line.startswith('"""')
    assert first_line.endswith('"""')
    inner_doc = first_line[3:-3]
    assert len(inner_doc) == 120

    # 3. Imports and if TYPE_CHECKING: are excluded
    assert "import" not in skeleton
    assert "TYPE_CHECKING" not in skeleton

    # 4. Module constants
    assert 'API_VERSION: Final[str] = "v2"' in skeleton or "API_VERSION: Final[str] = 'v2'" in skeleton
    assert "MAX_ITEMS: int = 50" in skeleton
    assert "LONG_CONST: str = ..." in skeleton
    assert "CACHE_MAP = {'a': 1, 'b': 2}" in skeleton
    assert "COMPLEX_OBJECT = ..." in skeleton
    assert "_PRIVATE_CONST" not in skeleton

    # 5. Protocol
    assert "class Greeter(Protocol):" in skeleton
    assert '"""Greeter protocol definition."""' in skeleton
    assert "def greet(self, name: str) -> str:" in skeleton

    # 6. Dataclass and annotations-only fields
    assert "@dataclass" in skeleton
    assert "class Account:" in skeleton
    assert "account_id: str" in skeleton
    assert "balance: float" in skeleton
    assert "_auth_hash" not in skeleton

    # 7. Decorators (@property, @staticmethod, @app.get("/x"))
    assert "@property" in skeleton
    assert "def is_active(self) -> bool:" in skeleton
    assert "@staticmethod" in skeleton
    assert "def create_guest() -> Account:" in skeleton
    assert "@app.get('/x')" in skeleton or '@app.get("/x")' in skeleton

    # 8. Dunder method kept even when include_private=False
    assert "def __repr__(self) -> str:" in skeleton

    # 9. Private method and private helper omitted when include_private=False
    assert "_internal_sync" not in skeleton
    assert "_helper" not in skeleton

    # 10. Nested function omitted
    assert "nested_processor" not in skeleton

    # 11. Async method and function
    assert "async def fetch_records(" in skeleton

    # 12. Short vs long default arguments
    # timeout: float = 30.0 is <= 40 chars -> kept
    assert "timeout: float = 30.0" in skeleton
    # options default dict > 40 chars -> replaced by ...
    assert "options: dict[str, str] = ..." in skeleton

    # 13. Generics and | unions
    assert "filters: dict[str, list[int] | None] | None = None" in skeleton
    assert "-> Sequence[str] | None:" in skeleton

    # 14. Skeleton parses as valid Python
    parsed = ast.parse(skeleton)
    assert parsed is not None


def test_include_private_toggle() -> None:
    """Verify include_private toggles _helper, private methods, and private attributes."""
    skeleton_no_priv = skeletonize_python(REALISTIC_SOURCE, include_private=False)
    assert "_helper" not in skeleton_no_priv
    assert "_internal_sync" not in skeleton_no_priv
    assert "_auth_hash" not in skeleton_no_priv
    assert "_PRIVATE_CONST" not in skeleton_no_priv

    skeleton_with_priv = skeletonize_python(REALISTIC_SOURCE, include_private=True)
    assert "def _helper(code: int) -> bool:" in skeleton_with_priv
    assert "async def _internal_sync(self) -> None:" in skeleton_with_priv
    assert "_auth_hash: str" in skeleton_with_priv
    assert "_PRIVATE_CONST = 999" in skeleton_with_priv
    ast.parse(skeleton_with_priv)


def test_deterministic_output() -> None:
    """Verify skeletonize_python is deterministic across multiple calls."""
    run1 = skeletonize_python(REALISTIC_SOURCE, include_private=True)
    run2 = skeletonize_python(REALISTIC_SOURCE, include_private=True)
    assert run1 == run2


def test_syntax_error_returns_marker() -> None:
    """Verify syntax error input returns the marker line."""
    result = skeletonize_python("def invalid_syntax(:")
    assert result == "# <unparsable source>"

    result2 = skeletonize_python("class (")
    assert result2 == "# <unparsable source>"


def test_token_reduction_synthetic_200_line_module() -> None:
    """Verify skeleton is at most 35% of source characters on a 200-line synthetic module."""
    lines: list[str] = ['"""Synthetic module with 200 lines of complex implementations."""', ""]
    for i in range(16):
        lines.append(f"def process_batch_{i}(batch_id: int, items: list[str]) -> dict[str, int]:")
        lines.append(f'    """Docstring for batch {i}."""')
        lines.append("    results: dict[str, int] = {}")
        lines.append("    for item in items:")
        lines.append("        multiplier = batch_id * 10 + len(item)")
        lines.append('        key = f"{item}_{multiplier}"')
        lines.append("        if multiplier > 50:")
        lines.append("            results[key] = multiplier * 2")
        lines.append("        else:")
        lines.append("            results[key] = multiplier")
        lines.append("    # SECRET_BODY_MARKER in synthetic")
        lines.append("    final_score = sum(results.values())")
        lines.append('    results["__total__"] = final_score')
        lines.append("    return results")
        lines.append("")

    source = "\n".join(lines)
    assert len(source.splitlines()) >= 200

    skeleton = skeletonize_python(source)
    assert "SECRET_BODY_MARKER" not in skeleton
    ast.parse(skeleton)

    ratio = len(skeleton) / len(source)
    assert ratio <= 0.35, f"Skeleton ratio {ratio:.2%} exceeded 35%"


def test_count_body_lines_removed() -> None:
    """Test line count difference calculation and floor 0."""
    source = "def foo():\n    a = 1\n    b = 2\n    return a + b\n"
    skeleton = skeletonize_python(source)
    removed = count_body_lines_removed(source, skeleton)
    assert removed == 2

    # Floor at 0 when skeleton lines >= source lines
    assert count_body_lines_removed("x = 1", "x = 1\ny = 2\nz = 3") == 0
    assert count_body_lines_removed("", "x = 1") == 0


def test_parameter_variations_and_unannotated_assign() -> None:
    """Test posonly args, annotated vararg/kwarg, and unvalued AnnAssign."""
    src = '''\
\"\"\"Module for param tests.\"\"\"

FLAG: bool
NEGATIVE_NUM = -42
TUPLE_LITERAL = (1, 2)
SET_LITERAL = {3, 4}
LIST_LITERAL = ["hello", "world"]

def complex_params(
    pos_only: int,
    /,
    standard: str = "ok",
    *varargs: int,
    kw_only: bool = True,
    **extra_kwargs: str,
) -> None:
    pass
'''
    skel = skeletonize_python(src)
    assert "FLAG: bool" in skel
    assert "NEGATIVE_NUM = -42" in skel
    assert "TUPLE_LITERAL = (1, 2)" in skel
    assert "SET_LITERAL = {3, 4}" in skel
    assert "LIST_LITERAL = ['hello', 'world']" in skel
    expected_sig = (
        "def complex_params("
        "pos_only: int, /, standard: str = 'ok', *varargs: int, kw_only: bool = True, **extra_kwargs: str"
        ") -> None:"
    )
    assert expected_sig in skel
    ast.parse(skel)


def test_edge_cases_empty_and_class_without_methods() -> None:
    """Test empty source, source with only docstring, and empty class."""
    assert skeletonize_python("") == ""
    assert skeletonize_python("   \n\n  ") == ""
    assert skeletonize_python("import os\nfrom sys import path\n") == ""

    # Class with only pass
    skel_empty = skeletonize_python("class Empty:\n    pass\n")
    assert skel_empty.strip() == "class Empty:\n    ..."
    ast.parse(skel_empty)

    # Class with only docstring
    skel_doc = skeletonize_python('class EmptyDoc:\n    """Doc only."""\n    pass\n')
    assert 'class EmptyDoc:' in skel_doc
    assert '"""Doc only."""' in skel_doc
    assert '...' in skel_doc
    ast.parse(skel_doc)
