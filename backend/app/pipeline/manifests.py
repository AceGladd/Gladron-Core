"""Dependency manifest parsing and diffing across PyPI and npm ecosystems."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from app.pipeline.globs import matches_any, normalize_repo_path

__all__ = [
    "MANIFEST_PATTERNS",
    "Dep",
    "DepDiff",
    "diff_manifests",
    "is_manifest",
    "parse_manifest",
]

Ecosystem = Literal["pypi", "npm"]

MANIFEST_PATTERNS: Final[tuple[str, ...]] = (
    "**/requirements*.txt",
    "requirements*.txt",
    "**/requirements*.in",
    "requirements*.in",
    "**/requirements*.lock",
    "requirements*.lock",
    "**/pyproject.toml",
    "pyproject.toml",
    "**/package.json",
    "package.json",
    "**/package-lock.json",
    "package-lock.json",
)

PEP503_RE: Final[re.Pattern[str]] = re.compile(r"[-_.]+")

# Regex matching PEP 508 requirement: name, optional [extras], and version/URL specifier
PYPI_REQ_RE: Final[re.Pattern[str]] = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)"
    r"(?:\[([^\]]*)\])?"
    r"\s*([<>=!~@].*)?$"
)


def _normalize_pypi_name(name: str) -> str:
    """Normalize a PyPI package name according to PEP 503."""
    return PEP503_RE.sub("-", name).lower()


def _parse_pypi_req_line(raw_line: str, file_path: str) -> Dep | None:
    """Parse a single requirements / PEP 508 dependency string."""
    # Strip comments and whitespace
    line = raw_line.split("#", 1)[0].strip()
    if not line:
        return None
    # Skip pip options (-r, -f, -i, -e, --extra-index-url, etc.)
    if line.startswith("-"):
        return None

    # Strip environment markers (; python_version > '3.8')
    req_part = line.split(";", 1)[0].strip()
    if not req_part:
        return None

    m = PYPI_REQ_RE.match(req_part)
    if not m:
        # Fallback: extract identifier before any punctuation
        ident_m = re.match(r"^([A-Za-z0-9._-]+)", req_part)
        if not ident_m:
            return None
        raw_name = ident_m.group(1)
        spec = req_part[len(raw_name) :].strip()
        norm_name = _normalize_pypi_name(raw_name)
        return Dep(name=norm_name, spec=spec, ecosystem="pypi", file=file_path)

    raw_name = m.group(1)
    spec = m.group(3).strip() if m.group(3) else ""
    norm_name = _normalize_pypi_name(raw_name)
    return Dep(name=norm_name, spec=spec, ecosystem="pypi", file=file_path)


@dataclass(frozen=True, slots=True)
class Dep:
    """Declared dependency extracted from a project manifest."""

    name: str
    spec: str
    ecosystem: Ecosystem
    file: str


@dataclass(frozen=True, slots=True)
class DepDiff:
    """Comparison of dependencies between base and head repository refs."""

    added: tuple[Dep, ...]
    changed: tuple[tuple[Dep, Dep], ...]
    removed: tuple[Dep, ...]


def is_manifest(path: str) -> bool:
    """Check if the given path represents a recognized dependency manifest."""
    try:
        norm = normalize_repo_path(path)
    except Exception:
        return False
    return matches_any(norm, MANIFEST_PATTERNS)


def parse_manifest(path: str, text: str) -> list[Dep]:
    """Parse dependencies from a manifest file based on its filename format."""
    try:
        norm_path = normalize_repo_path(path)
    except Exception:
        norm_path = path.replace("\\", "/")

    filename = Path(norm_path).name.lower()

    # 1. requirements*.txt, requirements*.in, requirements*.lock
    if (
        filename.startswith("requirements")
        and (filename.endswith(".txt") or filename.endswith(".in") or filename.endswith(".lock"))
    ):
        deps: list[Dep] = []
        for line in text.splitlines():
            dep = _parse_pypi_req_line(line, norm_path)
            if dep is not None:
                deps.append(dep)
        return deps

    # 2. pyproject.toml
    if filename == "pyproject.toml":
        try:
            data = tomllib.loads(text)
        except Exception:
            return []

        deps = []
        project = data.get("project", {})
        # [project].dependencies
        for req in project.get("dependencies", []):
            if isinstance(req, str):
                d = _parse_pypi_req_line(req, norm_path)
                if d is not None:
                    deps.append(d)

        # [project].optional-dependencies
        opt_deps = project.get("optional-dependencies", {})
        if isinstance(opt_deps, dict):
            for group_list in opt_deps.values():
                if isinstance(group_list, list):
                    for req in group_list:
                        if isinstance(req, str):
                            d = _parse_pypi_req_line(req, norm_path)
                            if d is not None:
                                deps.append(d)

        # [dependency-groups] (PEP 735)
        dep_groups = data.get("dependency-groups", {})
        if isinstance(dep_groups, dict):
            for group_list in dep_groups.values():
                if isinstance(group_list, list):
                    for item in group_list:
                        if isinstance(item, str):
                            d = _parse_pypi_req_line(item, norm_path)
                            if d is not None:
                                deps.append(d)

        # Deduplicate while preserving order
        deduped: list[Dep] = []
        seen: set[tuple[str, str]] = set()
        for d in deps:
            key = (d.name, d.spec)
            if key not in seen:
                seen.add(key)
                deduped.append(d)
        return deduped

    # 3. package.json
    if filename == "package.json":
        try:
            pkg_data = json.loads(text)
        except Exception:
            return []

        if not isinstance(pkg_data, dict):
            return []

        npm_deps: list[Dep] = []
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            sec_dict = pkg_data.get(section)
            if isinstance(sec_dict, dict):
                for pkg_name, spec_val in sec_dict.items():
                    name_clean = str(pkg_name).strip()
                    spec_clean = str(spec_val).strip()
                    npm_deps.append(
                        Dep(name=name_clean, spec=spec_clean, ecosystem="npm", file=norm_path)
                    )

        deduped_npm: list[Dep] = []
        seen_npm: set[tuple[str, str]] = set()
        for d in npm_deps:
            key = (d.name, d.spec)
            if key not in seen_npm:
                seen_npm.add(key)
                deduped_npm.append(d)
        return deduped_npm

    # 4. package-lock.json
    if filename == "package-lock.json":
        try:
            lock_data = json.loads(text)
        except Exception:
            return []

        if not isinstance(lock_data, dict):
            return []

        lock_deps: list[Dep] = []
        packages = lock_data.get("packages")
        if isinstance(packages, dict):
            for pkg_key, pkg_info in packages.items():
                if not isinstance(pkg_info, dict):
                    continue
                if pkg_key.startswith("node_modules/"):
                    rel = pkg_key[len("node_modules/") :]
                    # Ensure top-level by checking no further 'node_modules/' nested path
                    if "node_modules/" not in rel:
                        version = str(pkg_info.get("version", "")).strip()
                        lock_deps.append(
                            Dep(name=rel.strip(), spec=version, ecosystem="npm", file=norm_path)
                        )
        elif isinstance(lock_data.get("dependencies"), dict):
            for dep_name, dep_info in lock_data["dependencies"].items():
                if isinstance(dep_info, dict):
                    version = str(dep_info.get("version", "")).strip()
                    lock_deps.append(
                        Dep(
                            name=str(dep_name).strip(),
                            spec=version,
                            ecosystem="npm",
                            file=norm_path,
                        )
                    )
        return lock_deps

    # 5. Unknown manifest file
    return []


def diff_manifests(
    base: Mapping[str, str | None],
    head: Mapping[str, str | None],
) -> DepDiff:
    """Compare dependencies between base and head file mappings."""
    base_deps: list[Dep] = []
    for path, text in base.items():
        if text is not None:
            base_deps.extend(parse_manifest(path, text))

    head_deps: list[Dep] = []
    for path, text in head.items():
        if text is not None:
            head_deps.extend(parse_manifest(path, text))

    # Map deps by (file, ecosystem, name)
    base_map: dict[tuple[str, str, str], Dep] = {
        (d.file, d.ecosystem, d.name): d for d in base_deps
    }
    head_map: dict[tuple[str, str, str], Dep] = {
        (d.file, d.ecosystem, d.name): d for d in head_deps
    }

    added: list[Dep] = []
    changed: list[tuple[Dep, Dep]] = []
    removed: list[Dep] = []

    # Check additions and changes
    for key, h_dep in head_map.items():
        if key not in base_map:
            added.append(h_dep)
        else:
            b_dep = base_map[key]
            if b_dep.spec != h_dep.spec:
                changed.append((b_dep, h_dep))

    # Check removals
    for key, b_dep in base_map.items():
        if key not in head_map:
            removed.append(b_dep)

    # Sort deterministically
    added.sort(key=lambda d: (d.ecosystem, d.name, d.file))
    changed.sort(key=lambda pair: (pair[0].ecosystem, pair[0].name, pair[0].file))
    removed.sort(key=lambda d: (d.ecosystem, d.name, d.file))

    return DepDiff(
        added=tuple(added),
        changed=tuple(changed),
        removed=tuple(removed),
    )
