"""Python AST skeletonizer for interface-only views."""

from __future__ import annotations

import ast

_UNPARSABLE_MARKER = "# <unparsable source>"


def _is_private(name: str) -> bool:
    """Return True if name is private (leading underscore but not dunder)."""
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _is_literal(node: ast.AST) -> bool:
    """Return True if node is a literal expression."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_literal(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            k is not None and _is_literal(k) and _is_literal(v)
            for k, v in zip(node.keys, node.values, strict=False)
        )
    return False


def _is_type_checking(node: ast.If) -> bool:
    """Return True if the if-statement is an `if TYPE_CHECKING:` guard."""
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return bool(isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _format_docstring(doc: str, max_chars: int, indent: str = "") -> str | None:
    """Extract and format the first line of a docstring."""
    lines = [line.strip() for line in doc.strip().splitlines() if line.strip()]
    if not lines:
        return None
    first = lines[0]
    if len(first) > max_chars:
        first = first[:max_chars]
    if first.endswith("\\"):
        first = first[:-1]
    first = first.replace('"""', r'\"\"\"')
    return f'{indent}"""{first}"""'


def _format_default(default_node: ast.expr) -> str:
    """Render a default expression, replaced with ... if longer than 40 chars."""
    rendered = ast.unparse(default_node)
    if len(rendered) > 40:
        return "..."
    return rendered


def _format_arg(arg: ast.arg, default_node: ast.expr | None = None) -> str:
    """Format an individual parameter with optional annotation and default."""
    res = arg.arg
    if arg.annotation is not None:
        res = f"{res}: {ast.unparse(arg.annotation)}"
        if default_node is not None:
            res = f"{res} = {_format_default(default_node)}"
    elif default_node is not None:
        res = f"{res}={_format_default(default_node)}"
    return res


def _format_arguments(args: ast.arguments) -> str:
    """Format an ast.arguments object into a valid parameter signature string."""
    parts: list[str] = []

    pos_all = list(args.posonlyargs) + list(args.args)
    num_defaults = len(args.defaults)
    pos_defaults: list[ast.expr | None] = [None] * (len(pos_all) - num_defaults) + list(args.defaults)

    posonly_defaults = pos_defaults[: len(args.posonlyargs)]
    standard_defaults = pos_defaults[len(args.posonlyargs) :]

    # 1. Positional-only args
    for arg, d in zip(args.posonlyargs, posonly_defaults, strict=False):
        parts.append(_format_arg(arg, d))
    if args.posonlyargs:
        parts.append("/")

    # 2. Standard args
    for arg, d in zip(args.args, standard_defaults, strict=False):
        parts.append(_format_arg(arg, d))

    # 3. Vararg or bare *
    if args.vararg is not None:
        va = f"*{args.vararg.arg}"
        if args.vararg.annotation is not None:
            va = f"{va}: {ast.unparse(args.vararg.annotation)}"
        parts.append(va)
    elif args.kwonlyargs:
        parts.append("*")

    # 4. Keyword-only args
    for arg, d in zip(args.kwonlyargs, args.kw_defaults, strict=False):
        parts.append(_format_arg(arg, d))

    # 5. Kwarg
    if args.kwarg is not None:
        ka = f"**{args.kwarg.arg}"
        if args.kwarg.annotation is not None:
            ka = f"{ka}: {ast.unparse(args.kwarg.annotation)}"
        parts.append(ka)

    return ", ".join(parts)


def _render_function(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    indent: str = "",
    max_doc_chars: int = 120,
) -> list[str]:
    """Render a function or method signature, optional docstring, and ellipsis body."""
    lines: list[str] = [f"{indent}@{ast.unparse(dec)}" for dec in node.decorator_list]

    async_prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    args_str = _format_arguments(node.args)
    returns_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    lines.append(f"{indent}{async_prefix}def {node.name}({args_str}){returns_str}:")

    doc = ast.get_docstring(node)
    if doc is not None:
        doc_line = _format_docstring(doc, max_doc_chars, indent=f"{indent}    ")
        if doc_line is not None:
            lines.append(doc_line)

    lines.append(f"{indent}    ...")
    return lines


