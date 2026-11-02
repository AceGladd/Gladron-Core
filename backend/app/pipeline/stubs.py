"""Stub, placeholder, silent except, and anti-lazy detector for product verification."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Final

from app.core.enums import GateId, Severity
from app.core.types import Finding, make_fingerprint

__all__ = [
    "scan_source_for_stubs",
    "stub_check_files",
]

MARKER_RE: Final[re.Pattern[str]] = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")
PHRASE_RE: Final[re.Pattern[str]] = re.compile(
    r"(implement\s+(this|me|later|here)|not\s+(yet\s+)?implemented|your\s+(code|logic)\s+here"
    r"|rest\s+of\s+the\s+(code|implementation)|\bplaceholder\b|\bstub(bed)?\b)",
    re.IGNORECASE,
)
PRAGMA_RE: Final[re.Pattern[str]] = re.compile(r"stubcheck:\s*allow\((?P<reason>[^)]{10,})\)")
CLIKE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`|(?P<comment>//[^\n]*|/\*.*?\*/)',
    re.DOTALL,
)
HASH_COMMENT_RE: Final[re.Pattern[str]] = re.compile(r"#[^\n]*")

JS_THROW_NOT_IMPLEMENTED_RE: Final[re.Pattern[str]] = re.compile(
    r"""throw\s+new\s+(?:\w+\.)?Error\s*\(\s*["'`](?:[^"'`]*?\b(?:not\s+(?:yet\s+)?implemented|todo|placeholder|stub)\b[^"'`]*?)["'`]\s*\)""",
    re.IGNORECASE,
)
JS_EXPORT_EMPTY_FN_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?m)^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function(?:\s+[A-Za-z0-9_$]+)?\s*\([^)]*\)\s*(?::\s*[^{]+)?|\b(?:const|let|var)\s+[A-Za-z0-9_$]+\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z0-9_$]+)\s*(?::\s*[^=]+)?\s*=>|\b(?:const|let|var)\s+[A-Za-z0-9_$]+\s*=\s*(?:async\s*)?function(?:\s+[A-Za-z0-9_$]+)?\s*\([^)]*\)\s*(?::\s*[^{]+)?)\s*\{\s*(?://[^\n]*\n|/\*.*?\*/\s*)*\}"""
)

SUFFIX_LANG: Final[dict[str, str]] = {
    ".py": "python",
    ".ts": "clike",
    ".tsx": "clike",
    ".js": "clike",
    ".jsx": "clike",
    ".mjs": "clike",
    ".cjs": "clike",
    ".ps1": "hash",
}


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


class _PythonStubVisitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.exempt_class_stack: list[bool] = []
        self.findings: list[Finding] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.exempt_class_stack.append(bool(_base_names(node) & {"Protocol", "ABC"}))
        self.generic_visit(node)
        self.exempt_class_stack.pop()

    def _check_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        in_exempt_class = bool(self.exempt_class_stack) and self.exempt_class_stack[-1]
        exempt = in_exempt_class or bool(_decorator_names(node) & {"abstractmethod", "overload"})
        if not exempt and _is_stub_body(node.body):
            msg = f"function '{node.name}' has an empty or placeholder body"
            self.findings.append(
                Finding(
                    gate=GateId.G0,
                    severity=Severity.HIGH,
                    rule_id="G0_STUB_BODY",
                    file=self.path,
                    line=node.lineno,
                    message=msg,
                    evidence=node.name,
                    fingerprint=make_fingerprint(GateId.G0, "G0_STUB_BODY", self.path, msg),
                )
            )
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._check_function(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
            msg = "exception handler silently swallows the error"
            self.findings.append(
                Finding(
                    gate=GateId.G0,
                    severity=Severity.HIGH,
                    rule_id="G0_SILENT_EXCEPT",
                    file=self.path,
                    line=node.lineno,
                    message=msg,
                    evidence="except: pass",
                    fingerprint=make_fingerprint(GateId.G0, "G0_SILENT_EXCEPT", self.path, msg),
                )
            )
        self.generic_visit(node)


def _python_comments(source: str) -> Iterator[tuple[int, str]]:
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string


def _scan_python(source: str, path: str) -> list[Finding]:
    findings: list[Finding] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        msg = f"cannot parse: {exc.msg}"
        return [
            Finding(
                gate=GateId.G0,
                severity=Severity.HIGH,
                rule_id="G0_SYNTAX",
                file=path,
                line=exc.lineno or 1,
                message=msg,
                evidence=str(exc),
                fingerprint=make_fingerprint(GateId.G0, "G0_SYNTAX", path, msg),
            )
        ]

    visitor = _PythonStubVisitor(path)
    visitor.visit(tree)
    findings.extend(visitor.findings)

    try:
        for line, text in _python_comments(source):
            if PRAGMA_RE.search(text):
                msg = f"stubcheck pragma used: '{text.strip()}'"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.MEDIUM,
                        rule_id="G0_STUB_PRAGMA_USED",
                        file=path,
                        line=line,
                        message=msg,
                        evidence=text.strip(),
                        fingerprint=make_fingerprint(GateId.G0, "G0_STUB_PRAGMA_USED", path, msg),
                    )
                )
            if MARKER_RE.search(text):
                msg = "TODO/FIXME-style marker in a comment"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.HIGH,
                        rule_id="G0_STUB_MARKER",
                        file=path,
                        line=line,
                        message=msg,
                        evidence=text.strip(),
                        fingerprint=make_fingerprint(GateId.G0, "G0_STUB_MARKER", path, msg),
                    )
                )
            elif PHRASE_RE.search(text):
                msg = "placeholder phrase in a comment"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.HIGH,
                        rule_id="G0_STUB_PHRASE",
                        file=path,
                        line=line,
                        message=msg,
                        evidence=text.strip(),
                        fingerprint=make_fingerprint(GateId.G0, "G0_STUB_PHRASE", path, msg),
                    )
                )
    except (tokenize.TokenError, IndentationError) as exc:
        msg = f"cannot tokenize: {exc}"
        findings.append(
            Finding(
                gate=GateId.G0,
                severity=Severity.HIGH,
                rule_id="G0_SYNTAX",
                file=path,
                line=1,
                message=msg,
                evidence=str(exc),
                fingerprint=make_fingerprint(GateId.G0, "G0_SYNTAX", path, msg),
            )
        )

    return sorted(findings, key=lambda f: (f.line if f.line is not None else 0, f.rule_id))


