"""Architecture fitness functions: layer boundaries, forbidden imports,
cycle detection, and secret logging.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from app.codemap.provider import CodeGraph
from app.core.enums import GateId, Severity
from app.core.errors import ValidationFailure
from app.core.types import Finding, make_fingerprint
from app.memory.adr import EnforceRules

_WORD_BOUNDARY_PAT: Final[str] = r"(?:^|_){pat}(?:_|$)"


@dataclass(frozen=True, slots=True)
class Layer:
    """Architectural layer definition with allowed and forbidden import targets."""

    name: str
    paths: tuple[str, ...]
    may_import: frozenset[str]
    forbidden: frozenset[str]


@dataclass(frozen=True, slots=True)
class ArchitectureRules:
    """Consolidated architectural rules loaded from architecture.toml and ADRs."""

    layers: tuple[Layer, ...]
    forbidden_import_patterns: tuple[str, ...]
    forbidden_import_allowed_in: tuple[str, ...]
    forbid_cycles: bool
    credential_types: frozenset[str]
    credential_name_patterns: tuple[str, ...]
    sinks: frozenset[str]


def load_architecture(path: Path) -> ArchitectureRules:
    """Load and validate architecture rules from a TOML configuration file."""
    if not path.is_file():
        raise ValidationFailure(f"architecture configuration file not found: {path}")

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValidationFailure(f"failed to parse architecture configuration: {exc}") from exc

    if not isinstance(data, dict):
        raise ValidationFailure("architecture configuration must be a TOML table")

    raw_layers = data.get("layers", [])
    if not isinstance(raw_layers, list):
        raise ValidationFailure("layers must be a list of tables")

    layers: list[Layer] = []
    for idx, raw_layer in enumerate(raw_layers):
        if not isinstance(raw_layer, dict):
            raise ValidationFailure(f"layer at index {idx} must be a table")

        name = raw_layer.get("name")
        if not isinstance(name, str) or not name:
            raise ValidationFailure(f"layer at index {idx} missing valid name")

        paths = raw_layer.get("paths", [])
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise ValidationFailure(f"layer '{name}' paths must be a list of strings")

        may_import = raw_layer.get("may_import", [])
        if not isinstance(may_import, list) or not all(isinstance(m, str) for m in may_import):
            raise ValidationFailure(f"layer '{name}' may_import must be a list of strings")

        forbidden = raw_layer.get("forbidden", [])
        if not isinstance(forbidden, list) or not all(isinstance(f, str) for f in forbidden):
            raise ValidationFailure(f"layer '{name}' forbidden must be a list of strings")

        layers.append(
            Layer(
                name=name,
                paths=tuple(paths),
                may_import=frozenset(may_import),
                forbidden=frozenset(forbidden),
            )
        )

    raw_forbidden = data.get("forbidden_imports", {})
    if not isinstance(raw_forbidden, dict):
        raise ValidationFailure("forbidden_imports must be a table")

    patterns = raw_forbidden.get("patterns", [])
    allowed_in = raw_forbidden.get("allowed_in", [])
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise ValidationFailure("forbidden_imports.patterns must be a list of strings")
    if not isinstance(allowed_in, list) or not all(isinstance(a, str) for a in allowed_in):
        raise ValidationFailure("forbidden_imports.allowed_in must be a list of strings")

    raw_cycles = data.get("cycles", {})
    if not isinstance(raw_cycles, dict):
        raise ValidationFailure("cycles must be a table")
    forbid_cycles = bool(raw_cycles.get("forbid", True))

    raw_conf = data.get("confidentiality", {})
    if not isinstance(raw_conf, dict):
        raise ValidationFailure("confidentiality must be a table")

    cred_types = raw_conf.get("credential_types", [])
    cred_pats = raw_conf.get("credential_name_patterns", [])
    sinks = raw_conf.get("sinks", [])
    if not isinstance(cred_types, list) or not all(isinstance(c, str) for c in cred_types):
        raise ValidationFailure("confidentiality.credential_types must be a list of strings")
    if not isinstance(cred_pats, list) or not all(isinstance(c, str) for c in cred_pats):
        raise ValidationFailure("confidentiality.credential_name_patterns must be a list of strings")
    if not isinstance(sinks, list) or not all(isinstance(s, str) for s in sinks):
        raise ValidationFailure("confidentiality.sinks must be a list of strings")

    return ArchitectureRules(
        layers=tuple(layers),
        forbidden_import_patterns=tuple(patterns),
        forbidden_import_allowed_in=tuple(allowed_in),
        forbid_cycles=forbid_cycles,
        credential_types=frozenset(cred_types),
        credential_name_patterns=tuple(cred_pats),
        sinks=frozenset(sinks),
    )


def merge_adr_enforce(rules: ArchitectureRules, enforce: EnforceRules) -> ArchitectureRules:
    """Merge forbidden imports defined in architecture decision records into architecture rules."""
    combined_patterns = tuple(
        sorted(set(rules.forbidden_import_patterns) | set(enforce.forbidden_imports))
    )
    return ArchitectureRules(
        layers=rules.layers,
        forbidden_import_patterns=combined_patterns,
        forbidden_import_allowed_in=rules.forbidden_import_allowed_in,
        forbid_cycles=rules.forbid_cycles,
        credential_types=rules.credential_types,
        credential_name_patterns=rules.credential_name_patterns,
        sinks=rules.sinks,
    )


def layer_of(file: str, rules: ArchitectureRules) -> Layer | None:
    """Determine the architectural layer for a file path.

    Matching uses PurePosixPath.match with standard glob pattern support including `**` wildcards.
    Files are evaluated against layers in sequential declaration order, and the first matching
    layer is returned. Paths are normalized to POSIX forward slashes. If no layer matches, None
    is returned.
    """
    norm_posix = file.replace("\\", "/").strip().lstrip("./")
    posix_path = PurePosixPath(norm_posix)

    # Prepare alternative path representations (with or without backend/ prefix)
    alt_paths = [posix_path]
    if norm_posix.startswith("backend/"):
        alt_paths.append(PurePosixPath(norm_posix.removeprefix("backend/")))
    else:
        alt_paths.append(PurePosixPath(f"backend/{norm_posix}"))

    for layer in rules.layers:
        for pattern in layer.paths:
            for p in alt_paths:
                if p.match(pattern):
                    return layer

    return None


def check_layers(
    graph: CodeGraph,
    rules: ArchitectureRules,
    changed_files: Collection[str] | None = None,
) -> list[Finding]:
    """Check repository imports against architectural layer dependency rules."""
    findings: list[Finding] = []
    file_imports = graph.file_import_graph()

    for src_file, targets in file_imports.items():
        if changed_files is not None and src_file not in changed_files:
            continue

        src_layer = layer_of(src_file, rules)
        if src_layer is None:
            continue

        for tgt_file in targets:
            dst_layer = layer_of(tgt_file, rules)
            if dst_layer is None:
                continue

            is_forbidden = dst_layer.name in src_layer.forbidden
            is_allowed = (
                dst_layer.name == src_layer.name or dst_layer.name in src_layer.may_import
            ) and not is_forbidden

            if not is_allowed:
                msg = f"{src_layer.name} must not import {dst_layer.name} ({tgt_file})"
                fp = make_fingerprint(GateId.G0, "ARCH_LAYER", src_file, msg)
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.HIGH,
                        rule_id="ARCH_LAYER",
                        file=src_file,
                        message=msg,
                        evidence=f"import {src_file} -> {tgt_file}",
                        fingerprint=fp,
                    )
                )

    return findings


def _is_allowed_in(file: str, allowed_in: Sequence[str]) -> bool:
    """Return True if file matches any path or pattern in allowed_in."""
    norm_file = file.replace("\\", "/").strip().lstrip("./")
    posix_path = PurePosixPath(norm_file)
    alt_paths = [posix_path]
    if norm_file.startswith("backend/"):
        alt_paths.append(PurePosixPath(norm_file.removeprefix("backend/")))
    else:
        alt_paths.append(PurePosixPath(f"backend/{norm_file}"))

    for pattern in allowed_in:
        for p in alt_paths:
            if p.match(pattern) or norm_file == pattern or norm_file.endswith("/" + pattern):
                return True
    return False


def check_forbidden_imports(sources: Mapping[str, str], rules: ArchitectureRules) -> list[Finding]:
    """Inspect Python AST for forbidden imports and calls matching prohibited patterns."""
    findings: list[Finding] = []
    patterns = rules.forbidden_import_patterns

    if not patterns:
        return findings

    for file, source in sources.items():
        if _is_allowed_in(file, rules.forbidden_import_allowed_in):
            continue

        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue

        for node in ast.walk(tree):
            matched_pat: str | None = None

            if isinstance(node, ast.Import):
                for alias in node.names:
                    for pat in patterns:
                        if alias.name == pat or alias.name.startswith(pat + "."):
                            matched_pat = pat
                            break
                    if matched_pat:
                        break

            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for pat in patterns:
                    if mod == pat or mod.startswith(pat + "."):
                        matched_pat = pat
                        break
                if not matched_pat:
                    for alias in node.names:
                        full_name = f"{mod}.{alias.name}" if mod else alias.name
                        for pat in patterns:
                            if full_name == pat or full_name.startswith(pat + "."):
                                matched_pat = pat
                                break
                        if matched_pat:
                            break

            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                call_str = ast.unparse(node.func)
                for pat in patterns:
                    if call_str == pat or call_str.startswith(pat + "."):
                        matched_pat = pat
                        break

            if matched_pat is not None:
                lineno = getattr(node, "lineno", None)
                msg = f"forbidden import '{matched_pat}'"
                fp = make_fingerprint(GateId.G0, "ARCH_FORBIDDEN_IMPORT", file, msg)
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.HIGH,
                        rule_id="ARCH_FORBIDDEN_IMPORT",
                        file=file,
                        line=lineno,
                        message=msg,
                        evidence=f"line {lineno}: prohibited use of {matched_pat}",
                        fingerprint=fp,
                    )
                )

    return findings


def find_import_cycles(file_graph: Mapping[str, frozenset[str]]) -> list[tuple[str, ...]]:
    """Compute all import cycles (SCCs with size > 1 or self-imports) using iterative Tarjan algorithm."""
    index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    in_stack: set[str] = set()
    cycles: list[tuple[str, ...]] = []

    all_nodes = set(file_graph.keys())
    for targets in file_graph.values():
        all_nodes.update(targets)

    for start_node in sorted(all_nodes):
        if start_node in indices:
            continue

        call_stack: list[tuple[str, list[str], int]] = [
            (start_node, sorted(file_graph.get(start_node, ())), 0)
        ]
        indices[start_node] = index
        lowlinks[start_node] = index
        index += 1
        stack.append(start_node)
        in_stack.add(start_node)

        while call_stack:
            v, neighbors, n_idx = call_stack[-1]
            if n_idx < len(neighbors):
                w = neighbors[n_idx]
                call_stack[-1] = (v, neighbors, n_idx + 1)
                if w not in indices:
                    indices[w] = index
                    lowlinks[w] = index
                    index += 1
                    stack.append(w)
                    in_stack.add(w)
                    call_stack.append((w, sorted(file_graph.get(w, ())), 0))
                elif w in in_stack:
                    lowlinks[v] = min(lowlinks[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent, _, _ = call_stack[-1]
                    lowlinks[parent] = min(lowlinks[parent], lowlinks[v])

                if lowlinks[v] == indices[v]:
                    scc: list[str] = []
                    while True:
                        w = stack.pop()
                        in_stack.remove(w)
                        scc.append(w)
                        if w == v:
                            break
                    if len(scc) > 1:
                        cycles.append(tuple(sorted(scc)))
                    elif len(scc) == 1:
                        node_name = scc[0]
                        if node_name in file_graph.get(node_name, ()):
                            cycles.append((node_name,))

    return sorted(cycles, key=lambda c: (c[0], len(c)))


def check_cycles(
    graph: CodeGraph,
    rules: ArchitectureRules,
    changed_files: Collection[str] | None = None,
) -> list[Finding]:
    """Detect cyclic dependencies between repository files in code graph."""
    if not rules.forbid_cycles:
        return []

    file_graph = graph.file_import_graph()
    cycles = find_import_cycles(file_graph)

    if changed_files is not None:
        changed_set = set(changed_files)
        cycles = [c for c in cycles if any(f in changed_set for f in c)]

    findings: list[Finding] = []
    for cycle in cycles:
        cycle_str = " -> ".join(cycle) + f" -> {cycle[0]}"
        msg = f"import cycle detected: {cycle_str}"
        file_path = cycle[0]
        fp = make_fingerprint(GateId.G0, "ARCH_CYCLE", file_path, msg)
        findings.append(
            Finding(
                gate=GateId.G0,
                severity=Severity.HIGH,
                rule_id="ARCH_CYCLE",
                file=file_path,
                line=None,
                message=msg,
                evidence=cycle_str,
                fingerprint=fp,
            )
        )

    return findings


def _is_sink_call(node: ast.Call, sinks: frozenset[str]) -> bool:
    """Return True if call function chain starts with any sink identifier."""
    curr: ast.AST = node.func
    while isinstance(curr, ast.Attribute):
        curr = curr.value
    return isinstance(curr, ast.Name) and curr.id in sinks


def check_confidentiality(sources: Mapping[str, str], rules: ArchitectureRules) -> list[Finding]:
    """Detect credential variables, attributes, or secrets passed to logging and print sinks."""
    findings: list[Finding] = []

    compiled_pats = [
        re.compile(_WORD_BOUNDARY_PAT.format(pat=re.escape(p)), re.IGNORECASE)
        for p in rules.credential_name_patterns
    ]

    for file, source in sources.items():
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue

        # Inspect top-level statements and functions
        scopes: list[list[ast.stmt]] = []
        module_stmts: list[ast.stmt] = []
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scopes.append(stmt.body)
            else:
                module_stmts.append(stmt)
        if module_stmts:
            scopes.append(module_stmts)

        for scope_stmts in scopes:
            secret_vars: set[str] = set()

            # Pass 1: discover variables assigned or annotated from credential constructors
            for stmt in scope_stmts:
                if isinstance(stmt, ast.Assign):
                    if (
                        isinstance(stmt.value, ast.Call)
                        and isinstance(stmt.value.func, ast.Name)
                        and stmt.value.func.id in rules.credential_types
                    ):
                        for target in stmt.targets:
                            if isinstance(target, ast.Name):
                                secret_vars.add(target.id)
                elif isinstance(stmt, ast.AnnAssign):
                    has_call = (
                        isinstance(stmt.value, ast.Call)
                        and isinstance(stmt.value.func, ast.Name)
                        and stmt.value.func.id in rules.credential_types
                    )
                    has_ann = (
                        isinstance(stmt.annotation, ast.Name)
                        and stmt.annotation.id in rules.credential_types
                    )
                    if (has_call or has_ann) and isinstance(stmt.target, ast.Name):
                        secret_vars.add(stmt.target.id)

            # Pass 2: check sink calls in scope
            for stmt in scope_stmts:
                for node in ast.walk(stmt):
                    if not isinstance(node, ast.Call) or not _is_sink_call(node, rules.sinks):
                        continue

                    args_to_check = list(node.args) + [kw.value for kw in node.keywords]
                    found_secret = False

                    for arg in args_to_check:
                        for sub in ast.walk(arg):
                            ident: str | None = None
                            is_known_secret_var = False

                            if isinstance(sub, ast.Name):
                                ident = sub.id
                                if ident in secret_vars:
                                    is_known_secret_var = True
                            elif isinstance(sub, ast.Attribute):
                                ident = sub.attr

                            if ident is not None:
                                matched = is_known_secret_var
                                if not matched:
                                    matched = any(p.search(ident) is not None for p in compiled_pats)

                                if matched:
                                    msg = f"credential '{ident}' leaked to sink"
                                    fp = make_fingerprint(GateId.G0, "ARCH_SECRET_LOGGING", file, msg)
                                    findings.append(
                                        Finding(
                                            gate=GateId.G0,
                                            severity=Severity.HIGH,
                                            rule_id="ARCH_SECRET_LOGGING",
                                            file=file,
                                            line=node.lineno,
                                            message=msg,
                                            evidence=f"line {node.lineno}: sink call with {ident}",
                                            fingerprint=fp,
                                        )
                                    )
                                    found_secret = True
                                    break

                        if found_secret:
                            break

    return findings


def run_fitness(
    *,
    graph: CodeGraph | None,
    sources: Mapping[str, str],
    rules: ArchitectureRules,
    changed_files: Collection[str] | None = None,
) -> list[Finding]:
    """Execute all architectural fitness checks and return unified sorted findings."""
    findings: list[Finding] = []

    findings.extend(check_forbidden_imports(sources, rules))
    findings.extend(check_confidentiality(sources, rules))

    if graph is None:
        msg = "architecture layer and cycle checks skipped: no code graph available"
        fp = make_fingerprint(GateId.G0, "ARCH_SKIPPED_NO_MAP", None, msg)
        findings.append(
            Finding(
                gate=GateId.G0,
                severity=Severity.INFO,
                rule_id="ARCH_SKIPPED_NO_MAP",
                file=None,
                line=None,
                message=msg,
                evidence="graph is None",
                fingerprint=fp,
            )
        )
    else:
        findings.extend(check_layers(graph, rules, changed_files=changed_files))
        findings.extend(check_cycles(graph, rules, changed_files=changed_files))

    return sorted(findings, key=lambda f: (f.file or "", f.line or 0, f.rule_id))