def _render_class(
    node: ast.ClassDef,
    *,
    include_private: bool,
    max_doc_chars: int,
) -> list[str]:
    """Render a top-level class with decorators, bases, annotated attributes, and methods."""
    lines: list[str] = [f"@{ast.unparse(dec)}" for dec in node.decorator_list]

    args: list[str] = [ast.unparse(b) for b in node.bases]
    args.extend(
        f"{kw.arg}={ast.unparse(kw.value)}" if kw.arg else f"**{ast.unparse(kw.value)}"
        for kw in node.keywords
    )
    header = f"class {node.name}({', '.join(args)}):" if args else f"class {node.name}:"
    lines.append(header)

    body_sections: list[list[str]] = []

    # Optional class docstring
    doc = ast.get_docstring(node)
    if doc is not None:
        doc_line = _format_docstring(doc, max_doc_chars, indent="    ")
        if doc_line is not None:
            body_sections.append([doc_line])

    # Class-level annotated attributes (grouped)
    attr_lines: list[str] = []
    for item in node.body:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            attr_name = item.target.id
            if not include_private and _is_private(attr_name):
                continue
            ann_str = ast.unparse(item.annotation)
            attr_lines.append(f"    {attr_name}: {ann_str}")

    if attr_lines:
        body_sections.append(attr_lines)

    # Methods (each method is its own section, separated by a blank line)
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not include_private and _is_private(item.name):
                continue
            method_lines = _render_function(item, indent="    ", max_doc_chars=max_doc_chars)
            body_sections.append(method_lines)

    if not body_sections:
        lines.append("    ...")
    elif len(body_sections) == 1 and doc is not None and not attr_lines:
        # If class only has a docstring and no fields or methods, add ellipsis line
        lines.extend(body_sections[0])
        lines.append("    ...")
    else:
        joined_body: list[str] = []
        for i, section in enumerate(body_sections):
            if i > 0:
                joined_body.append("")
            joined_body.extend(section)
        lines.extend(joined_body)

    return lines


def skeletonize_python(
    source: str,
    *,
    include_private: bool = False,
    max_doc_chars: int = 120,
) -> str:
    """Generate an interface-only skeleton of Python source code."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        _ = exc
        return _UNPARSABLE_MARKER

    doc = ast.get_docstring(tree)
    doc_stmt = None
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        doc_stmt = tree.body[0]

    top_blocks: list[list[str]] = []

    if doc is not None:
        m_doc = _format_docstring(doc, max_doc_chars)
        if m_doc is not None:
            top_blocks.append([m_doc])

    current_assignments: list[str] = []

    def flush_assignments() -> None:
        if current_assignments:
            top_blocks.append(list(current_assignments))
            current_assignments.clear()

    for stmt in tree.body:
        if stmt is doc_stmt:
            continue

        # Skip imports
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue

        # Skip if TYPE_CHECKING:
        if isinstance(stmt, ast.If) and _is_type_checking(stmt):
            continue

        # Module-level annotated assignment
        if isinstance(stmt, ast.AnnAssign):
            target_name = ast.unparse(stmt.target)
            if not include_private and _is_private(target_name):
                continue
            ann_str = ast.unparse(stmt.annotation)
            if stmt.value is not None:
                if _is_literal(stmt.value) and len(ast.unparse(stmt.value)) <= 60:
                    val_str = ast.unparse(stmt.value)
                else:
                    val_str = "..."
                current_assignments.append(f"{target_name}: {ann_str} = {val_str}")
            else:
                current_assignments.append(f"{target_name}: {ann_str}")
            continue

        # Module-level constant assignment (unannotated)
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            target_name = stmt.targets[0].id
            if not include_private and _is_private(target_name):
                continue
            if _is_literal(stmt.value):
                val_rendered = ast.unparse(stmt.value)
                val_str = val_rendered if len(val_rendered) <= 60 else "..."
                current_assignments.append(f"{target_name} = {val_str}")
                continue
            if target_name.isupper():
                current_assignments.append(f"{target_name} = ...")
                continue

        # Non-assignment statements break consecutive assignment grouping
        flush_assignments()

        if isinstance(stmt, ast.ClassDef):
            if not include_private and _is_private(stmt.name):
                continue
            cls_lines = _render_class(
                stmt,
                include_private=include_private,
                max_doc_chars=max_doc_chars,
            )
            top_blocks.append(cls_lines)
            continue

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not include_private and _is_private(stmt.name):
                continue
            fn_lines = _render_function(
                stmt,
                indent="",
                max_doc_chars=max_doc_chars,
            )
            top_blocks.append(fn_lines)
            continue

    flush_assignments()

    if not top_blocks:
        return ""

    rendered_blocks = ["\n".join(block) for block in top_blocks if block]
    return "\n\n".join(rendered_blocks) + "\n"


def count_body_lines_removed(source: str, skeleton: str) -> int:
    """Return the number of lines removed between source and skeleton (floored at 0)."""
    return max(0, len(source.splitlines()) - len(skeleton.splitlines()))
