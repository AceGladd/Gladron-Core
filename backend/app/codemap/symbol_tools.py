"""0-token symbol search, ripgrep/Python text search, optional ast-grep, and exact symbol slicing."""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, Literal

import tree_sitter
from pydantic import Field

from app.codemap.builtin_ts import load_parsers
from app.core.errors import ExecError, NotFoundError, ValidationFailure
from app.core.paths import resolve_within
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run
from app.core.types import FrozenModel

_MAX_LINE_CHARS: Final[int] = 300
_MAX_FALLBACK_FILE_BYTES: Final[int] = 500_000


def _resolve_cli_binary(name: str) -> str | None:
    """Resolve a CLI binary on PATH, falling back to standard Windows WinGet/npm install dirs."""
    direct = shutil.which(name)
    if direct is not None:
        return direct
    if os.name != "nt" or getattr(shutil.which, "__module__", "") != "shutil":
        return None
    extra_dirs: list[str] = []
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        winget_links = Path(local_app) / "Microsoft" / "WinGet" / "Links"
        if winget_links.is_dir():
            extra_dirs.append(str(winget_links))
        winget_pkgs = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.is_dir():
            for pkg in winget_pkgs.iterdir():
                if not pkg.is_dir():
                    continue
                if (pkg / f"{name}.exe").is_file():
                    extra_dirs.append(str(pkg))
                extra_dirs.extend(
                    str(child)
                    for child in pkg.iterdir()
                    if child.is_dir() and (child / f"{name}.exe").is_file()
                )
    app_data = os.environ.get("APPDATA")
    if app_data:
        npm_bin = Path(app_data) / "npm"
        if npm_bin.is_dir():
            extra_dirs.append(str(npm_bin))
    if not extra_dirs:
        return None
    return shutil.which(name, path=os.pathsep.join(extra_dirs))

_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        ".venv-spikes",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "graphify-out",
        ".gladron",
        ".gladron_brain",
        "dist",
        "dist.staging",
        "build",
        "out",
    }
)


class TextMatch(FrozenModel):
    """Single text match location returned by search_text."""

    file: str
    line: int = Field(ge=1)
    text: str


class SearchResult(FrozenModel):
    """Result of 0-token text search using ripgrep or deterministic Python fallback."""

    query: str
    backend: Literal["ripgrep", "python"]
    matches: list[TextMatch] = Field(default_factory=list)
    truncated: bool = False


class AstMatch(FrozenModel):
    """Single structural match returned by ast-grep (sg)."""

    file: str
    line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    text: str


class AstSearchResult(FrozenModel):
    """Result of optional ast-grep structural search with graceful degradation."""

    pattern: str
    language: str
    tool_available: bool
    matches: list[AstMatch] = Field(default_factory=list)
    note: str | None = None


class SymbolSlice(FrozenModel):
    """Exact extracted function/class/method slice plus module imports and enclosing header."""

    file: str
    symbol_name: str
    kind: str
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    imports: str = ""
    enclosing_header: str | None = None
    body: str
    rendered: str


def _cap_line(text: str) -> str:
    cleaned = text.rstrip("\r\n")
    if len(cleaned) <= _MAX_LINE_CHARS:
        return cleaned
    return cleaned[: _MAX_LINE_CHARS - 3] + "..."


def _load_gitignore_patterns(repo_root: Path) -> list[str]:
    gi = repo_root / ".gitignore"
    if not gi.is_file():
        return []
    try:
        lines = gi.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    patterns: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("!"):
            continue
        patterns.append(stripped.rstrip("/"))
    return patterns


def _matches_any_glob(rel_path: str, patterns: Sequence[str]) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    for pat in patterns:
        norm_pat = pat.replace("\\", "/").lstrip("./")
        if fnmatch.fnmatchcase(norm, norm_pat) or fnmatch.fnmatchcase(Path(norm).name, norm_pat):
            return True
    return False


def _python_fallback_search(
    repo_root: Path,
    query: str,
    *,
    globs: Sequence[str] | None,
    max_hits: int,
) -> SearchResult:
    resolved = repo_root.resolve()
    gitignore_pats = _load_gitignore_patterns(resolved)
    matches: list[TextMatch] = []
    truncated = False

    for current, dirs, files in os.walk(resolved):
        cur_path = Path(current)
        kept_dirs: list[str] = []
        for dname in sorted(dirs):
            if dname in _SKIP_DIRS:
                continue
            rel_d = (cur_path / dname).relative_to(resolved).as_posix()
            if gitignore_pats and _matches_any_glob(rel_d, gitignore_pats):
                continue
            kept_dirs.append(dname)
        dirs[:] = kept_dirs

        for fname in sorted(files):
            full = cur_path / fname
            rel = full.relative_to(resolved).as_posix()
            if gitignore_pats and _matches_any_glob(rel, gitignore_pats):
                continue
            if globs and not _matches_any_glob(rel, globs):
                continue
            try:
                if full.stat().st_size > _MAX_FALLBACK_FILE_BYTES:
                    continue
                raw = full.read_bytes()
                if b"\x00" in raw:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue

            for line_no, line in enumerate(text.splitlines(), start=1):
                if query in line:
                    if len(matches) >= max_hits:
                        truncated = True
                        return SearchResult(
                            query=query,
                            backend="python",
                            matches=matches,
                            truncated=truncated,
                        )
                    matches.append(TextMatch(file=rel, line=line_no, text=_cap_line(line)))

    return SearchResult(query=query, backend="python", matches=matches, truncated=truncated)


