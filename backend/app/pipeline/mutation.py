"""AST Mutation Engine for the G2M verification pipeline gate.

Provides deterministic AST-level code mutation on changed lines, with round-robin
operator selection across operator queues to prevent starvation of smaller operators,
automatic exclusion of docstrings, type annotations, __all__ declarations, decorators,
`if TYPE_CHECKING:` guards, and test functions.
"""

from __future__ import annotations

import ast
import copy
import hashlib
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.codemap.blast_radius import Hunk
from app.pipeline.gates.g0_anticheat import is_test_file
from app.pipeline.globs import matches_any, normalize_repo_path

__all__ = [
    "OPERATORS",
    "Mutant",
    "changed_lines_from_hunks",
    "eligible_for_mutation",
    "generate_mutants",
    "mutation_score",
]

OPERATORS: Final[tuple[str, ...]] = (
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

_COMPARE_FLIP_MAP: Final[dict[type[ast.cmpop], type[ast.cmpop]]] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}

_IN_FLIP_MAP: Final[dict[type[ast.cmpop], type[ast.cmpop]]] = {
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}


@dataclass(frozen=True, slots=True)
class Mutant:
    """Represents a single deterministic AST mutation."""

    mutant_id: str
    file: str
    line: int
    operator: str
    description: str
    mutated_source: str


def mutation_score(killed: int, survived: int, timed_out: int) -> float:
    """Calculate the mutation score: (killed + timed_out) / total.

    Returns 1.0 if total is 0.
    """
    total = killed + survived + timed_out
    if total <= 0:
        return 1.0
    return float(killed + timed_out) / float(total)


def changed_lines_from_hunks(hunks: Sequence[Hunk], file: str) -> set[int]:
    """Collect all new-side line numbers for the specified file across diff hunks."""
    try:
        norm_file = normalize_repo_path(file)
    except Exception:
        norm_file = file.replace("\\", "/")

    lines: set[int] = set()
    for hunk in hunks:
        try:
            norm_hunk_file = normalize_repo_path(hunk.file)
        except Exception:
            norm_hunk_file = hunk.file.replace("\\", "/")

        if (norm_hunk_file == norm_file or hunk.file == file) and hunk.start <= hunk.end:
            lines.update(range(hunk.start, hunk.end + 1))
    return lines


def eligible_for_mutation(path: str, protected: Sequence[str]) -> bool:
    """Determine whether a repository path is eligible for AST mutation testing.

    Conditions for eligibility:
    - Must end with `.py` (case-insensitive).
    - Must not be a test file (`is_test_file`).
    - Must not match any protected glob pattern (`matches_any`).
    - Must not be under a `migrations/` directory.
    - Must not be an `__init__.py` with no executable code (empty, docstring-only, or pass-only).
    """
    try:
        norm = normalize_repo_path(path)
    except Exception:
        norm = path.replace("\\", "/")

    # Must be a Python file
    if not norm.lower().endswith(".py"):
        return False

    # Exclude test files
    if is_test_file(norm):
        return False

    # Exclude protected paths
    if matches_any(norm, protected):
        return False

    # Exclude migrations
    parts = norm.lower().split("/")
    if any(part == "migrations" for part in parts):
        return False

    # Exclude __init__.py with no code
    filename = Path(norm).name.lower()
    if filename == "__init__.py":
        p = Path(path)
        if not p.is_file():
            p = Path(norm)
        if not p.is_file():
            return False
        try:
            content = p.read_text(encoding="utf-8")
            tree = ast.parse(content)
            has_code = False
            for stmt in tree.body:
                if (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    continue
                if isinstance(stmt, ast.Pass):
                    continue
                has_code = True
                break
            if not has_code:
                return False
        except Exception:
            return False

    return True


def _is_str_literal(node: ast.AST) -> bool:
    """Check if node is an AST string constant literal."""
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_type_checking(test: ast.AST) -> bool:
    """Check if condition is `TYPE_CHECKING` or `typing.TYPE_CHECKING`."""
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
        and test.value.id == "typing"
    )


