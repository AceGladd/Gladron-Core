"""User workspace roots, folder safety validation, and bounded folder inspection.

`WorkspaceRoots` is a read-only `Sequence[Path]` that can be passed anywhere an
allowed-root sequence is expected, while `add()` performs the explicit,
user-initiated mutation (validation + persistence to ``settings.toml``).

`check_user_folder()` is the single deny-list gate for folders the user selects
outside the application data directory. `inspect_folder()` performs a bounded,
deterministic directory scan so that onboarding can classify a folder without
ever walking an unbounded tree.
"""

from __future__ import annotations

import fnmatch
import os
import threading
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, overload

from app.core.config import DataDirs, Settings, default_data_dir, ensure_data_dirs, save_settings
from app.core.errors import ConfigError, ValidationFailure
from app.core.paths import is_reserved_windows_name

__all__ = [
    "FolderInspection",
    "WorkspaceRoots",
    "check_user_folder",
    "inspect_folder",
    "is_skipped_dir",
]

MAX_ENTRIES: Final[int] = 20_000
MAX_DEPTH: Final[int] = 8
TIME_BUDGET_S: Final[float] = 3.0
MAX_LANGUAGES: Final[int] = 6
MAX_MANIFESTS: Final[int] = 50

SKIP_DIRS: Final[frozenset[str]] = frozenset({
    ".git",
    "node_modules",
    ".venv",
    ".venv-spikes",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".hypothesis",
    "dist",
    "build",
    "target",
    ".next",
    ".gladron_brain",
})


def is_skipped_dir(name: str) -> bool:
    """Return True when a directory should be omitted from repo inspection and indexing."""
    lowered = name.lower()
    return name in SKIP_DIRS or lowered.startswith(".venv") or lowered.endswith("-venv")

EMPTY_IGNORE: Final[frozenset[str]] = frozenset({
    ".git",
    ".gladron_brain",
    "Thumbs.db",
    "desktop.ini",
    ".DS_Store",
})

MANIFEST_PATTERNS: Final[tuple[str, ...]] = (
    "pyproject.toml",
    "requirements*.txt",
    "package.json",
    "pnpm-lock.yaml",
    "cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle*",
    "*.csproj",
    "composer.json",
    "gemfile",
    "tech-lock.json",
)

EXTENSION_LANGUAGES: Final[dict[str, str]] = {
    ".py": "Python",
    ".pyi": "Python",
    ".pyx": "Cython",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".cs": "C#",
    ".c": "C",
    ".h": "C",
    ".cc": "C++",
    ".cpp": "C++",
    ".cxx": "C++",
    ".hpp": "C++",
    ".hh": "C++",
    ".rb": "Ruby",
    ".php": "PHP",
    ".swift": "Swift",
    ".dart": "Dart",
    ".scala": "Scala",
    ".sh": "Shell",
    ".ps1": "PowerShell",
    ".sql": "SQL",
    ".html": "HTML",
    ".htm": "HTML",
    ".css": "CSS",
    ".scss": "CSS",
    ".sass": "CSS",
    ".vue": "Vue",
    ".svelte": "Svelte",
}

_DENIED_ENV_ROOTS: Final[tuple[tuple[str, str], ...]] = (
    ("Windows directory", "WINDIR"),
    ("Program Files", "ProgramFiles"),
    ("Program Files (x86)", "ProgramFiles(x86)"),
    ("ProgramData", "ProgramData"),
    ("APPDATA", "APPDATA"),
    ("LOCALAPPDATA", "LOCALAPPDATA"),
)


@dataclass(frozen=True, slots=True)
class FolderInspection:
    """Bounded, deterministic snapshot of a candidate project folder."""

    exists: bool
    is_empty: bool
    file_count: int
    truncated: bool
    has_git: bool
    languages: dict[str, int] = field(default_factory=dict)
    manifests: tuple[str, ...] = ()
    size_bytes: int = 0


def _norm_key(path: Path) -> str:
    """Case-insensitive, normalized key used for all path comparisons."""
    return os.path.normcase(str(Path(path).resolve(strict=False)))


def _is_within(child: str, parent: str) -> bool:
    """True when the normalized `child` equals or lives below normalized `parent`."""
    if not parent:
        return False
    if child == parent:
        return True
    prefix = parent if parent.endswith(os.sep) else parent + os.sep
    return child.startswith(prefix)


def _split_segments(path: Path) -> list[str]:
    return [part for part in path.parts if part not in (path.anchor, "", os.sep)]


def _denied_roots() -> list[tuple[str, str]]:
    denied: list[tuple[str, str]] = []
    for label, env_name in _DENIED_ENV_ROOTS:
        raw = os.environ.get(env_name)
        if raw and raw.strip():
            denied.append((label, _norm_key(Path(raw.strip()))))
    try:
        data_dir = default_data_dir()
    except ConfigError:
        data_dir = None
    if data_dir is not None:
        denied.append(("Gladron data directory", _norm_key(data_dir)))
    return denied


