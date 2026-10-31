"""TypeScript and JavaScript tree-sitter skeletonizer for interface-only views."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

import tree_sitter

_UNPARSABLE_MARKER: Final[str] = "// <unparsable source>"
_BODY_STUB: Final[str] = "{ /* \u2026 */ }"


def _is_private_member(node: tree_sitter.Node, src: bytes) -> bool:
    """Return True if member has private modifier or starts with private hash/underscore."""
    for child in node.children:
        if child.type == "accessibility_modifier" and child.text == b"private":
            return True
        if child.type == "private_property_identifier":
            return True

    name_node = node.child_by_field_name("name")
    if name_node is not None and name_node.text is not None:
        name_str = name_node.text.decode("utf-8", errors="replace")
        if name_str.startswith("#") or (name_str.startswith("_") and not name_str.startswith("__")):
            return True

    return False


def _render_class_members(body_node: tree_sitter.Node, src: bytes) -> list[str]:
    """Render class member signatures, omitting private members and body implementations."""
    member_lines: list[str] = []

    for member in body_node.children:
        if member.type in ("{", "}", ";", "comment"):
            continue

        if _is_private_member(member, src):
            continue

        if member.type == "method_definition":
            m_body = member.child_by_field_name("body")
            if m_body is not None:
                m_prefix = (
                    src[member.start_byte : m_body.start_byte]
                    .decode("utf-8", errors="replace")
                    .rstrip()
                )
                member_lines.append(f"    {m_prefix.strip()} {_BODY_STUB}")
            else:
                m_text = src[member.start_byte : member.end_byte].decode("utf-8", errors="replace").strip()
                member_lines.append(f"    {m_text}")

        elif member.type in ("public_field_definition", "field_definition", "property_definition"):
            t_node = member.child_by_field_name("type")
            if t_node is not None:
                f_prefix = src[member.start_byte : t_node.end_byte].decode("utf-8", errors="replace").strip()
                if not f_prefix.endswith(";"):
                    f_prefix += ";"
                member_lines.append(f"    {f_prefix}")
            else:
                name_node = member.child_by_field_name("name")
                if name_node is not None:
                    f_prefix = (
                        src[member.start_byte : name_node.end_byte]
                        .decode("utf-8", errors="replace")
                        .strip()
                    )
                    if not f_prefix.endswith(";"):
                        f_prefix += ";"
                    member_lines.append(f"    {f_prefix}")

    return member_lines


def _render_decl(
    decl: tree_sitter.Node,
    src: bytes,
    *,
    is_exported: bool,
    start_byte: int,
) -> str | None:
    """Render a single declaration node as a signature skeleton."""
    name_node = decl.child_by_field_name("name")
    name_str = name_node.text.decode("utf-8", errors="replace") if name_node and name_node.text else ""

    if not is_exported and name_str.startswith("_") and not name_str.startswith("__"):
        return None

    if decl.type in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
        return src[start_byte : decl.end_byte].decode("utf-8", errors="replace").strip()

    if decl.type == "function_declaration":
        body_node = decl.child_by_field_name("body")
        if body_node is not None:
            prefix = src[start_byte : body_node.start_byte].decode("utf-8", errors="replace").rstrip()
            return f"{prefix.strip()} {_BODY_STUB}"
        return src[start_byte : decl.end_byte].decode("utf-8", errors="replace").strip()

    if decl.type == "lexical_declaration":
        for sub in decl.children:
            if sub.type == "variable_declarator":
                val_node = sub.child_by_field_name("value")
                if val_node is not None and val_node.type in ("arrow_function", "function_expression"):
                    fn_body = val_node.child_by_field_name("body")
                    if fn_body is not None:
                        prefix = (
                            src[start_byte : fn_body.start_byte]
                            .decode("utf-8", errors="replace")
                            .rstrip()
                        )
                        return f"{prefix.strip()} {_BODY_STUB};"
        return None

    if decl.type == "class_declaration":
        body_node = decl.child_by_field_name("body")
        if body_node is None:
            return src[start_byte : decl.end_byte].decode("utf-8", errors="replace").strip()

        header = src[start_byte : body_node.start_byte].decode("utf-8", errors="replace").rstrip()
        members = _render_class_members(body_node, src)
        if members:
            body_str = "\n".join(members)
            return f"{header.strip()} {{\n{body_str}\n}}"
        return f"{header.strip()} {_BODY_STUB}"

    return None


def skeletonize_ts(
    source: str,
    parsers: Mapping[str, tree_sitter.Parser],
    *,
    language: str = "typescript",
) -> str:
    """Render interface skeleton from TypeScript or JavaScript source code."""
    if not source.strip():
        return ""

    parser = (
        parsers.get(language)
        or parsers.get("typescript")
        or parsers.get("tsx")
        or parsers.get("javascript")
    )
    if parser is None:
        return _UNPARSABLE_MARKER

    source_bytes = source.encode("utf-8")
    try:
        tree = parser.parse(source_bytes)
    except Exception as exc:
        _ = exc
        return _UNPARSABLE_MARKER

    if tree.root_node.has_error:
        return _UNPARSABLE_MARKER

    rendered_blocks: list[str] = []

    for child in tree.root_node.children:
        if child.type in ("import_statement", "comment", ";"):
            continue

        if child.type == "export_statement":
            decl_node = child.child_by_field_name("declaration")
            if decl_node is None:
                for sub in child.children:
                    if sub.type in (
                        "interface_declaration",
                        "type_alias_declaration",
                        "enum_declaration",
                        "class_declaration",
                        "function_declaration",
                        "lexical_declaration",
                    ):
                        decl_node = sub
                        break

            if decl_node is not None:
                block = _render_decl(decl_node, source_bytes, is_exported=True, start_byte=child.start_byte)
                if block:
                    rendered_blocks.append(block)

        elif child.type in (
            "interface_declaration",
            "type_alias_declaration",
            "enum_declaration",
            "class_declaration",
            "function_declaration",
            "lexical_declaration",
        ):
            block = _render_decl(child, source_bytes, is_exported=False, start_byte=child.start_byte)
            if block:
                rendered_blocks.append(block)

    if not rendered_blocks:
        return ""

    return "\n\n".join(rendered_blocks) + "\n"
