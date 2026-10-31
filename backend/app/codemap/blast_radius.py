"""Blast radius calculator, diff hunk parser, and regression planner."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.provider import CodeGraph, EdgeKind, SymbolKind
from app.core.enums import ModuleStatus
from app.db.models_core import Module, ModuleFile

_HUNK_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True, slots=True)
class Hunk:
    """New-side line range in a modified file (inclusive, 1-based)."""

    file: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class BlastRadius:
    """Blast radius impact analysis of source code changes."""

    changed_symbols: frozenset[str]
    impacted_symbols: Mapping[str, int]
    impacted_files: frozenset[str]
    impacted_modules: frozenset[str]
    low_confidence: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RegressionPlan:
    """Regression test plan specifying which modules to execute and dirty state."""

    modules_to_run: tuple[str, ...]
    run_all_prior: bool
    dirty_modules: tuple[str, ...]
    reasons: tuple[str, ...]


def parse_diff_hunks(diff_text: str) -> list[Hunk]:
    """Parse git diff -U0 output into new-side line range hunks."""
    hunks: list[Hunk] = []
    current_file: str | None = None
    is_binary = False
    is_deleted = False

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            current_file = None
            is_binary = False
            is_deleted = False
            continue

        if line.startswith("Binary files "):
            is_binary = True
            continue

        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                is_deleted = True
                current_file = None
            elif target.startswith("b/"):
                current_file = target[2:].replace("\\", "/")
            else:
                current_file = target.replace("\\", "/")
            continue

        if line.startswith("@@ ") and current_file is not None and not is_binary and not is_deleted:
            match = _HUNK_HEADER_RE.match(line)
            if match:
                start = int(match.group(1))
                count_str = match.group(2)
                count = 1 if count_str is None else int(count_str)
                end = start if count == 0 else start + count - 1
                hunks.append(Hunk(file=current_file, start=start, end=end))

    return hunks


def parse_deleted_files(diff_text: str) -> list[str]:
    """Extract list of deleted files from git diff output."""
    deleted: list[str] = []
    old_file: str | None = None

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            old_file = None
            continue

        if line.startswith("--- "):
            old_target = line[4:].strip()
            if old_target != "/dev/null":
                if old_target.startswith("a/"):
                    old_file = old_target[2:].replace("\\", "/")
                else:
                    old_file = old_target.replace("\\", "/")
            continue

        if line.startswith("+++ /dev/null") and old_file is not None:
            if old_file not in deleted:
                deleted.append(old_file)
            old_file = None

    return deleted


def changed_symbols(graph: CodeGraph, hunks: Sequence[Hunk]) -> set[str]:
    """Identify symbols in code graph directly touched by modified hunks."""
    touched: set[str] = set()
    files_with_hunks = {h.file for h in hunks}

    for file in files_with_hunks:
        file_syms = graph.symbols_in_file(file)
        if not file_syms:
            continue

        resolved_syms = [s for s in file_syms if s.line_start is not None and s.line_end is not None]
        file_hunks = [h for h in hunks if h.file == file]

        if not resolved_syms:
            for s in file_syms:
                touched.add(s.id)
            continue

        has_non_file_syms = any(s.kind != SymbolKind.FILE for s in file_syms)

        for hunk in file_hunks:
            for sym in resolved_syms:
                if sym.kind == SymbolKind.FILE and has_non_file_syms:
                    continue

                if (
                    sym.line_start is not None
                    and sym.line_end is not None
                    and max(sym.line_start, hunk.start) <= min(sym.line_end, hunk.end)
                ):
                    touched.add(sym.id)

    return touched


def compute_blast_radius(
    *,
    graph: CodeGraph | None,
    hunks: Sequence[Hunk],
    deleted_files: Sequence[str],
    file_to_module: Mapping[str, str],
    current_module_id: str,
    depth: int = 3,
    stale: bool = False,
    max_low_confidence_share: float = 0.5,
) -> BlastRadius:
    """Compute impacted symbols, files, and modules based on graph reachability and change hunks."""
    if graph is None or stale:
        impacted_modules = frozenset(m for m in file_to_module.values() if m != current_module_id)
        return BlastRadius(
            changed_symbols=frozenset(),
            impacted_symbols={},
            impacted_files=frozenset(),
            impacted_modules=impacted_modules,
            low_confidence=True,
            reasons=("no usable map: run all",),
        )

    changed = changed_symbols(graph, hunks)
    impacted_sym_map = dict(graph.dependents(changed, depth=depth))
    for sid in changed:
        if sid not in impacted_sym_map:
            impacted_sym_map[sid] = 0

    impacted_files_set: set[str] = set()
    for sid in impacted_sym_map:
        sym = graph.symbols.get(sid)
        if sym is not None:
            impacted_files_set.add(sym.file)

    for h in hunks:
        impacted_files_set.add(h.file)

    for sid in changed:
        sym = graph.symbols.get(sid)
        if sym is not None and sym.kind == SymbolKind.FILE:
            for edge in graph.incoming(sid, kinds=[EdgeKind.IMPORTS]):
                src_sym = graph.symbols.get(edge.source)
                if src_sym is not None:
                    impacted_files_set.add(src_sym.file)

    import_graph = graph.file_import_graph()
    for del_f in deleted_files:
        for importer, imported_set in import_graph.items():
            if del_f in imported_set:
                impacted_files_set.add(importer)

    impacted_modules_set: set[str] = {
        file_to_module[f]
        for f in impacted_files_set
        if f in file_to_module and file_to_module[f] != current_module_id
    }

    low_conf = False
    reasons_list: list[str] = []

    if graph.low_confidence_share() > max_low_confidence_share:
        low_conf = True
        reasons_list.append("high low-confidence edge share: widening regression")

        reverse_import_graph: dict[str, set[str]] = {}
        for src_f, targets in import_graph.items():
            for tgt in targets:
                reverse_import_graph.setdefault(tgt, set()).add(src_f)

        queue: deque[tuple[str, int]] = deque((f, 0) for f in impacted_files_set)
        visited: set[str] = set(impacted_files_set)

        while queue:
            curr_f, curr_d = queue.popleft()
            if curr_d >= depth:
                continue
            for importer in reverse_import_graph.get(curr_f, set()):
                if importer not in visited:
                    visited.add(importer)
                    queue.append((importer, curr_d + 1))

        for f in visited:
            if f in file_to_module and file_to_module[f] != current_module_id:
                impacted_modules_set.add(file_to_module[f])

    touched_files = sorted({h.file for h in hunks} | set(deleted_files))
    for tf in touched_files:
        if tf not in file_to_module:
            low_conf = True
            reasons_list.append(f"unowned file touched: {tf}")

    return BlastRadius(
        changed_symbols=frozenset(changed),
        impacted_symbols=impacted_sym_map,
        impacted_files=frozenset(impacted_files_set),
        impacted_modules=frozenset(impacted_modules_set),
        low_confidence=low_conf,
        reasons=tuple(reasons_list),
    )


def plan_regression(
    radius: BlastRadius,
    *,
    passed_module_ids: Collection[str],
    milestone: bool = False,
) -> RegressionPlan:
    """Formulate regression test plan based on blast radius, passed modules, and milestone flags."""
    passed_set = set(passed_module_ids)
    dirty = tuple(sorted(set(radius.impacted_modules) & passed_set))
    run_all = radius.low_confidence or milestone

    if run_all:
        modules_to_run = tuple(sorted(passed_set))
        reasons_list = list(radius.reasons)
        if milestone and "milestone: run all prior" not in reasons_list:
            reasons_list.append("milestone: run all prior")
        reasons = tuple(reasons_list)
    else:
        modules_to_run = dirty
        reasons = tuple(radius.reasons)

    return RegressionPlan(
        modules_to_run=modules_to_run,
        run_all_prior=run_all,
        dirty_modules=dirty,
        reasons=reasons,
    )


def read_file_ownership(session_factory: sessionmaker[Session], project_id: str) -> dict[str, str]:
    """Retrieve mapping of repository file paths to owning module ID for PASSED/DIRTY modules."""
    with session_factory() as session:
        stmt = (
            select(ModuleFile.path, Module.id, Module.order_index)
            .join(Module, Module.id == ModuleFile.module_id)
            .where(
                Module.project_id == project_id,
                Module.status.in_((ModuleStatus.PASSED, ModuleStatus.DIRTY)),
            )
            .order_by(Module.order_index.asc())
        )
        rows = session.execute(stmt).all()
        ownership: dict[str, str] = {}
        for path, mod_id, _order_idx in rows:
            if path not in ownership:
                ownership[path] = mod_id
        return ownership