def check_user_folder(raw: str) -> Path:
    """Validate a user-selected folder and return its fully resolved path.

    Rejects empty or NUL-containing input, UNC/device paths, relative paths,
    drive roots, reserved device names in any segment, and every location
    inside the operating-system or Gladron data directories. Junctions and
    symlinks are resolved before the deny-list is re-checked.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationFailure("folder path is empty")
    if "\x00" in raw:
        raise ValidationFailure("folder path contains NUL")

    text = raw.strip()
    if text.startswith(("\\\\", "//")):
        raise ValidationFailure("UNC and device paths are not allowed")

    candidate = Path(text)
    if not candidate.is_absolute():
        raise ValidationFailure("folder path must be absolute")
    if candidate.parent == candidate:
        raise ValidationFailure("drive roots are not allowed")

    raw_segments = _split_segments(candidate)
    if not raw_segments:
        raise ValidationFailure("drive roots are not allowed")
    for segment in raw_segments:
        if is_reserved_windows_name(segment):
            raise ValidationFailure(f"reserved device name in path: {segment}")

    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise ValidationFailure("folder path could not be resolved") from exc

    for segment in _split_segments(resolved):
        if is_reserved_windows_name(segment):
            raise ValidationFailure(f"resolved path uses a reserved device name: {segment}")

    resolved_key = _norm_key(resolved)
    for label, root_key in _denied_roots():
        if _is_within(resolved_key, root_key):
            raise ValidationFailure(f"folder path is inside the {label}")

    return resolved


def _is_manifest(name: str) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatch(lowered, pattern) for pattern in MANIFEST_PATTERNS)


def _language_for(name: str) -> str | None:
    return EXTENSION_LANGUAGES.get(Path(name).suffix.lower())


def _inspect(root: Path) -> FolderInspection:
    if not root.exists() or not root.is_dir():
        return FolderInspection(
            exists=False,
            is_empty=True,
            file_count=0,
            truncated=False,
            has_git=False,
            languages={},
            manifests=(),
            size_bytes=0,
        )

    started = time.monotonic()
    languages: Counter[str] = Counter()
    manifests: set[str] = set()
    non_ignored_content = False
    file_count = 0
    size_bytes = 0
    entries = 0
    truncated = False

    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        if time.monotonic() - started >= TIME_BUDGET_S:
            truncated = True
            break
        if entries >= MAX_ENTRIES:
            truncated = True
            break

        current, depth = stack.pop()
        try:
            children = list(os.scandir(current))
        except OSError:
            continue

        for child in children:
            entries += 1
            if entries > MAX_ENTRIES:
                truncated = True
                break
            if entries % 256 == 0 and time.monotonic() - started >= TIME_BUDGET_S:
                truncated = True
                break

            name = child.name
            try:
                is_dir = child.is_dir(follow_symlinks=False)
            except OSError:
                continue

            if name in EMPTY_IGNORE:
                continue

            non_ignored_content = True
            if is_dir:
                if is_skipped_dir(name):
                    continue
                if depth + 1 > MAX_DEPTH:
                    truncated = True
                    continue
                stack.append((Path(child.path), depth + 1))
                continue

            file_count += 1
            language = _language_for(name)
            if language is not None:
                languages[language] += 1
            if _is_manifest(name) and len(manifests) < MAX_MANIFESTS:
                try:
                    relative = Path(child.path).relative_to(root).as_posix()
                except ValueError:
                    relative = name
                manifests.add(relative)
            try:
                size_bytes += child.stat(follow_symlinks=False).st_size
            except OSError:
                continue

        if truncated:
            break

    top_languages = dict(
        sorted(languages.items(), key=lambda item: (-item[1], item[0]))[:MAX_LANGUAGES]
    )
    return FolderInspection(
        exists=True,
        is_empty=not non_ignored_content,
        file_count=file_count,
        truncated=truncated,
        has_git=(root / ".git").exists(),
        languages=top_languages,
        manifests=tuple(sorted(manifests)),
        size_bytes=size_bytes,
    )


def inspect_folder(path: str | Path) -> FolderInspection:
    """Inspect `path` with hard bounds on entries, depth, and elapsed time."""
    return _inspect(Path(path))


class WorkspaceRoots(Sequence[Path]):
    """Allowed project roots as a read-only sequence plus an explicit `add()`."""

    def __init__(self, settings: Settings, *, data_dir: Path | None = None) -> None:
        self._settings = settings
        self._data_dir = data_dir if data_dir is not None else default_data_dir()
        self._dirs: DataDirs = ensure_data_dirs(self._data_dir)
        self._lock = threading.Lock()

        self._user_roots: list[Path] = []
        for raw in settings.allowed_project_roots:
            if not raw or not raw.strip():
                continue
            candidate = Path(raw.strip())
            if not candidate.is_absolute():
                continue
            self._user_roots.append(candidate.resolve(strict=False))

        defaults = [self._dirs.projects, self._dirs.root]
        self._roots: list[Path] = self._merge(defaults, self._user_roots)

    @staticmethod
    def _merge(*groups: Sequence[Path]) -> list[Path]:
        merged: list[Path] = []
        seen: set[str] = set()
        for group in groups:
            for item in group:
                key = _norm_key(item)
                if key in seen:
                    continue
                seen.add(key)
                merged.append(item)
        return merged

    @overload
    def __getitem__(self, index: int) -> Path: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[Path]: ...

    def __getitem__(self, index: int | slice) -> Path | Sequence[Path]:
        return self._roots[index]

    def __len__(self) -> int:
        return len(self._roots)

    def __iter__(self) -> Iterator[Path]:
        return iter(list(self._roots))

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def settings(self) -> Settings:
        return self._settings

    def add(self, path: str | Path) -> Path:
        """Validate, add, and persist a new allowed project root."""
        resolved = check_user_folder(str(path))
        with self._lock:
            existing = {_norm_key(item) for item in self._user_roots}
            if _norm_key(resolved) not in existing:
                self._user_roots.append(resolved)
                self._roots = self._merge(
                    [self._dirs.projects, self._dirs.root], self._user_roots
                )
                updated = self._settings.model_copy(
                    update={
                        "allowed_project_roots": [str(item) for item in self._user_roots],
                    }
                )
                save_settings(updated, self._data_dir)
                self._settings = updated
        return resolved