def search_text(
    repo_root: Path,
    query: str,
    *,
    globs: Sequence[str] | None = None,
    max_hits: int = 50,
    timeout_s: float = 10.0,
) -> SearchResult:
    """Search repository text with ripgrep when on PATH, else deterministic Python fallback."""
    if not query or not query.strip():
        raise ValidationFailure("search_text query must not be empty")
    if max_hits < 1:
        raise ValidationFailure(f"max_hits must be >= 1, got {max_hits}")
    resolved = repo_root.resolve()
    if not resolved.is_dir():
        raise NotFoundError(f"Repository directory not found: {resolved}")

    rg_bin = _resolve_cli_binary("rg")
    if rg_bin is not None:
        argv: list[str] = [
            rg_bin,
            "--json",
            "--no-heading",
            "--line-number",
            "--fixed-strings",
            "--max-count",
            str(max_hits),
        ]
        for g in globs or ():
            argv.extend(["-g", g])
        argv.extend(["--", query, "."])
        try:
            res = safe_run(
                argv,
                cwd=resolved,
                timeout_s=timeout_s,
                env_allowlist=DEFAULT_ENV_ALLOWLIST,
            )
            if not res.timed_out and res.returncode in (0, 1):
                matches: list[TextMatch] = []
                truncated = False
                for raw_line in res.stdout.splitlines():
                    try:
                        event = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "match":
                        continue
                    data = event.get("data")
                    if not isinstance(data, dict):
                        continue
                    path_obj = data.get("path")
                    lines_obj = data.get("lines")
                    line_num = data.get("line_number")
                    if (
                        not isinstance(path_obj, dict)
                        or not isinstance(lines_obj, dict)
                        or not isinstance(line_num, int)
                    ):
                        continue
                    rel = str(path_obj.get("text", "")).replace("\\", "/").lstrip("./")
                    line_text = _cap_line(str(lines_obj.get("text", "")))
                    if len(matches) >= max_hits:
                        truncated = True
                        break
                    matches.append(TextMatch(file=rel, line=line_num, text=line_text))
                return SearchResult(
                    query=query,
                    backend="ripgrep",
                    matches=matches,
                    truncated=truncated,
                )
        except (ExecError, ValidationFailure, OSError):
            return _python_fallback_search(resolved, query, globs=globs, max_hits=max_hits)

    return _python_fallback_search(resolved, query, globs=globs, max_hits=max_hits)


def search_ast(
    repo_root: Path,
    pattern: str,
    language: str,
    *,
    max_hits: int = 50,
    timeout_s: float = 10.0,
) -> AstSearchResult:
    """Run structural AST search via ast-grep (sg) if installed; degrade gracefully when absent."""
    if not pattern or not pattern.strip():
        raise ValidationFailure("search_ast pattern must not be empty")
    resolved = repo_root.resolve()
    if not resolved.is_dir():
        raise NotFoundError(f"Repository directory not found: {resolved}")

    sg_bin = _resolve_cli_binary("sg") or _resolve_cli_binary("ast-grep")
    if sg_bin is None:
        return AstSearchResult(
            pattern=pattern,
            language=language,
            tool_available=False,
            matches=[],
            note="ast-grep (sg) is not installed on PATH; skipped gracefully.",
        )

    argv = [sg_bin, "--pattern", pattern, "--lang", language, "--json", "."]
    try:
        res = safe_run(
            argv,
            cwd=resolved,
            timeout_s=timeout_s,
            env_allowlist=DEFAULT_ENV_ALLOWLIST,
        )
    except (ExecError, ValidationFailure, OSError) as exc:
        return AstSearchResult(
            pattern=pattern,
            language=language,
            tool_available=False,
            matches=[],
            note=f"ast-grep invocation failed: {exc}",
        )

    if res.timed_out:
        return AstSearchResult(
            pattern=pattern,
            language=language,
            tool_available=True,
            matches=[],
            note=f"ast-grep timed out after {timeout_s:.1f}s.",
        )
    if res.returncode not in (0, 1):
        return AstSearchResult(
            pattern=pattern,
            language=language,
            tool_available=True,
            matches=[],
            note=f"ast-grep exited with code {res.returncode}.",
        )

    matches: list[AstMatch] = []
    try:
        raw_items = json.loads(res.stdout) if res.stdout.strip() else []
    except json.JSONDecodeError:
        raw_items = []

    if isinstance(raw_items, list):
        for item in raw_items[:max_hits]:
            if not isinstance(item, dict):
                continue
            rel = str(item.get("file", "")).replace("\\", "/").lstrip("./")
            rng = item.get("range")
            start_line = 1
            end_line = 1
            if isinstance(rng, dict):
                start_obj = rng.get("start")
                end_obj = rng.get("end")
                if isinstance(start_obj, dict) and isinstance(start_obj.get("line"), int):
                    start_line = int(start_obj["line"]) + 1
                if isinstance(end_obj, dict) and isinstance(end_obj.get("line"), int):
                    end_line = int(end_obj["line"]) + 1
            text = _cap_line(str(item.get("text", "")))
            if rel:
                matches.append(
                    AstMatch(file=rel, line=max(1, start_line), end_line=max(1, end_line), text=text)
                )

    return AstSearchResult(
        pattern=pattern,
        language=language,
        tool_available=True,
        matches=matches,
    )


