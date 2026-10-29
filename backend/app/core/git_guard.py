"""Pre-commit staging inspection and secret leak prevention."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.core.errors import ExecError, SecurityError
from app.core.redactor import Redactor, get_redactor, high_entropy_tokens
from app.core.safe_exec import safe_run

DENY_NAME_PATTERNS: Final[tuple[str, ...]] = (
    ".env",
    ".env.*",
    "*.local.json",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "id_rsa*",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
)

_HUNK_RE: Final[re.Pattern[str]] = re.compile(
    r"^@@\s+-[0-9]+(?:,[0-9]+)?\s+\+([0-9]+)(?:,[0-9]+)?\s+@@"
)


@dataclass(frozen=True, slots=True)
class GuardViolation:
    path: str
    line: int | None
    rule: str
    message: str


def list_staged_files(repo: Path) -> list[str]:
    """Return POSIX-style paths of all currently staged files in repo."""
    res = safe_run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
        cwd=repo,
        timeout_s=30.0,
    )
    if res.returncode != 0:
        raise ExecError(
            f"git diff failed with exit code {res.returncode}",
            details={"stderr": res.stderr, "cwd": str(repo)},
        )
    return [p.replace("\\", "/") for p in res.stdout.split("\x00") if p]


def iter_added_lines(diff_text: str) -> Iterator[tuple[str, int, str]]:
    """Parse a unified diff, yielding (path, new_line_number, added_line_text)."""
    current_file: str | None = None
    current_line: int | None = None

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target.startswith('"') and target.endswith('"'):
                target = target[1:-1]
            if target == "/dev/null" or target.startswith("/dev/null"):
                current_file = None
            elif target.startswith("b/"):
                current_file = target[2:].replace("\\", "/")
            else:
                current_file = target.replace("\\", "/")
            current_line = None
            continue

        if raw_line.startswith("@@"):
            match = _HUNK_RE.match(raw_line)
            current_line = int(match.group(1)) if match else None
            continue

        if raw_line.startswith("---"):
            continue

        if raw_line.startswith("+"):
            if current_file is not None and current_line is not None:
                yield (current_file, current_line, raw_line[1:])
                current_line += 1
            continue

        if raw_line.startswith(" ") and current_line is not None:
            current_line += 1


def check_staged(repo: Path, *, redactor: Redactor | None = None) -> list[GuardViolation]:
    """Inspect staged files for denied filenames, secret patterns, and high entropy tokens."""
    if redactor is None:
        redactor = get_redactor()

    violations: list[GuardViolation] = []
    staged_files = list_staged_files(repo)

    # (1) Every staged file whose base name matches a deny pattern -> DENIED_FILE
    for path_str in staged_files:
        base_name = Path(path_str).name.lower()
        for pat in DENY_NAME_PATTERNS:
            if fnmatch.fnmatch(base_name, pat.lower()):
                violations.append(
                    GuardViolation(
                        path=path_str,
                        line=None,
                        rule="DENIED_FILE",
                        message=f"Denied file pattern: {pat}",
                    )
                )
                break

    # (2) Run git diff and inspect each added line
    res = safe_run(
        ["git", "diff", "--cached", "-U0", "--no-color", "--diff-filter=ACMR"],
        cwd=repo,
        timeout_s=30.0,
    )
    if res.returncode != 0:
        raise ExecError(
            f"git diff failed with exit code {res.returncode}",
            details={"stderr": res.stderr, "cwd": str(repo)},
        )

    for path, line_num, text in iter_added_lines(res.stdout):
        if len(text) > 5000:
            continue

        # Secret patterns
        seen_patterns: set[str] = set()
        for hit in redactor.find_patterns(text):
            if hit.name not in seen_patterns:
                seen_patterns.add(hit.name)
                violations.append(
                    GuardViolation(
                        path=path,
                        line=line_num,
                        rule="SECRET_PATTERN",
                        message=hit.name,
                    )
                )

        # High entropy tokens
        violations.extend(
            GuardViolation(
                path=path,
                line=line_num,
                rule="HIGH_ENTROPY",
                message=f"high-entropy token of length {len(tok)}",
            )
            for tok in high_entropy_tokens(text)
        )

    return sorted(violations, key=lambda v: (v.path, v.line if v.line is not None else 0, v.rule))


def assert_clean_staging(repo: Path) -> None:
    """Raise SecurityError if staged files contain any secrets or denied files."""
    violations = check_staged(repo)
    if violations:
        details_violations = [
            {
                "path": v.path,
                "line": v.line,
                "rule": v.rule,
                "message": v.message,
            }
            for v in violations
        ]
        raise SecurityError(
            "staged files contain secrets or denied files",
            details={"violations": details_violations},
        )
