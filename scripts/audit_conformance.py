"""Audit conformance tool for Gladron Core master specification and ws-events.

This script extracts requirements from GLADRON_MASTER_SPEC.md and docs/ws-events.md,
manages docs/conformance.toml, validates that requirements have valid implementation
and test citations, and renders docs/CONFORMANCE_MATRIX.md.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from typing import Final, Sequence

VALID_STATUSES: Final[frozenset[str]] = frozenset(
    {"OK", "PARTIAL", "MISSING", "NA", "UNASSESSED"}
)


@dataclass(frozen=True, slots=True)
class Requirement:
    """A single specification requirement row."""

    id: str
    title: str
    status: str
    implemented_in: list[str]
    tests: list[str]
    note: str


def natural_sort_key(s: str) -> tuple[tuple[int, object], ...]:
    """Return a natural sort key where numeric sub-strings are compared as integers."""
    tokens = re.split(r"(\d+)", s)
    key_parts: list[tuple[int, object]] = []
    for t in tokens:
        if not t:
            continue
        if t.isdigit():
            key_parts.append((0, int(t)))
        else:
            key_parts.append((1, t))
    return tuple(key_parts)


def toml_escape_string(s: str) -> str:
    """Escape a Python string for emission into TOML basic string format."""
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return f'"{escaped}"'


def toml_format_array(arr: Sequence[str]) -> str:
    """Emit a Python sequence of strings as a TOML array."""
    if not arr:
        return "[]"
    escaped_items = [toml_escape_string(x) for x in arr]
    return f"[{', '.join(escaped_items)}]"


def dump_conformance_toml(reqs: Sequence[Requirement]) -> str:
    """Serialize a list of Requirements to TOML deterministically."""
    sorted_reqs = sorted(reqs, key=lambda r: natural_sort_key(r.id))
    lines: list[str] = [
        "# Conformance audit matrix for Gladron Core",
        "# Auto-extracted and manually verified per flash protocol.",
        "",
    ]
    for r in sorted_reqs:
        lines.append("[[requirement]]")
        lines.append(f"id = {toml_escape_string(r.id)}")
        lines.append(f"title = {toml_escape_string(r.title)}")
        lines.append(f"status = {toml_escape_string(r.status)}")
        lines.append(f"implemented_in = {toml_format_array(r.implemented_in)}")
        lines.append(f"tests = {toml_format_array(r.tests)}")
        lines.append(f"note = {toml_escape_string(r.note)}")
        lines.append("")
    return "\n".join(lines)


def load_conformance_toml(path: Path) -> list[Requirement]:
    """Parse existing docs/conformance.toml if present, returning empty list if absent."""
    if not path.is_file():
        return []
    content = path.read_text(encoding="utf-8")
    data = tomllib.loads(content)
    raw_reqs = data.get("requirement", [])
    result: list[Requirement] = []
    for raw in raw_reqs:
        req = Requirement(
            id=str(raw.get("id", "")).strip(),
            title=str(raw.get("title", "")).strip(),
            status=str(raw.get("status", "UNASSESSED")).strip(),
            implemented_in=[str(x).strip() for x in raw.get("implemented_in", [])],
            tests=[str(x).strip() for x in raw.get("tests", [])],
            note=str(raw.get("note", "")).strip(),
        )
        if req.id:
            result.append(req)
    return result


def extract_requirements(
    spec_path: Path,
    events_path: Path,
) -> list[tuple[str, str]]:
    """Extract requirement IDs and raw titles from the master spec and ws-events docs."""
    spec_text = spec_path.read_text(encoding="utf-8")
    extracted: list[tuple[str, str]] = []

    # 1. Numbered Headings (e.g. ## 0. Glossary, ### 9.3 Trusted vs Worker Map)
    heading_re = re.compile(r"^(#{2,3})\s+(\d+(?:\.\d+)*)\.?\s+(.+)$")
    for line in spec_text.splitlines():
        m = heading_re.match(line)
        if m:
            num = m.group(2)
            raw_title = line.lstrip("# ").strip()
            extracted.append((f"S{num}", raw_title[:120]))

    # 2. Section 20 Security Threat Matrix Rows (T1–T14)
    t_re = re.compile(r"^\|\s*\*\*T(\d+)\s*([^*]*)\*\*(.*?)\|\s*(.*?)\|")
    for line in spec_text.splitlines():
        m = t_re.match(line)
        if m:
            t_num = m.group(1)
            raw_title = line.split("|")[1].strip()
            extracted.append((f"T{t_num}", raw_title[:120]))

    # 3. Section 26.1 Rules F1–F14 Bullets
    f_re = re.compile(r"^-\s+\*\*F(\d+)\s+([^*]+)\*\*(.*)")
    for line in spec_text.splitlines():
        m = f_re.match(line)
        if m:
            f_num = m.group(1)
            raw_title = line.lstrip("-* ").strip()
            extracted.append((f"F{f_num}", raw_title[:120]))

    # 4. Section 15 Gate Rows (P0, G0–G8, 13 gates total)
    gate_re = re.compile(r"^\|\s*\*\*(P0|G\d+[MR]?)\b\s*([^*]*)\*\*(.*?)\|")
    for line in spec_text.splitlines():
        m = gate_re.match(line)
        if m:
            gid = m.group(1)
            raw_title = line.split("|")[1].strip()
            extracted.append((gid, raw_title[:120]))

    # 5. docs/ws-events.md (21 registered event payload types)
    if events_path.is_file():
        events_text = events_path.read_text(encoding="utf-8")
        in_registered_section = False
        for line in events_text.splitlines():
            s = line.strip()
            if "## 3. Registered Event Payloads" in s:
                in_registered_section = True
                continue
            if in_registered_section and s.startswith("## ") and not s.startswith("### "):
                break
            if in_registered_section and s.startswith("### `") and s.endswith("`"):
                event_name = s[5:-1].strip()
                extracted.append((f"E:{event_name}", s[4:].strip()[:120]))

    return extracted


def extract_command(
    spec_path: Path,
    events_path: Path,
    conformance_path: Path,
) -> int:
    """Extract requirements from spec and merge into conformance.toml preserving manual entries."""
    extracted = extract_requirements(spec_path, events_path)
    existing_list = load_conformance_toml(conformance_path)
    existing_map = {r.id: r for r in existing_list}

    merged_reqs: list[Requirement] = []
    seen_ids: set[str] = set()

    for req_id, title in extracted:
        if req_id in seen_ids:
            continue
        seen_ids.add(req_id)
        if req_id in existing_map:
            # Preserve existing row byte-for-byte in data
            merged_reqs.append(existing_map[req_id])
        else:
            merged_reqs.append(
                Requirement(
                    id=req_id,
                    title=title,
                    status="UNASSESSED",
                    implemented_in=[],
                    tests=[],
                    note="",
                )
            )

    # Any custom manual rows that exist but weren't in the spec extraction can be retained or preserved
    for req in existing_list:
        if req.id not in seen_ids:
            merged_reqs.append(req)
            seen_ids.add(req.id)

    toml_output = dump_conformance_toml(merged_reqs)
    conformance_path.parent.mkdir(parents=True, exist_ok=True)
    conformance_path.write_text(toml_output, encoding="utf-8", newline="\n")
    print(f"Updated {conformance_path} with {len(merged_reqs)} requirements.")
    return 0


def collect_pytest_node_ids(
    repo_root: Path,
    collect_file: Path | None = None,
) -> set[str]:
    """Retrieve collected pytest test node IDs via collect-file or subprocess invocation."""
    if collect_file is not None and collect_file.is_file():
        raw_text = collect_file.read_text(encoding="utf-8")
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        return set(lines)

    # Look for the dedicated virtual environment with all test runner dependencies
    backend_dir = repo_root / "backend"
    win_python = backend_dir / ".venv" / "Scripts" / "python.exe"
    posix_python = backend_dir / ".venv" / "bin" / "python"

    python_bin = win_python if win_python.is_file() else (posix_python if posix_python.is_file() else sys.executable)
    cmd = [
        str(python_bin),
        "-m",
        "pytest",
        "backend/tests",
        "--collect-only",
        "-q",
        "-o",
        "addopts=",
    ]

    try:
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
    except Exception as exc:
        print(f"Warning: pytest collection failed: {exc}", file=sys.stderr)
        return set()

    if proc.returncode != 0:
        print(f"Warning: pytest collection returned {proc.returncode}:\n{proc.stderr}", file=sys.stderr)

    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def validate_conformance(
    reqs: Sequence[Requirement],
    expected_ids: set[str],
    repo_root: Path,
    collected_tests: set[str],
) -> tuple[list[str], dict[str, int], list[Requirement]]:
    """Validate conformance requirements against spec IDs and repository evidence."""
    problems: list[str] = []
    counts: dict[str, int] = {
        "OK": 0,
        "PARTIAL": 0,
        "MISSING": 0,
        "NA": 0,
        "UNASSESSED": 0,
    }
    incomplete_rows: list[Requirement] = []

    req_map: dict[str, Requirement] = {r.id: r for r in reqs}
    toml_ids = set(req_map.keys())

    # 1. Missing IDs (derived from spec but not present in TOML)
    for missing_id in sorted(expected_ids - toml_ids, key=natural_sort_key):
        problems.append(f"Missing requirement in TOML: {missing_id}")

    # 2. Orphan IDs (in TOML but not derived from spec)
    for orphan_id in sorted(toml_ids - expected_ids, key=natural_sort_key):
        problems.append(f"Orphan requirement in TOML: {orphan_id}")

    collected_names = {item.split("::")[-1] for item in collected_tests if "::" in item}

    # 3. Validate each requirement row
    for r in sorted(reqs, key=lambda x: natural_sort_key(x.id)):
        if r.status not in VALID_STATUSES:
            problems.append(f"Invalid status '{r.status}' for requirement {r.id}")
            continue

        counts[r.status] = counts.get(r.status, 0) + 1

        if r.status in ("PARTIAL", "MISSING"):
            incomplete_rows.append(r)
            if not r.note.strip():
                problems.append(f"Requirement {r.id} ({r.status}) requires a non-empty note")

        elif r.status == "NA":
            if len(r.note.strip()) < 20:
                problems.append(
                    f"Requirement {r.id} (NA) requires a note of at least 20 characters (got {len(r.note.strip())})"
                )

        elif r.status == "OK":
            if not r.implemented_in:
                problems.append(f"Requirement {r.id} (OK) requires at least one implemented_in path")
            else:
                for impl_path in r.implemented_in:
                    full_impl = repo_root / impl_path
                    if not full_impl.exists():
                        problems.append(
                            f"Requirement {r.id} (OK) references nonexistent implemented_in path: {impl_path}"
                        )

            if not r.tests:
                problems.append(f"Requirement {r.id} (OK) requires at least one tests entry")
            else:
                for test_entry in r.tests:
                    if "::" in test_entry:
                        file_part, test_name = test_entry.split("::", 1)
                        full_test_file = repo_root / file_part
                        if not full_test_file.is_file():
                            problems.append(
                                f"Requirement {r.id} (OK) references nonexistent test file: {file_part}"
                            )
                        elif collected_tests and test_name not in collected_names:
                            # Also check if exact node id or ends with test_name
                            target_suffix = f"::{test_name}"
                            has_match = any(c.endswith(target_suffix) for c in collected_tests)
                            if not has_match:
                                problems.append(
                                    f"Requirement {r.id} (OK) references test '{test_entry}' which was not collected by pytest"
                                )
                    else:
                        full_test_file = repo_root / test_entry
                        if not full_test_file.is_file():
                            problems.append(
                                f"Requirement {r.id} (OK) references nonexistent test file: {test_entry}"
                            )

    return problems, counts, incomplete_rows


def render_matrix(
    reqs: Sequence[Requirement],
    counts: dict[str, int],
    incomplete_rows: Sequence[Requirement],
) -> str:
    """Render docs/CONFORMANCE_MATRIX.md markdown content deterministically."""
    sorted_reqs = sorted(reqs, key=lambda r: natural_sort_key(r.id))
    lines: list[str] = [
        "# Gladron Core Specification Conformance Matrix",
        "",
        "This matrix tracks implementation and verification coverage for all requirements",
        "defined in `GLADRON_MASTER_SPEC.md` and `docs/ws-events.md`.",
        "",
        "| Requirement | Implemented in | Test | Status |",
        "| :--- | :--- | :--- | :--- |",
    ]

    for r in sorted_reqs:
        clean_title = r.title.replace("|", "\\|")
        req_cell = f"**{r.id}**: {clean_title}" if clean_title else f"**{r.id}**"

        if r.implemented_in:
            impl_cell = ", ".join(f"`{p}`" for p in r.implemented_in)
        else:
            impl_cell = "-"

        if r.tests:
            test_cell = ", ".join(f"`{t}`" for t in r.tests)
        else:
            test_cell = "-"

        lines.append(f"| {req_cell} | {impl_cell} | {test_cell} | {r.status} |")

    lines.append("")
    lines.append("## Summary")
    lines.append("")
    lines.append("| Status | Count |")
    lines.append("| :--- | :--- |")
    lines.append(f"| OK | {counts.get('OK', 0)} |")
    lines.append(f"| PARTIAL | {counts.get('PARTIAL', 0)} |")
    lines.append(f"| MISSING | {counts.get('MISSING', 0)} |")
    lines.append(f"| NA | {counts.get('NA', 0)} |")
    lines.append(f"| UNASSESSED | {counts.get('UNASSESSED', 0)} |")
    lines.append(f"| **Total** | **{len(reqs)}** |")
    lines.append("")

    lines.append("## Incomplete Requirements")
    lines.append("")
    if not incomplete_rows:
        lines.append("No incomplete requirements.")
    else:
        for inc in incomplete_rows:
            lines.append(f"- **{inc.id}** ({inc.status}): {inc.note}")

    lines.append("")
    return "\n".join(lines)


def check_command(
    spec_path: Path,
    events_path: Path,
    conformance_path: Path,
    matrix_path: Path,
    repo_root: Path,
    collect_file: Path | None = None,
) -> int:
    """Validate conformance.toml and render CONFORMANCE_MATRIX.md, exiting 0 on clean pass."""
    if not conformance_path.is_file():
        print(f"Error: Conformance file not found: {conformance_path}", file=sys.stderr)
        return 1

    extracted = extract_requirements(spec_path, events_path)
    expected_ids = {req_id for req_id, _ in extracted}
    reqs = load_conformance_toml(conformance_path)
    collected_tests = collect_pytest_node_ids(repo_root, collect_file)

    problems, counts, incomplete_rows = validate_conformance(
        reqs=reqs,
        expected_ids=expected_ids,
        repo_root=repo_root,
        collected_tests=collected_tests,
    )

    # Render matrix deterministically
    matrix_content = render_matrix(reqs, counts, incomplete_rows)
    matrix_path.parent.mkdir(parents=True, exist_ok=True)
    matrix_path.write_text(matrix_content, encoding="utf-8", newline="\n")
    print(f"Rendered {matrix_path}")

    # Determine exit status: 0 only if no MISSING, no UNASSESSED, and no validation problems
    has_missing = counts.get("MISSING", 0) > 0
    has_unassessed = counts.get("UNASSESSED", 0) > 0

    if problems or has_missing or has_unassessed:
        if has_missing:
            problems.append(f"Found {counts.get('MISSING', 0)} MISSING requirement(s)")
        if has_unassessed:
            problems.append(f"Found {counts.get('UNASSESSED', 0)} UNASSESSED requirement(s)")

        for prob in problems:
            print(prob, file=sys.stderr)
        return 1

    print(
        f"Conformance check PASSED: {counts.get('OK', 0)} OK, {counts.get('PARTIAL', 0)} PARTIAL, "
        f"{counts.get('NA', 0)} NA across {len(reqs)} requirements."
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Main CLI entrypoint for audit_conformance."""
    parser = argparse.ArgumentParser(description="Audit master specification conformance.")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # extract subcommand
    extract_parser = subparsers.add_parser("extract", help="Extract requirements from spec into TOML.")
    extract_parser.add_argument("--spec", type=Path, default=Path("GLADRON_MASTER_SPEC.md"), help="Spec path.")
    extract_parser.add_argument("--events", type=Path, default=Path("docs/ws-events.md"), help="ws-events path.")
    extract_parser.add_argument("--conformance", type=Path, default=Path("docs/conformance.toml"), help="TOML path.")

    # check subcommand
    check_parser = subparsers.add_parser("check", help="Validate conformance.toml and render matrix.")
    check_parser.add_argument("--spec", type=Path, default=Path("GLADRON_MASTER_SPEC.md"), help="Spec path.")
    check_parser.add_argument("--events", type=Path, default=Path("docs/ws-events.md"), help="ws-events path.")
    check_parser.add_argument("--conformance", type=Path, default=Path("docs/conformance.toml"), help="TOML path.")
    check_parser.add_argument("--matrix", type=Path, default=Path("docs/CONFORMANCE_MATRIX.md"), help="Matrix path.")
    check_parser.add_argument("--collect-file", type=Path, default=None, help="Collected pytest node IDs file.")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    repo_root = Path.cwd()

    if args.subcommand == "extract":
        spec_p = args.spec if args.spec.is_absolute() else (repo_root / args.spec)
        events_p = args.events if args.events.is_absolute() else (repo_root / args.events)
        conf_p = args.conformance if args.conformance.is_absolute() else (repo_root / args.conformance)
        return extract_command(spec_p, events_p, conf_p)

    if args.subcommand == "check":
        spec_p = args.spec if args.spec.is_absolute() else (repo_root / args.spec)
        events_p = args.events if args.events.is_absolute() else (repo_root / args.events)
        conf_p = args.conformance if args.conformance.is_absolute() else (repo_root / args.conformance)
        matrix_p = args.matrix if args.matrix.is_absolute() else (repo_root / args.matrix)
        coll_p = args.collect_file
        if coll_p is not None and not coll_p.is_absolute():
            coll_p = repo_root / coll_p
        return check_command(spec_p, events_p, conf_p, matrix_p, repo_root, coll_p)

    return 1


if __name__ == "__main__":
    sys.exit(main())