def _extract_python_imports(tree: ast.Module, lines: Sequence[str]) -> str:
    import_blocks: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            start = max(1, node.lineno)
            end = node.end_lineno or start
            import_blocks.append("\n".join(lines[start - 1 : end]))
    return "\n".join(import_blocks).strip()


def _python_enclosing_class_header(cls_node: ast.ClassDef, lines: Sequence[str]) -> str:
    header_start = min(
        [cls_node.lineno, *(d.lineno for d in cls_node.decorator_list)],
    )
    first_stmt_line = cls_node.lineno
    header_lines: list[str] = list(lines[header_start - 1 : first_stmt_line])
    # Include class-level annotated attributes & simple constants so method context stays complete
    for stmt in cls_node.body:
        if isinstance(stmt, (ast.AnnAssign, ast.Assign)):
            s_start = stmt.lineno
            s_end = stmt.end_lineno or s_start
            header_lines.extend(lines[s_start - 1 : s_end])
    return "\n".join(header_lines).rstrip()


def _extract_python_symbol(
    rel_path: str,
    source: str,
    symbol_name: str,
    *,
    context_lines: int,
) -> SymbolSlice:
    lines = source.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        raise ValidationFailure(f"Cannot parse Python file {rel_path!r}: {exc.msg}") from exc

    imports_text = _extract_python_imports(tree, lines)
    parts = symbol_name.split(".", 1)
    want_class = parts[0] if len(parts) == 2 else None
    want_leaf = parts[1] if len(parts) == 2 else parts[0]

    target_node: ast.AST | None = None
    target_kind = "symbol"
    enclosing_header: str | None = None

    for node in tree.body:
        if want_class is None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == want_leaf:
                target_node = node
                target_kind = "function"
                break
            if isinstance(node, ast.ClassDef) and node.name == want_leaf:
                target_node = node
                target_kind = "class"
                break
        if isinstance(node, ast.ClassDef) and (want_class is None or node.name == want_class):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == want_leaf:
                    target_node = child
                    target_kind = "method"
                    enclosing_header = _python_enclosing_class_header(node, lines)
                    break
            if target_node is not None:
                break

    if target_node is None:
        raise NotFoundError(f"Symbol {symbol_name!r} not found in {rel_path!r}")

    decorators = getattr(target_node, "decorator_list", ())
    def_start = min([getattr(target_node, "lineno", 1), *(d.lineno for d in decorators)])
    def_end = getattr(target_node, "end_lineno", def_start) or def_start

    slice_start = max(1, def_start - max(0, context_lines))
    slice_end = min(len(lines), def_end + max(0, context_lines))
    body = "\n".join(lines[slice_start - 1 : slice_end])

    rendered_parts: list[str] = [f"# File: {rel_path} (lines {slice_start}-{slice_end})"]
    if imports_text:
        rendered_parts.append(imports_text)
    if enclosing_header:
        rendered_parts.append(f"# Enclosing class:\n{enclosing_header}")
    rendered_parts.append(body)

    return SymbolSlice(
        file=rel_path,
        symbol_name=symbol_name,
        kind=target_kind,
        line_start=def_start,
        line_end=def_end,
        imports=imports_text,
        enclosing_header=enclosing_header,
        body=body,
        rendered="\n\n".join(rendered_parts),
    )


