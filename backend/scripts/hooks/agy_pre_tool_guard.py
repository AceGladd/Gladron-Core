"""Antigravity PreToolUse Firewall: subagent kill-switch, view_file clamp, CORVUS & grep guard."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Final

_SUBAGENT_TOOLS: Final[frozenset[str]] = frozenset(
    {"invoke_subagent", "task", "agent", "spawn_agent", "subagent"}
)
_READ_TOOLS: Final[frozenset[str]] = frozenset({"view_file", "read_file", "read", "fs/read_text_file"})
_GREP_TOOLS: Final[frozenset[str]] = frozenset(
    {"grep_search", "find_by_name", "search_files", "glob", "bash", "run_command", "terminal"}
)
_NOISY_DIRS: Final[tuple[str, ...]] = (
    "node_modules",
    ".venv",
    "dist",
    "build",
    ".git",
    "graphify-out",
    "package-lock.json",
    "pnpm-lock.yaml",
    "uv.lock",
)
_MAX_UNBOUNDED_LINES: Final[int] = 120
_MAX_SLICE_LINES: Final[int] = 150
_CORVUS_MAX_DENIALS: Final[int] = 3


def _state_dir() -> Path:
    raw = os.environ.get("GLADRON_HOOK_STATE_DIR", "").strip()
    if raw:
        p = Path(raw)
    else:
        root = os.environ.get("GLADRON_PROJECT_ROOT", "").strip()
        p = (Path(root) / ".gladron" / "hook_state") if root else (Path.cwd() / ".gladron" / "hook_state")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _log_hook(msg: str) -> None:
    with contextlib.suppress(OSError):
        log_path = _state_dir() / "hooks.log"
        with log_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"[pre_tool_guard] {msg}\n")


@contextlib.contextmanager
def _lock_file(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    locked = False
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            if lock_path.stat().st_size == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            locked = True
        yield
    finally:
        if locked and sys.platform == "win32":
            import msvcrt

            with contextlib.suppress(OSError):
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        fh.close()


def _emit(payload: dict[str, object]) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def _allow(note: str = "") -> dict[str, object]:
    out: dict[str, object] = {"decision": "allow"}
    if note:
        out["reason"] = note
    return out


def _deny(reason: str) -> dict[str, object]:
    return {"decision": "deny", "reason": reason}


def _file_fingerprint(path: Path) -> tuple[int, str, int] | None:
    if not path.is_file():
        return None
    try:
        st = path.stat()
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()[:16]
        line_count = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        return st.st_mtime_ns, sha, line_count
    except OSError:
        return None


def _check_corvus_dedup(
    *,
    session_id: str,
    canonical_path: str,
    start_line: int,
    end_line: int,
    mtime_ns: int,
    sha: str,
) -> tuple[bool, str]:
    """Return `(allowed, message)` enforcing CORVUS read-once dedup with 3-denial hard cap."""
    sdir = _state_dir()
    db_path = sdir / "corvus_reads.sqlite3"
    lock_path = sdir / "corvus_reads.lock"

    with _lock_file(lock_path):
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS corvus_reads (
                    session_id TEXT NOT NULL,
                    canonical_path TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    file_mtime_ns INTEGER NOT NULL,
                    file_sha256 TEXT NOT NULL,
                    read_count INTEGER NOT NULL DEFAULT 1,
                    deny_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (session_id, canonical_path, start_line, end_line)
                )
                """
            )
            row = conn.execute(
                """
                SELECT file_mtime_ns, file_sha256, read_count, deny_count
                FROM corvus_reads
                WHERE session_id = ? AND canonical_path = ? AND start_line = ? AND end_line = ?
                """,
                (session_id, canonical_path, start_line, end_line),
            ).fetchone()

            if row is None:
                conn.execute(
                    """
                    INSERT INTO corvus_reads
                        (session_id, canonical_path, start_line, end_line,
                         file_mtime_ns, file_sha256, read_count, deny_count)
                    VALUES (?, ?, ?, ?, ?, ?, 1, 0)
                    """,
                    (session_id, canonical_path, start_line, end_line, mtime_ns, sha),
                )
                conn.commit()
                return True, ""

            prev_mtime, prev_sha, read_cnt, deny_cnt = (
                int(row[0]),
                str(row[1]),
                int(row[2]),
                int(row[3]),
            )
            # File modified since last read -> refresh & allow immediately!
            if prev_mtime != mtime_ns or prev_sha != sha:
                conn.execute(
                    """
                    UPDATE corvus_reads
                    SET file_mtime_ns = ?, file_sha256 = ?, read_count = ?, deny_count = 0
                    WHERE session_id = ? AND canonical_path = ? AND start_line = ? AND end_line = ?
                    """,
                    (mtime_ns, sha, read_cnt + 1, session_id, canonical_path, start_line, end_line),
                )
                conn.commit()
                return True, ""

            # Unchanged duplicate read: enforce 3-denial hard cap
            if deny_cnt < _CORVUS_MAX_DENIALS:
                conn.execute(
                    """
                    UPDATE corvus_reads
                    SET deny_count = ?
                    WHERE session_id = ? AND canonical_path = ? AND start_line = ? AND end_line = ?
                    """,
                    (deny_cnt + 1, session_id, canonical_path, start_line, end_line),
                )
                conn.commit()
                return (
                    False,
                    "Already read unchanged in this session (mtime/sha256 identical); "
                    "reuse prior context or inspect a different range.",
                )

            # 3-denial cap reached -> allow with watchdog warning!
            conn.execute(
                """
                UPDATE corvus_reads
                SET read_count = ?
                WHERE session_id = ? AND canonical_path = ? AND start_line = ? AND end_line = ?
                """,
                (read_cnt + 1, session_id, canonical_path, start_line, end_line),
            )
            conn.commit()
            _log_hook(
                f"WARNING: CORVUS 3-denial cap reached for {canonical_path} "
                f"[{start_line}:{end_line}] in session={session_id}; allowing read."
            )
            return True, "corvus_denial_cap_reached"
        finally:
            conn.close()


