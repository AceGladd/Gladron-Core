"""Git repository abstraction and safe subprocess execution."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from app.core.errors import GladronError, NotFoundError, ValidationFailure
from app.core.redactor import get_redactor
from app.core.safe_exec import ExecResult, safe_run, truncate_head_tail

REF_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/@{}^~+-]{1,200}$")


def validate_ref(ref: str) -> str:
    """Validate a Git revision or ref name.

    Rejects options/flags (starting with '-'), path traversal ('..'),
    and revision expressions containing '@{' (such as '@{u}').
    """
    if not isinstance(ref, str) or not REF_RE.fullmatch(ref):
        raise ValidationFailure(f"Invalid git ref: {ref!r}")
    if ref.startswith("-"):
        raise ValidationFailure(f"Git ref must not start with '-': {ref!r}")
    if ".." in ref:
        raise ValidationFailure(f"Git ref must not contain '..': {ref!r}")
    if "@{" in ref:
        raise ValidationFailure(f"Git ref must not contain '@{{': {ref!r}")
    return ref


def _validate_relative_path(path: str) -> str:
    """Validate that path is a relative path without directory traversal."""
    if not path or not path.strip():
        raise ValidationFailure("File path must not be empty")
    normalized = path.replace("\\", "/")
    if normalized.startswith("/") or ":" in normalized:
        raise ValidationFailure(f"Path must be relative: {path!r}")
    parts = normalized.split("/")
    if ".." in parts:
        raise ValidationFailure(f"Path must not contain '..': {path!r}")
    p = Path(normalized)
    if p.is_absolute():
        raise ValidationFailure(f"Path must be relative: {path!r}")
    return normalized.lstrip("./")


class GitError(GladronError):
    """Raised when a Git command execution fails or times out."""

    code = "GIT_ERROR"

    def __init__(
        self,
        message: str,
        *,
        args: Sequence[str] | None = None,
        returncode: int | None = None,
        stderr: str | None = None,
        timed_out: bool = False,
        details: Mapping[str, object] | None = None,
    ) -> None:
        merged_details: dict[str, object] = dict(details) if details else {}
        if args is not None:
            if len(args) > 1 and args[0] == "git":
                merged_details["args"] = list(args[1:3])
            elif len(args) > 1:
                merged_details["args"] = list(args[:2])
            else:
                merged_details["args"] = list(args)
        if returncode is not None:
            merged_details["returncode"] = returncode
        if timed_out:
            merged_details["timed_out"] = True

        raw_stderr = stderr if stderr is not None else merged_details.get("stderr")
        if isinstance(raw_stderr, str):
            redacted = get_redactor().redact(raw_stderr)
            if len(redacted) > 500:
                redacted = redacted[:500]
            merged_details["stderr"] = redacted

        super().__init__(message, details=merged_details)
        self.returncode: int | None = returncode
        self.timed_out: bool = timed_out


class GitRepo:
    """Safe wrapper around local git repositories and worktrees."""

    def __init__(self, path: Path, *, timeout_s: float = 60.0) -> None:
        if not path.is_dir():
            raise NotFoundError(f"Directory not found: {path}")
        git_entry = path / ".git"
        if not (git_entry.is_dir() or git_entry.is_file()):
            raise NotFoundError(f"Not a git repository (missing .git): {path}")
        self.path: Path = path.resolve()
        self.timeout_s: float = timeout_s

    def run(
        self,
        *args: str,
        check: bool = True,
        input_text: str | None = None,
        timeout_s: float | None = None,
        extra_env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_000_000,
    ) -> ExecResult:
        full_args = ["git", *args]
        env_map: dict[str, str] = {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "LC_ALL": "C",
        }
        if extra_env:
            env_map.update(extra_env)

        actual_timeout = timeout_s if timeout_s is not None else self.timeout_s
        res = safe_run(
            full_args,
            cwd=self.path,
            timeout_s=actual_timeout,
            extra_env=env_map,
            stdin_text=input_text,
            max_output_bytes=max_output_bytes,
        )
        if res.timed_out or (check and res.returncode != 0):
            subcommand = " ".join(args[:2]) if args else "git"
            if res.timed_out:
                msg = f"git {subcommand} timed out after {actual_timeout}s"
            else:
                msg = f"git {subcommand} failed with exit code {res.returncode}"
            raise GitError(
                msg,
                args=full_args,
                returncode=res.returncode,
                stderr=res.stderr,
                timed_out=res.timed_out,
            )
        return res

    def git_dir(self) -> Path:
        res = self.run("rev-parse", "--absolute-git-dir")
        return Path(res.stdout.strip()).resolve()

    def git_common_dir(self) -> Path:
        res = self.run("rev-parse", "--git-common-dir")
        raw = res.stdout.strip()
        p = Path(raw)
        if not p.is_absolute():
            return (self.path / p).resolve()
        return p.resolve()

    def head(self) -> str:
        return self.rev_parse("HEAD")

    def current_branch(self) -> str | None:
        res = self.run("branch", "--show-current")
        name = res.stdout.strip()
        return name if name else None

    def rev_parse(self, ref: str) -> str:
        validate_ref(ref)
        res = self.run("rev-parse", "--verify", ref)
        return res.stdout.strip()

    def is_clean(self, *, include_untracked: bool = True) -> bool:
        mode = "-uall" if include_untracked else "-uno"
        res = self.run("status", "--porcelain", mode)
        return len(res.stdout.strip()) == 0

    def branch_exists(self, name: str) -> bool:
        validate_ref(name)
        res = self.run("show-ref", "--verify", "-q", f"refs/heads/{name}", check=False)
        return res.returncode == 0

    def tag_exists(self, name: str) -> bool:
        validate_ref(name)
        res = self.run("show-ref", "--verify", "-q", f"refs/tags/{name}", check=False)
        return res.returncode == 0

    def list_tags(self, prefix: str = "") -> list[str]:
        args = ["tag", "-l"]
        if prefix:
            pattern = prefix if prefix.endswith("*") else f"{prefix}*"
            args.append(pattern)
        res = self.run(*args)
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def commit_message(self, ref: str) -> str:
        validate_ref(ref)
        res = self.run("log", "-1", "--format=%s", ref)
        return res.stdout.strip()

    def commit_time(self, ref: str) -> datetime:
        validate_ref(ref)
        res = self.run("log", "-1", "--format=%ct", ref)
        return datetime.fromtimestamp(int(res.stdout.strip()), tz=UTC)

    def changed_files(self, base: str, head: str) -> list[str]:
        validate_ref(base)
        validate_ref(head)
        res = self.run("diff", "--name-only", "-z", base, head)
        return [p.replace("\\", "/") for p in res.stdout.split("\x00") if p]

    def name_status(self, base: str, head: str) -> list[tuple[str, str]]:
        validate_ref(base)
        validate_ref(head)
        res = self.run("diff", "--name-status", "-z", base, head)
        raw = res.stdout
        if not raw:
            return []
        parts = [p for p in raw.split("\x00") if p]
        result: list[tuple[str, str]] = []
        i = 0
        while i < len(parts):
            status_raw = parts[i]
            if not status_raw:
                i += 1
                continue
            status_letter = status_raw[0]
            if status_letter in ("R", "C"):
                if i + 2 < len(parts):
                    new_path = parts[i + 2].replace("\\", "/")
                    result.append((status_letter, new_path))
                    i += 3
                else:
                    break
            else:
                if i + 1 < len(parts):
                    path = parts[i + 1].replace("\\", "/")
                    result.append((status_letter, path))
                    i += 2
                else:
                    break
        return result

    def numstat(self, base: str, head: str) -> list[tuple[str, int, int]]:
        validate_ref(base)
        validate_ref(head)
        res = self.run("diff", "--numstat", "-z", base, head)
        raw = res.stdout
        if not raw:
            return []
        parts = [p for p in raw.split("\x00") if p]
        result: list[tuple[str, int, int]] = []
        i = 0
        while i < len(parts):
            chunk = parts[i]
            tabs = chunk.split("\t", 2)
            if len(tabs) < 3:
                i += 1
                continue
            added_str, deleted_str, path = tabs
            added = int(added_str) if added_str != "-" else 0
            deleted = int(deleted_str) if deleted_str != "-" else 0
            if not path:
                if i + 2 < len(parts):
                    new_path = parts[i + 2].replace("\\", "/")
                    result.append((new_path, added, deleted))
                    i += 3
                else:
                    break
            else:
                result.append((path.replace("\\", "/"), added, deleted))
                i += 1
        return result

    def diff_text(
        self,
        base: str,
        head: str,
        *,
        unified: int = 0,
        max_bytes: int = 2_000_000,
    ) -> str:
        validate_ref(base)
        validate_ref(head)
        res = self.run(
            "diff",
            "--no-color",
            f"-U{unified}",
            base,
            head,
            max_output_bytes=max_bytes,
        )
        truncated, _ = truncate_head_tail(res.stdout, max_bytes)
        return truncated

    def merge_base(self, a: str, b: str) -> str:
        validate_ref(a)
        validate_ref(b)
        res = self.run("merge-base", a, b)
        return res.stdout.strip()

    def remotes(self) -> dict[str, str]:
        res = self.run("remote", "-v")
        out: dict[str, str] = {}
        for line in res.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2:
                name, url = parts[0], parts[1]
                if name not in out or "(fetch)" in line:
                    out[name] = url
        return out

    def show_file(self, ref: str, path: str) -> str | None:
        validate_ref(ref)
        clean_path = _validate_relative_path(path)
        res = self.run("show", f"{ref}:{clean_path}", check=False)
        if res.returncode == 0:
            return res.stdout
        return None