def _scan_clike(source: str, path: str) -> list[Finding]:
    findings: list[Finding] = []

    for match in CLIKE_TOKEN_RE.finditer(source):
        comment_text = match.group("comment")
        if comment_text is not None:
            line = source.count("\n", 0, match.start()) + 1
            if PRAGMA_RE.search(comment_text):
                msg = f"stubcheck pragma used: '{comment_text.strip()}'"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.MEDIUM,
                        rule_id="G0_STUB_PRAGMA_USED",
                        file=path,
                        line=line,
                        message=msg,
                        evidence=comment_text.strip(),
                        fingerprint=make_fingerprint(GateId.G0, "G0_STUB_PRAGMA_USED", path, msg),
                    )
                )
            if MARKER_RE.search(comment_text):
                msg = "TODO/FIXME-style marker in a comment"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.HIGH,
                        rule_id="G0_STUB_MARKER",
                        file=path,
                        line=line,
                        message=msg,
                        evidence=comment_text.strip(),
                        fingerprint=make_fingerprint(GateId.G0, "G0_STUB_MARKER", path, msg),
                    )
                )
            elif PHRASE_RE.search(comment_text):
                msg = "placeholder phrase in a comment"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.HIGH,
                        rule_id="G0_STUB_PHRASE",
                        file=path,
                        line=line,
                        message=msg,
                        evidence=comment_text.strip(),
                        fingerprint=make_fingerprint(GateId.G0, "G0_STUB_PHRASE", path, msg),
                    )
                )

    for match in JS_THROW_NOT_IMPLEMENTED_RE.finditer(source):
        line = source.count("\n", 0, match.start()) + 1
        msg = f"throw not implemented statement: {match.group(0).strip()}"
        findings.append(
            Finding(
                gate=GateId.G0,
                severity=Severity.HIGH,
                rule_id="G0_STUB_BODY",
                file=path,
                line=line,
                message=msg,
                evidence=match.group(0).strip(),
                fingerprint=make_fingerprint(GateId.G0, "G0_STUB_BODY", path, msg),
            )
        )

    for match in JS_EXPORT_EMPTY_FN_RE.finditer(source):
        line = source.count("\n", 0, match.start()) + 1
        msg = "Exported function has an empty body"
        findings.append(
            Finding(
                gate=GateId.G0,
                severity=Severity.HIGH,
                rule_id="G0_STUB_BODY",
                file=path,
                line=line,
                message=msg,
                evidence=match.group(0).strip(),
                fingerprint=make_fingerprint(GateId.G0, "G0_STUB_BODY", path, msg),
            )
        )

    return sorted(findings, key=lambda f: (f.line if f.line is not None else 0, f.rule_id))


def _scan_hash(source: str, path: str) -> list[Finding]:
    findings: list[Finding] = []
    for match in HASH_COMMENT_RE.finditer(source):
        line = source.count("\n", 0, match.start()) + 1
        comment_text = match.group(0)
        if PRAGMA_RE.search(comment_text):
            msg = f"stubcheck pragma used: '{comment_text.strip()}'"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    severity=Severity.MEDIUM,
                    rule_id="G0_STUB_PRAGMA_USED",
                    file=path,
                    line=line,
                    message=msg,
                    evidence=comment_text.strip(),
                    fingerprint=make_fingerprint(GateId.G0, "G0_STUB_PRAGMA_USED", path, msg),
                )
            )
        if MARKER_RE.search(comment_text):
            msg = "TODO/FIXME-style marker in a comment"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    severity=Severity.HIGH,
                    rule_id="G0_STUB_MARKER",
                    file=path,
                    line=line,
                    message=msg,
                    evidence=comment_text.strip(),
                    fingerprint=make_fingerprint(GateId.G0, "G0_STUB_MARKER", path, msg),
                )
            )
        elif PHRASE_RE.search(comment_text):
            msg = "placeholder phrase in a comment"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    severity=Severity.HIGH,
                    rule_id="G0_STUB_PHRASE",
                    file=path,
                    line=line,
                    message=msg,
                    evidence=comment_text.strip(),
                    fingerprint=make_fingerprint(GateId.G0, "G0_STUB_PHRASE", path, msg),
                )
            )
    return sorted(findings, key=lambda f: (f.line if f.line is not None else 0, f.rule_id))


def scan_source_for_stubs(source: str, path: str) -> list[Finding]:
    """Scan source code for placeholder bodies, comment markers, silent excepts, and pragmas."""
    suffix = Path(path).suffix.lower()
    lang = SUFFIX_LANG.get(suffix)
    if lang == "python":
        return _scan_python(source, path)
    if lang == "clike":
        return _scan_clike(source, path)
    if lang == "hash":
        return _scan_hash(source, path)
    return []


def stub_check_files(files: Mapping[str, str]) -> list[Finding]:
    """Scan multiple source files for stub violations, returning sorted findings."""
    findings: list[Finding] = []
    for path, source in files.items():
        findings.extend(scan_source_for_stubs(source, path))
    return sorted(findings, key=lambda f: (f.file or "", f.line or 0, f.rule_id))
