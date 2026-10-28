"""Requirements generator from tech-lock.json."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

RUNTIME: Final[tuple[str, ...]] = (
    "fastapi",
    "uvicorn",
    "websockets",
    "pydantic",
    "sqlalchemy",
    "alembic",
    "httpx",
    "watchdog",
    "keyring",
    "windows-toasts",
    "pystray",
    "pillow",
    "mcp",
    "tree-sitter",
    "tree-sitter-python",
    "tree-sitter-typescript",
)

RUNTIME_EXTRA: Final[tuple[str, ...]] = (
    "playwright",
    "psutil",
    "packaging",
    "jsonschema",
)

DEV: Final[tuple[str, ...]] = (
    "pytest",
    "pytest-asyncio",
    "pytest-cov",
    "hypothesis",
    "coverage",
    "ruff",
    "mypy",
    "bandit",
    "pip-audit",
    "types-psutil",
)

GROUPS: Final[dict[str, tuple[str, ...]]] = {
    "runtime": RUNTIME,
    "runtime-extra": RUNTIME_EXTRA,
    "dev": DEV,
}


class LockError(Exception):
    """Raised when tech-lock reading or validation fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


def load_lock(path: Path) -> dict[str, object]:
    """Read and validate the tech-lock.json structure."""
    if not path.is_file():
        raise LockError(f"Lock file not found: {path}")

    try:
        content = path.read_text(encoding="utf-8")
        raw = json.loads(content)
    except json.JSONDecodeError as exc:
        raise LockError(f"Invalid JSON in {path}: {exc}") from exc
    except OSError as exc:
        raise LockError(f"Failed to read {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise LockError(f"Lock file root is not an object: {path}")

    components = raw.get("components")
    if not isinstance(components, list):
        raise LockError(f"Lock file lacks a 'components' list: {path}")

    return raw


def _canonical_name(name: str) -> str:
    return name.lower().replace("-", "_")


def pinned_versions(lock: Mapping[str, object], names: Sequence[str]) -> dict[str, str]:
    """Match requested component names against lock components and return pinned versions.

    Component id matching is case-insensitive and treats '_' and '-' as equal.
    Collects ALL problems before raising a single LockError listing every bad name.
    """
    raw_components = lock.get("components")
    if not isinstance(raw_components, list):
        raise LockError("Lock file lacks a 'components' list")

    comps_by_id: dict[str, dict[str, object]] = {}
    for item in raw_components:
        if isinstance(item, dict):
            comp_id = item.get("id")
            if isinstance(comp_id, str):
                comps_by_id[_canonical_name(comp_id)] = item

    results: dict[str, str] = {}
    problems: list[str] = []

    for name in names:
        key = _canonical_name(name)
        if key not in comps_by_id:
            problems.append(f"component '{name}' is missing from lock")
            continue

        comp = comps_by_id[key]
        status = comp.get("status")
        pinned = comp.get("pinned")

        is_unknown = status == "UNKNOWN"
        has_pin = isinstance(pinned, str) and bool(pinned.strip())

        if is_unknown and not has_pin:
            problems.append(f"component '{name}' has status UNKNOWN and no pinned version string")
        elif is_unknown:
            problems.append(f"component '{name}' has status UNKNOWN")
        elif not has_pin:
            problems.append(f"component '{name}' has no pinned string")
        else:
            results[name] = str(pinned).strip()

    if problems:
        raise LockError(f"Lock validation failed: {'; '.join(problems)}")

    return results


def render_requirements(group: str, pins: Mapping[str, str]) -> str:
    """Render requirements file content with header and sorted pins using LF only."""
    lines: list[str] = ["# GENERATED from tech-lock.json - do not edit"]
    for name, version in sorted(pins.items(), key=lambda item: item[0].lower()):
        lines.append(f"{name}=={version}")
    lines.append("")
    return "\n".join(lines)


def _write_atomic(target_path: Path, content: str) -> None:
    """Atomically write content to target_path using a temporary file and os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_file_str = tempfile.mkstemp(
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_file_str)
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp_path, target_path)
    except BaseException:
        if tmp_path.is_file():
            tmp_path.unlink(missing_ok=True)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    """Generate requirements-<group>.in from tech-lock.json."""
    parser = argparse.ArgumentParser(
        description="Generate requirements-<group>.in from tech-lock.json"
    )
    parser.add_argument(
        "--lock",
        default="tech-lock.json",
        help="Path to tech-lock.json (default: tech-lock.json)",
    )
    parser.add_argument(
        "--out-dir",
        default="backend",
        help="Target output directory (default: backend)",
    )
    parser.add_argument(
        "--group",
        action="append",
        dest="groups",
        help="Dependency group to generate (repeatable; default all groups)",
    )

    args = parser.parse_args(args=list(argv) if argv is not None else None)

    try:
        lock_path = Path(args.lock)
        out_dir = Path(args.out_dir)
        selected_groups: list[str] = (
            args.groups if args.groups is not None else list(GROUPS.keys())
        )

        for group in selected_groups:
            if group not in GROUPS:
                raise LockError(
                    f"Unknown group '{group}'; expected one of {list(GROUPS.keys())}"
                )

        lock_data = load_lock(lock_path)

        for group in selected_groups:
            names = GROUPS[group]
            pins = pinned_versions(lock_data, names)
            rendered = render_requirements(group, pins)
            out_file = out_dir / f"requirements-{group}.in"
            _write_atomic(out_file, rendered)
            print(str(out_file))

        return 0
    except LockError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