def _find_exclusions(tree: ast.AST) -> set[int]:
    """Identify object ids of AST nodes that must not be mutated.

    Excludes:
    - Docstrings (module, class, function, or expression statement string literals).
    - Type annotations (AnnAssign.annotation, function argument annotations, return annotations).
    - `__all__` assignments (target and value).
    - Decorators (function and class decorators).
    - `if TYPE_CHECKING:` blocks.
    - Functions named `test_*`.
    """
    excluded: set[int] = set()

    def exclude_subtree(n: ast.AST) -> None:
        for desc in ast.walk(n):
            excluded.add(id(desc))

    # Module-level docstring
    if isinstance(tree, ast.Module) and tree.body:
        first_stmt = tree.body[0]
        if (
            isinstance(first_stmt, ast.Expr)
            and isinstance(first_stmt.value, ast.Constant)
            and isinstance(first_stmt.value.value, str)
        ):
            exclude_subtree(first_stmt)

    for node in ast.walk(tree):
        # Exclude statement-level standalone string literals (docstrings/comments)
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            exclude_subtree(node)

        # Functions
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                exclude_subtree(node)
                continue
            if node.body:
                first = node.body[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    exclude_subtree(first)
            for dec in node.decorator_list:
                exclude_subtree(dec)
            if node.returns:
                exclude_subtree(node.returns)
            for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                if arg.annotation:
                    exclude_subtree(arg.annotation)
            if node.args.vararg and node.args.vararg.annotation:
                exclude_subtree(node.args.vararg.annotation)
            if node.args.kwarg and node.args.kwarg.annotation:
                exclude_subtree(node.args.kwarg.annotation)
            for tp in getattr(node, "type_params", []):
                exclude_subtree(tp)

        # Classes
        elif isinstance(node, ast.ClassDef):
            if node.body:
                first = node.body[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    exclude_subtree(first)
            for dec in node.decorator_list:
                exclude_subtree(dec)
            for tp in getattr(node, "type_params", []):
                exclude_subtree(tp)

        # AnnAssign type annotations and __all__
        elif isinstance(node, ast.AnnAssign):
            exclude_subtree(node.annotation)
            if isinstance(node.target, ast.Name) and node.target.id == "__all__":
                exclude_subtree(node)

        # Assign / AugAssign __all__
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                exclude_subtree(node)
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "__all__":
                exclude_subtree(node)

        # if TYPE_CHECKING:
        elif isinstance(node, ast.If):
            if _is_type_checking(node.test):
                exclude_subtree(node)

    return excluded


class _MutationTransformer(ast.NodeTransformer):
    """Applies a single mutation operation to the node matching target_id."""

    def __init__(
        self,
        target_id: int,
        operator: str,
        op_idx: int | None,
    ) -> None:
        self.target_id = target_id
        self.operator = operator
        self.op_idx = op_idx
        self.applied = False

    def visit(self, node: ast.AST) -> ast.AST:
        node_id = getattr(node, "_node_id", None)
        if node_id == self.target_id and not self.applied:
            self.applied = True
            return self._apply_mutation(node)
        return self.generic_visit(node)

    def _apply_mutation(self, node: ast.AST) -> ast.AST:
        if self.operator == "compare_flip" and isinstance(node, ast.Compare) and self.op_idx is not None:
            curr_op = node.ops[self.op_idx]
            flip_cls = _COMPARE_FLIP_MAP[type(curr_op)]
            new_ops = list(node.ops)
            new_ops[self.op_idx] = flip_cls()
            return ast.copy_location(
                ast.Compare(left=node.left, ops=new_ops, comparators=node.comparators),
                node,
            )

        if self.operator == "in_flip" and isinstance(node, ast.Compare) and self.op_idx is not None:
            curr_op = node.ops[self.op_idx]
            flip_cls = _IN_FLIP_MAP[type(curr_op)]
            new_ops = list(node.ops)
            new_ops[self.op_idx] = flip_cls()
            return ast.copy_location(
                ast.Compare(left=node.left, ops=new_ops, comparators=node.comparators),
                node,
            )

        if self.operator == "bool_negate" and isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return ast.copy_location(ast.Constant(value=not node.value), node)

        if self.operator == "bool_op_swap" and isinstance(node, ast.BoolOp):
            swap_op: ast.boolop = ast.Or() if isinstance(node.op, ast.And) else ast.And()
            return ast.copy_location(ast.BoolOp(op=swap_op, values=node.values), node)

        if self.operator == "const_change" and isinstance(node, ast.Constant):
            if isinstance(node.value, int) and not isinstance(node.value, bool):
                return ast.copy_location(ast.Constant(value=node.value + 1), node)
            if isinstance(node.value, float):
                return ast.copy_location(ast.Constant(value=node.value + 1.0), node)
            if isinstance(node.value, str) and len(node.value) > 0:
                return ast.copy_location(ast.Constant(value="XX" + node.value), node)
            return node

        if self.operator == "arith_swap" and isinstance(node, ast.BinOp):
            arith_op: ast.operator
            if isinstance(node.op, ast.Add):
                arith_op = ast.Sub()
            elif isinstance(node.op, ast.Sub):
                arith_op = ast.Add()
            elif isinstance(node.op, ast.Mult):
                arith_op = ast.Div()
            elif isinstance(node.op, (ast.Div, ast.FloorDiv)):
                arith_op = ast.Mult()
            else:
                return node
            return ast.copy_location(ast.BinOp(left=node.left, op=arith_op, right=node.right), node)

        if self.operator == "return_none" and isinstance(node, ast.Return):
            return ast.copy_location(ast.Return(value=ast.Constant(value=None)), node)

        if self.operator == "if_false" and isinstance(node, ast.If):
            return ast.copy_location(
                ast.If(test=ast.Constant(value=False), body=node.body, orelse=node.orelse),
                node,
            )

        if self.operator == "call_remove" and isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            return ast.copy_location(ast.Pass(), node)

        return node


def _create_mutant(
    tree: ast.AST,
    orig_unparsed: str,
    file: str,
    line: int,
    col: int,
    operator: str,
    target_node_id: int,
    op_idx: int | None,
) -> Mutant | None:
    """Synthesize a Mutant from an AST mutation, verifying that it parses and changes source."""
    copied_tree = copy.deepcopy(tree)
    transformer = _MutationTransformer(target_node_id, operator, op_idx)
    mutated_tree = transformer.visit(copied_tree)
    ast.fix_missing_locations(mutated_tree)

    mutated_source = ast.unparse(mutated_tree)
    if mutated_source == orig_unparsed:
        return None

    try:
        ast.parse(mutated_source)
    except SyntaxError:
        return None

    mutant_id = hashlib.sha256(f"{file}|{line}|{col}|{operator}".encode()).hexdigest()[:12]
    description = f"{operator}: mutate at line {line}, col {col}"

    return Mutant(
        mutant_id=mutant_id,
        file=file,
        line=line,
        operator=operator,
        description=description,
        mutated_source=mutated_source,
    )


def generate_mutants(
    source: str,
    file: str,
    changed_lines: Collection[int],
    *,
    max_per_file: int = 40,
    operators: Collection[str] = OPERATORS,
) -> list[Mutant]:
    """Generate deterministic AST mutants on changed lines of source code.

    Selection Algorithm:
    1. Parse source code into an AST; return [] immediately if a SyntaxError occurs.
    2. Collect excluded AST node IDs: docstrings, type annotations, `__all__` assignments,
       decorators, `if TYPE_CHECKING:` guards, and functions named `test_*`.
    3. Tag each AST node with a unique integer `_node_id`.
    4. Walk the AST and identify candidate mutation sites on lines in `changed_lines`:
       - `compare_flip`: flips `<`↔`<=`, `>`↔`>=`, `==`↔`!=`, `is`↔`is not`
       - `bool_negate`: negates boolean literals `True`↔`False`
       - `bool_op_swap`: swaps `and`↔`or`
       - `const_change`: ints (not bool) `n`→`n+1`, floats `x`→`x+1.0`, non-empty strings `s`→`"XX"+s`
       - `arith_swap`: swaps `+`↔`-` (unless string literal), `*`↔`/`, `//`↔`*`
       - `return_none`: replaces `return <expr>` with `return None` (unless already None)
       - `if_false`: replaces `if <cond>:` with `if False:` (unless already False)
       - `call_remove`: replaces expression-statement `f(x)` with `pass`
       - `in_flip`: swaps `in`↔`not in`
    5. For each candidate, deep-copy the AST, apply the mutation using `_MutationTransformer`,
       unparse with `ast.unparse`, and discard if identical to original or if invalid syntax.
    6. Group valid candidates into per-operator queues, sorted deterministically by
       `(line, col, mutant_id)`.
    7. Round-robin select candidates across operator queues up to `max_per_file` to ensure
       smaller operators (e.g. `compare_flip`) are not starved by high-frequency operators
       (e.g. `arith_swap`).
    8. Sort selected mutants by `(line, col, operator)` upon return.
    """
    if max_per_file <= 0:
        return []

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    changed_set = set(changed_lines)
    if not changed_set:
        return []

    orig_unparsed = ast.unparse(tree)
    excluded = _find_exclusions(tree)

    attr_node_id = "_node_id"
    for node_counter, n in enumerate(ast.walk(tree)):
        setattr(n, attr_node_id, node_counter)

    candidates: list[tuple[int, int, str, Mutant]] = []
    active_operators = set(operators)

    for node in ast.walk(tree):
        if id(node) in excluded:
            continue

        node_line = getattr(node, "lineno", None)
        if node_line is None:
            continue
        node_col = getattr(node, "col_offset", 0)
        node_id = int(getattr(node, "_node_id", -1))

        # 1. compare_flip and in_flip
        if isinstance(node, ast.Compare):
            for op_idx, cmp_op in enumerate(node.ops):
                if op_idx == 0:
                    op_line = node_line
                    op_col = node_col
                else:
                    comp = node.comparators[op_idx - 1]
                    op_line = getattr(comp, "lineno", node_line)
                    op_col = getattr(comp, "col_offset", node_col) + 1

                if op_line not in changed_set:
                    continue

                if "compare_flip" in active_operators and type(cmp_op) in _COMPARE_FLIP_MAP:
                    mut = _create_mutant(
                        tree, orig_unparsed, file, op_line, op_col, "compare_flip", node_id, op_idx
                    )
                    if mut is not None:
                        candidates.append((op_line, op_col, "compare_flip", mut))

                if "in_flip" in active_operators and type(cmp_op) in _IN_FLIP_MAP:
                    mut = _create_mutant(
                        tree, orig_unparsed, file, op_line, op_col, "in_flip", node_id, op_idx
                    )
                    if mut is not None:
                        candidates.append((op_line, op_col, "in_flip", mut))

        # 2. bool_negate
        if (
            "bool_negate" in active_operators
            and isinstance(node, ast.Constant)
            and isinstance(node.value, bool)
            and node_line in changed_set
        ):
            mut = _create_mutant(
                tree, orig_unparsed, file, node_line, node_col, "bool_negate", node_id, None
            )
            if mut is not None:
                candidates.append((node_line, node_col, "bool_negate", mut))

        # 3. bool_op_swap
        if (
            "bool_op_swap" in active_operators
            and isinstance(node, ast.BoolOp)
            and node_line in changed_set
        ):
            mut = _create_mutant(
                tree, orig_unparsed, file, node_line, node_col, "bool_op_swap", node_id, None
            )
            if mut is not None:
                candidates.append((node_line, node_col, "bool_op_swap", mut))

        # 4. const_change
        if "const_change" in active_operators and isinstance(node, ast.Constant):
            is_valid_const = (
                (isinstance(node.value, int) and not isinstance(node.value, bool))
                or isinstance(node.value, float)
                or (isinstance(node.value, str) and len(node.value) > 0)
            )
            if is_valid_const and node_line in changed_set:
                mut = _create_mutant(
                    tree, orig_unparsed, file, node_line, node_col, "const_change", node_id, None
                )
                if mut is not None:
                    candidates.append((node_line, node_col, "const_change", mut))

        # 5. arith_swap
        if "arith_swap" in active_operators and isinstance(node, ast.BinOp):
            is_valid_binop = False
            if isinstance(node.op, ast.Add):
                if not (_is_str_literal(node.left) or _is_str_literal(node.right)):
                    is_valid_binop = True
            elif isinstance(node.op, (ast.Sub, ast.Mult, ast.Div, ast.FloorDiv)):
                is_valid_binop = True

            if is_valid_binop and node_line in changed_set:
                mut = _create_mutant(
                    tree, orig_unparsed, file, node_line, node_col, "arith_swap", node_id, None
                )
                if mut is not None:
                    candidates.append((node_line, node_col, "arith_swap", mut))

        # 6. return_none
        if (
            "return_none" in active_operators
            and isinstance(node, ast.Return)
            and node.value is not None
            and not (isinstance(node.value, ast.Constant) and node.value.value is None)
            and node_line in changed_set
        ):
            mut = _create_mutant(
                tree, orig_unparsed, file, node_line, node_col, "return_none", node_id, None
            )
            if mut is not None:
                candidates.append((node_line, node_col, "return_none", mut))

        # 7. if_false
        if (
            "if_false" in active_operators
            and isinstance(node, ast.If)
            and not (isinstance(node.test, ast.Constant) and node.test.value is False)
            and node_line in changed_set
        ):
            mut = _create_mutant(
                tree, orig_unparsed, file, node_line, node_col, "if_false", node_id, None
            )
            if mut is not None:
                candidates.append((node_line, node_col, "if_false", mut))

        # 8. call_remove
        if (
            "call_remove" in active_operators
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and node_line in changed_set
        ):
            mut = _create_mutant(
                tree, orig_unparsed, file, node_line, node_col, "call_remove", node_id, None
            )
            if mut is not None:
                candidates.append((node_line, node_col, "call_remove", mut))

    # Partition candidates into operator queues in fixed OPERATORS order
    queues: dict[str, list[tuple[int, int, str, Mutant]]] = {
        op_name: [] for op_name in OPERATORS if op_name in active_operators
    }
    for cand in candidates:
        cand_op = cand[2]
        if cand_op in queues:
            queues[cand_op].append(cand)

    # Sort each operator queue deterministically by (line, col, mutant_id)
    for op_name in queues:
        queues[op_name].sort(key=lambda x: (x[0], x[1], x[3].mutant_id))

    # Round-robin selection across operator queues up to max_per_file
    selected: list[tuple[int, int, str, Mutant]] = []
    while len(selected) < max_per_file:
        added_in_round = False
        for op_name in OPERATORS:
            queue = queues.get(op_name)
            if queue:
                selected.append(queue.pop(0))
                added_in_round = True
                if len(selected) >= max_per_file:
                    break
        if not added_in_round:
            break

    # Sort selected mutants deterministically by (line, col, operator)
    selected.sort(key=lambda x: (x[0], x[1], x[2]))
    return [item[3] for item in selected]