def _extract_ts_symbol(
    rel_path: str,
    source: str,
    symbol_name: str,
    *,
    context_lines: int,
    parsers: Mapping[str, tree_sitter.Parser],
) -> SymbolSlice:
    norm_src = source.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm_src.splitlines()
    lang = "tsx" if rel_path.endswith((".tsx", ".jsx")) else (
        "typescript" if rel_path.endswith(".ts") else "javascript"
    )
    parser = parsers.get(lang) or parsers.get("tsx") or parsers.get("typescript")
    if parser is None:
        raise ValidationFailure(f"No tree-sitter parser available for {rel_path!r}")

    src_bytes = norm_src.encode("utf-8")
    tree = parser.parse(src_bytes)

    import_lines = [
        src_bytes[child.start_byte : child.end_byte].decode("utf-8", errors="replace").strip()
        for child in tree.root_node.children
        if child.type == "import_statement"
    ]
    imports_text = "\n".join(import_lines)

    parts = symbol_name.split(".", 1)
    want_class = parts[0] if len(parts) == 2 else None
    want_leaf = parts[1] if len(parts) == 2 else parts[0]

    def _node_name(node: tree_sitter.Node) -> str:
        n = node.child_by_field_name("name")
        if n is not None and n.text is not None:
            return n.text.decode("utf-8", errors="replace")
        return ""

    found_node: tree_sitter.Node | None = None
    found_kind = "symbol"
    enclosing_header: str | None = None

    def _unwrap_export(node: tree_sitter.Node) -> tuple[tree_sitter.Node, tree_sitter.Node]:
        if node.type == "export_statement":
            decl = node.child_by_field_name("declaration")
            if decl is not None:
                return node, decl
            for ch in node.children:
                if ch.type not in ("export", "default", ";"):
                    return node, ch
        return node, node

    for top in tree.root_node.children:
        outer, decl = _unwrap_export(top)
        if want_class is None:
            if decl.type in (
                "function_declaration",
                "class_declaration",
                "interface_declaration",
                "type_alias_declaration",
                "enum_declaration",
            ) and _node_name(decl) == want_leaf:
                found_node = outer
                found_kind = decl.type.replace("_declaration", "")
                break
            if decl.type == "lexical_declaration":
                for sub in decl.children:
                    if sub.type == "variable_declarator" and _node_name(sub) == want_leaf:
                        found_node = outer
                        found_kind = "function"
                        break
                if found_node is not None:
                    break
        if decl.type == "class_declaration" and (want_class is None or _node_name(decl) == want_class):
            body_node = decl.child_by_field_name("body")
            if body_node is not None:
                for member in body_node.children:
                    if member.type == "method_definition" and _node_name(member) == want_leaf:
                        found_node = member
                        found_kind = "method"
                        enclosing_header = (
                            src_bytes[outer.start_byte : body_node.start_byte]
                            .decode("utf-8", errors="replace")
                            .strip()
                        )
                        break
            if found_node is not None:
                break

    if found_node is None:
        raise NotFoundError(f"Symbol {symbol_name!r} not found in {rel_path!r}")

    def_start = found_node.start_point[0] + 1
    def_end = found_node.end_point[0] + 1
    slice_start = max(1, def_start - max(0, context_lines))
    slice_end = min(len(lines), def_end + max(0, context_lines))
    body = "\n".join(lines[slice_start - 1 : slice_end])

    rendered_parts: list[str] = [f"// File: {rel_path} (lines {slice_start}-{slice_end})"]
    if imports_text:
        rendered_parts.append(imports_text)
    if enclosing_header:
        rendered_parts.append(f"// Enclosing class:\n{enclosing_header}")
    rendered_parts.append(body)

    return SymbolSlice(
        file=rel_path,
        symbol_name=symbol_name,
        kind=found_kind,
        line_start=def_start,
        line_end=def_end,
        imports=imports_text,
        enclosing_header=enclosing_header,
        body=body,
        rendered="\n\n".join(rendered_parts),
    )


def extract_symbol_slice(
    repo_root: Path,
    rel_path: str,
    symbol_name: str,
    *,
    context_lines: int = 4,
    parsers: Mapping[str, tree_sitter.Parser] | None = None,
) -> SymbolSlice:
    """Extract exact symbol body + enclosing class header + module imports from a repo file."""
    resolved_root = repo_root.resolve()
    target = resolve_within(rel_path, [resolved_root], must_exist=True)
    if not target.is_file():
        raise NotFoundError(f"Target path is not a file: {rel_path!r}")
    norm_rel = target.relative_to(resolved_root).as_posix()
    source = target.read_text(encoding="utf-8", errors="replace")

    if target.suffix.lower() == ".py":
        return _extract_python_symbol(norm_rel, source, symbol_name, context_lines=context_lines)
    if target.suffix.lower() in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        parsers_map = parsers if parsers is not None else load_parsers()
        return _extract_ts_symbol(
            norm_rel,
            source,
            symbol_name,
            context_lines=context_lines,
            parsers=parsers_map,
        )
    raise ValidationFailure(f"Unsupported file type for symbol extraction: {norm_rel!r}")
