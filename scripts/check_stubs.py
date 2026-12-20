"""Deterministic placeholder detector (anti-lazy guard). Usage: python scripts/check_stubs.py [paths...]"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import sys
import tokenize
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git", ".venv", ".venv-spikes", "venv", "node_modules", "__pycache__", ".mypy_cache",
        ".pytest_cache", ".ruff_cache", "graphify-out", ".gladron", "dist", "dist.staging",
        "dist.prev", "webview_profile", "build", "fixtures", "out", "reference", "target", ".devbrain",
    }
)
SKIP_REL_PATHS: tuple[tuple[str, ...], ...] = (
    (".gladron_brain", "webview_profile"),
    ("frontend", "dist.staging"),
)
SUFFIX_LANG: dict[str, str] = {
    ".py": "python", ".ts": "clike", ".tsx": "clike", ".js": "clike", ".jsx": "clike", ".ps1": "hash",
}
MARKER_RE = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")
PHRASE_RE = re.compile(
    r"(implement\s+(this|me|later|here)|not\s+(yet\s+)?implemented|your\s+(code|logic)\s+here"
    r"|rest\s+of\s+the\s+(code|implementation)|\bplaceholder\b|\bstub(bed)?\b)",
    re.IGNORECASE,
)
PRAGMA_RE = re.compile(r"stubcheck:\s*allow\((?P<reason>[^)]{10,})\)")
CLIKE_TOKEN_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`|(?P<comment>//[^\n]*|/\*.*?\*/)',
    re.DOTALL,
)
HASH_COMMENT_RE = re.compile(r"#[^\n]*")


@dataclass(frozen=True, slots=True)
class Violation:
    path: str
    line: int
    rule: str
    message: str


def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _base_names(node: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for base in node.bases:
        target = base.value if isinstance(base, ast.Subscript) else base
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _is_docstring(statement: ast.stmt) -> bool:
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    )


def _raises_not_implemented(statement: ast.Raise) -> bool:
    exception = statement.exc
    if isinstance(exception, ast.Call):
        exception = exception.func
    return isinstance(exception, ast.Name) and exception.id == "NotImplementedError"


def _is_stub_body(body: Sequence[ast.stmt]) -> bool:
    statements = list(body)
    if statements and _is_docstring(statements[0]):
        statements = statements[1:]
    if not statements:
        return True
    if len(statements) != 1:
        return False
    only = statements[0]
    if isinstance(only, ast.Pass):
        return True
    if isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant) and only.value.value is Ellipsis:
        return True
    return isinstance(only, ast.Raise) and _raises_not_implemented(only)


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: str, lines: Sequence[str]) -> None:
        self.path = path
        self.lines = lines
        self.exempt_class_stack: list[bool] = []
        self.violations: list[Violation] = []

    def _allowed(self, lineno: int) -> bool:
        index = lineno - 1
        return 0 <= index < len(self.lines) and PRAGMA_RE.search(self.lines[index]) is not None

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.exempt_class_stack.append(bool(_base_names(node) & {"Protocol", "ABC"}))
        self.generic_visit(node)
        self.exempt_class_stack.pop()

    def _check_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        in_exempt_class = bool(self.exempt_class_stack) and self.exempt_class_stack[-1]
        exempt = in_exempt_class or bool(_decorator_names(node) & {"abstractmethod", "overload"})
        if not exempt and _is_stub_body(node.body) and not self._allowed(node.lineno):
            self.violations.append(
                Violation(self.path, node.lineno, "STUB_BODY", f"function '{node.name}' has an empty or placeholder body")
            )
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._check_function(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if len(node.body) == 1 and isinstance(node.body[0], ast.Pass) and not self._allowed(node.lineno):
            self.violations.append(
                Violation(self.path, node.lineno, "SILENT_EXCEPT", "exception handler silently swallows the error")
            )
        self.generic_visit(node)


def _python_comments(source: str) -> Iterator[tuple[int, str]]:
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string


def _comment_violations(comments: Iterable[tuple[int, str]], path: str) -> list[Violation]:
    found: list[Violation] = []
    for line, text in comments:
        if PRAGMA_RE.search(text):
            continue
        if MARKER_RE.search(text):
            found.append(Violation(path, line, "MARKER", "TODO/FIXME-style marker in a comment"))
        elif PHRASE_RE.search(text):
            found.append(Violation(path, line, "PHRASE", "placeholder phrase in a comment"))
    return found


def scan_python_source(source: str, path: str) -> list[Violation]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [Violation(path, exc.lineno or 1, "SYNTAX", f"cannot parse: {exc.msg}")]
    visitor = _Visitor(path, source.splitlines())
    visitor.visit(tree)
    violations = list(visitor.violations)
    try:
        violations.extend(_comment_violations(_python_comments(source), path))
    except (tokenize.TokenError, IndentationError) as exc:
        violations.append(Violation(path, 1, "SYNTAX", f"cannot tokenize: {exc}"))
    return sorted(violations, key=lambda violation: (violation.line, violation.rule))


def scan_text_source(source: str, path: str, language: str) -> list[Violation]:
    if language == "clike":
        comments = [
            (source.count("\n", 0, match.start()) + 1, match.group("comment"))
            for match in CLIKE_TOKEN_RE.finditer(source)
            if match.group("comment") is not None
        ]
    else:
        comments = [(source.count("\n", 0, match.start()) + 1, match.group(0)) for match in HASH_COMMENT_RE.finditer(source)]
    return _comment_violations(comments, path)


def _is_skipped_dir(path: Path) -> bool:
    if path.name in SKIP_DIR_NAMES:
        return True
    lowered = tuple(part.lower() for part in path.parts)
    return any(len(lowered) >= len(rel) and lowered[-len(rel) :] == rel for rel in SKIP_REL_PATHS)


def iter_files(root: Path) -> Iterator[Path]:
    if root.is_file():
        if root.suffix in SUFFIX_LANG:
            yield root
        return
    for current, directories, files in os.walk(root):
        current_path = Path(current)
        directories[:] = sorted(
            name for name in directories if not _is_skipped_dir(current_path / name)
        )
        for name in sorted(files):
            candidate = current_path / name
            if candidate.suffix in SUFFIX_LANG:
                yield candidate


def scan_paths(paths: Sequence[Path]) -> list[Violation]:
    violations: list[Violation] = []
    for root in paths:
        for file in iter_files(root):
            source = file.read_text(encoding="utf-8", errors="replace")
            language = SUFFIX_LANG[file.suffix]
            display = file.as_posix()
            if language == "python":
                violations.extend(scan_python_source(source, display))
            else:
                violations.extend(scan_text_source(source, display, language))
    return violations


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail on placeholders, empty bodies and silent excepts.")
    parser.add_argument("paths", nargs="*", default=["."])
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    violations = scan_paths([Path(raw) for raw in args.paths])
    if args.as_json:
        print(json.dumps([asdict(violation) for violation in violations], indent=2))
    else:
        for violation in violations:
            print(f"{violation.path}:{violation.line}: {violation.rule}: {violation.message}")
    status_stream = sys.stderr if args.as_json else sys.stdout
    if violations:
        print(f"STUBCHECK FAILED: {len(violations)} violation(s)", file=status_stream)
        return 1
    print("STUBCHECK OK", file=status_stream)
    return 0


if __name__ == "__main__":
    sys.exit(main())