def _to_int(val: object, default: int = 0) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return default


def evaluate_event(event: dict[str, object]) -> dict[str, object]:
    """Evaluate a single Antigravity PreToolUse event and return allow/deny JSON dict."""
    if os.environ.get("GLADRON_HOOK_BYPASS") == "1":
        return _allow("bypass")

    tool = str(event.get("tool_name") or event.get("tool") or event.get("name") or "").strip().lower()
    raw_input = event.get("tool_input") or event.get("args") or event.get("arguments") or {}
    tool_input: dict[str, object] = dict(raw_input) if isinstance(raw_input, dict) else {}
    session_id = str(event.get("session_id") or event.get("conversation_id") or "default").strip()

    # 1. Subagent Kill-Switch
    disallow_sub = os.environ.get("GLADRON_DISALLOW_SUBAGENTS", "1").strip() != "0"
    if disallow_sub and tool in _SUBAGENT_TOOLS:
        return _deny(
            "Nested subagents disabled inside scoped Gladron worker; solve directly or emit NEED_CONTEXT"
        )

    # 2 & 3. Unbounded view_file Clamp + CORVUS Read-Once Dedup
    if tool in _READ_TOOLS:
        raw_path = str(
            tool_input.get("AbsolutePath")
            or tool_input.get("path")
            or tool_input.get("file_path")
            or tool_input.get("Path")
            or ""
        ).strip()
        if raw_path:
            p = Path(raw_path)
            if not p.is_absolute():
                root = os.environ.get("GLADRON_PROJECT_ROOT", "").strip()
                p = (Path(root) / p) if root else (Path.cwd() / p)
            fp = _file_fingerprint(p)
            if fp is not None:
                mtime_ns, sha, total_lines = fp
                start_ln = _to_int(
                    tool_input.get("StartLine") or tool_input.get("start_line") or 0,
                    0,
                )
                end_ln = _to_int(
                    tool_input.get("EndLine") or tool_input.get("end_line") or 0,
                    0,
                )
                has_bounds = start_ln > 0 and end_ln >= start_ln
                if not has_bounds and total_lines > _MAX_UNBOUNDED_LINES:
                    return _deny(
                        f"File {p.name} has {total_lines} lines (>{_MAX_UNBOUNDED_LINES}); "
                        "use gladron_read_outline or request a bounded <=120-line slice."
                    )
                if has_bounds and (end_ln - start_ln + 1) > _MAX_SLICE_LINES:
                    return _deny(
                        f"Requested slice ({end_ln - start_ln + 1} lines) exceeds "
                        f"{_MAX_SLICE_LINES}-line limit; use gladron_read_outline or narrow range."
                    )

                canon = str(p.resolve()).lower() if sys.platform == "win32" else str(p.resolve())
                allowed, msg = _check_corvus_dedup(
                    session_id=session_id,
                    canonical_path=canon,
                    start_line=start_ln,
                    end_line=end_ln,
                    mtime_ns=mtime_ns,
                    sha=sha,
                )
                if not allowed:
                    return _deny(msg)
                return _allow(msg)

    # 4. Repo-Root Grep / Glob Redirect
    if tool in _GREP_TOOLS:
        haystack = " ".join(
            str(tool_input.get(k) or "")
            for k in ("SearchPath", "SearchDirectory", "path", "command", "CommandLine", "pattern")
        ).lower()
        if any(noisy in haystack for noisy in _NOISY_DIRS):
            return _deny(
                "Blocked recursive search over excluded/noisy directory; "
                "use gladron_search_code or narrow the target directory."
            )
        if tool in ("bash", "run_command", "terminal") and re.search(
            r"\b(?:grep\s+-[a-z]*r|rg\s+[^\n]*\s+\.(?:\s|$)|find\s+\.\s)",
            haystack,
        ):
            return _deny(
                "Blocked unfiltered repo-root recursive grep/find; "
                "use gladron_search_code or narrow the target directory."
            )

    return _allow()


def main() -> int:
    try:
        raw_bytes = sys.stdin.buffer.read()
        raw_text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
        event = json.loads(raw_text) if raw_text else {}
        if not isinstance(event, dict):
            return _emit(_allow())
        return _emit(evaluate_event(event))
    except Exception as exc:
        _log_hook(f"Recovered from error: {exc}")
        return _emit(_allow("hook_recovered"))


if __name__ == "__main__":
    raise SystemExit(main())
