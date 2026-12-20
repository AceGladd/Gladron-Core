"""Automatic background Dev Brain hook for Antigravity, Claude Code, and Codex (V8.1 / AvenoxBeyin v3.28).

Responsibilities (zero LLM cost, fail-open, <200ms):
  1. `pre-invocation` / `session-start`: Once per conversation, injects compact `.devbrain/` context
     (Last-Session card + active Threads + Rules + Confirmed Lessons) so every new session wakes up
     with full cross-tool project memory.
  2. `pre-tool-use`: Narrow surgical guard ONLY — blocks reading/searching forbidden paths (e.g.,
     `archive_refs/` legacy specs) and blocks `git push`. Does NOT clamp legitimate spec reads or
     ban subagents.
  3. `stop`: Incrementally refreshes local SQLite FTS5 passage & code retrieval indexes inside
     `<runtime_root>` so background search stays fresh across sessions.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Final

_STATE_RETENTION_S: Final[int] = 7 * 24 * 60 * 60
_MAX_INJECT_CHARS: Final[int] = 3_600
_GIT_PUSH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\bgit\b(?:\s+(?:-[A-Za-z]|--[A-Za-z0-9-]+(?:=\S+)?)(?:\s+(?![-;|&])\S+)?)*\s+push\b"
)
_READ_OR_SEARCH_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "read",
        "read_file",
        "view_file",
        "fs/read_text_file",
        "grep_search",
        "find_by_name",
        "search_files",
        "glob",
        "grep",
    }
)
_SHELL_TOOLS: Final[frozenset[str]] = frozenset(
    {"bash", "run_command", "terminal", "shell", "powershell", "pwsh", "exec_command", "cmd"}
)
_PATCH_OR_EDIT_TOOLS: Final[frozenset[str]] = frozenset(
    {"apply_patch", "edit_file", "write_file", "str_replace_editor"}
)


def _read_stdin_json() -> dict[str, object]:
    try:
        raw = sys.stdin.read()
        cleaned = raw.lstrip("\ufeff").strip()
        if not cleaned:
            return {}
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _emit(payload: dict[str, object]) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


def _atomic_write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{uuid.uuid4().hex}"
    tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(path)


def _sweep_old_state(state_dir: Path) -> None:
    cutoff = time.time() - _STATE_RETENTION_S
    with contextlib.suppress(OSError):
        for item in state_dir.glob("start-*.json"):
            if not item.is_symlink() and item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)


def _read_trimmed(path: Path, max_chars: int, *, from_tail: bool = False) -> str:
    if not path.is_file() or path.is_symlink():
        return ""
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    if len(raw) <= max_chars:
        return raw
    if from_tail:
        tail = raw[-max_chars:]
        nl = tail.find("\n")
        return tail[nl + 1 :].lstrip() if nl != -1 and nl < len(tail) - 1 else tail
    head = raw[:max_chars]
    nl = head.rfind("\n")
    return head[:nl].rstrip() if nl > 0 else head


def build_startup_context(brain_root: Path) -> str:
    """Assemble compact, secret-free startup context from `.devbrain/` Markdown files."""
    sections: list[str] = [
        "[DEV BRAIN CONTEXT — portable project memory from `.devbrain/`]",
        (
            "Use `gladron_brain_recall` / `gladron_brain_learn` / `gladron_brain_checkpoint` "
            "(or `python .devbrain/scripts/brain_cli.py`) to keep cross-tool memory updated."
        ),
    ]
    pieces: tuple[tuple[str, str, int, bool], ...] = (
        ("Last Session", "Last-Session.md", 1_000, True),
        ("Active Threads", "Threads.md", 800, False),
        ("Active Rules", "Rules.md", 700, False),
        ("Confirmed Lessons", "knowledge/Lessons.md", 900, False),
    )
    for title, rel, cap, tail in pieces:
        text = _read_trimmed(brain_root / rel, cap, from_tail=tail)
        if text:
            sections.append(f"## {title}\n{text}")
    combined = "\n\n".join(sections)
    if len(combined) > _MAX_INJECT_CHARS:
        combined = combined[: _MAX_INJECT_CHARS - 20].rstrip() + "\n[...truncated...]"
    return combined


def _load_forbidden_patterns(brain_root: Path) -> tuple[str, ...]:
    policy_path = brain_root / "policy.json"
    if policy_path.is_file() and not policy_path.is_symlink():
        with contextlib.suppress(OSError, json.JSONDecodeError, ValueError):
            raw = json.loads(policy_path.read_text(encoding="utf-8-sig", errors="replace"))
            if isinstance(raw, dict) and isinstance(raw.get("forbidden_paths"), list):
                return tuple(
                    str(x).strip().replace("\\", "/").lower()
                    for x in raw["forbidden_paths"]
                    if str(x).strip()
                )
    return ()


def _matches_forbidden(target: str, forbidden: tuple[str, ...]) -> str | None:
    if not target or not forbidden:
        return None
    norm = target.strip().replace("\\", "/").lower()
    for pat in forbidden:
        clean = pat.rstrip("/")
        if not clean:
            continue
        if (
            norm == clean
            or norm.startswith(clean + "/")
            or f"/{clean}/" in norm
            or norm.endswith("/" + clean)
            or (clean.endswith((".md", ".pdf", ".docx")) and clean in norm)
        ):
            return pat
    return None


def handle_pre_invocation(
    payload: dict[str, object],
    *,
    brain_root: Path,
    runtime_root: Path,
    client: str,
) -> dict[str, object]:
    """Inject compact `.devbrain/` context once per conversation."""
    if (
        os.environ.get("DEVBRAIN_HOOK_DISABLED") == "1"
        or os.environ.get("GLADRON_INTERNAL_AUDIT") == "1"
    ):
        return {}
    inv_num = payload.get("invocationNum")
    if isinstance(inv_num, int) and inv_num > 0:
        return {}
    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "").strip()
    if not conv_id:
        conv_id = "anonymous"

    state_dir = runtime_root / "hook_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    _sweep_old_state(state_dir)
    key = hashlib.sha256(f"{client}:{conv_id}".encode()).hexdigest()[:24]
    marker = state_dir / f"start-{key}.json"
    if marker.is_file():
        return {}

    context = build_startup_context(brain_root)
    if not context.strip():
        return {}
    _atomic_write_json(marker, {"ts": int(time.time()), "client": client})

    if client == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }


def _deny_tool(client: str, reason: str) -> dict[str, object]:
    if client == "antigravity":
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _allow_tool(client: str) -> dict[str, object]:
    if client == "antigravity":
        return {"decision": "allow"}
    return {}


def handle_pre_tool_use(
    payload: dict[str, object],
    *,
    brain_root: Path,
    client: str = "antigravity",
) -> dict[str, object]:
    """Block only forbidden legacy paths and `git push` — zero quality-limiting clamps."""
    if (
        os.environ.get("DEVBRAIN_HOOK_DISABLED") == "1"
        or os.environ.get("GLADRON_INTERNAL_AUDIT") == "1"
    ):
        return _allow_tool(client)
    raw_tc = payload.get("toolCall")
    tc_dict: dict[str, object] = raw_tc if isinstance(raw_tc, dict) else {}
    tool = str(
        payload.get("tool_name")
        or payload.get("tool")
        or tc_dict.get("name")
        or ""
    ).strip().lower()
    raw_input = payload.get("tool_input")
    if isinstance(raw_input, dict):
        tool_input: dict[str, object] = raw_input
    else:
        raw_args = tc_dict.get("args")
        tool_input = raw_args if isinstance(raw_args, dict) else {}

    forbidden = _load_forbidden_patterns(brain_root)

    if tool in _READ_OR_SEARCH_TOOLS and forbidden:
        for field_name in ("Path", "path", "file_path", "SearchPath", "DirectoryPath", "pattern"):
            raw_val = tool_input.get(field_name)
            if isinstance(raw_val, str):
                hit = _matches_forbidden(raw_val, forbidden)
                if hit is not None:
                    return _deny_tool(
                        client,
                        (
                            f"DEVBRAIN POLICY BLOCK: '{hit}' is strictly forbidden legacy reference material "
                            "(see AGENTS.md §0). Use only canonical blueprint files."
                        ),
                    )

    if tool in _SHELL_TOOLS:
        cmd = str(tool_input.get("CommandLine") or tool_input.get("command") or "")
        if _GIT_PUSH_RE.search(cmd):
            return _deny_tool(
                client,
                "DEVBRAIN POLICY BLOCK: `git push` is forbidden; local commits only.",
            )
        if forbidden:
            hit = _matches_forbidden(cmd, forbidden)
            if hit is not None:
                return _deny_tool(
                    client,
                    f"DEVBRAIN POLICY BLOCK: command references forbidden path '{hit}'.",
                )

    if tool in _PATCH_OR_EDIT_TOOLS and forbidden:
        for field_name in ("Path", "path", "file_path", "patch", "input"):
            raw_val = tool_input.get(field_name)
            if isinstance(raw_val, str):
                hit = _matches_forbidden(raw_val, forbidden)
                if hit is not None:
                    return _deny_tool(
                        client,
                        f"DEVBRAIN POLICY BLOCK: patch/edit targets forbidden path '{hit}'.",
                    )

    return _allow_tool(client)


def handle_stop(
    *,
    repo_root: Path,
    brain_root: Path,
    runtime_root: Path,
) -> dict[str, object]:
    """Incrementally refresh local PassageRetriever and HybridRetriever indexes (fail-open)."""
    with contextlib.suppress(Exception):
        backend_dir = str(Path(__file__).resolve().parents[2])
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB, HybridRetriever
        from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever

        passages = PassageRetriever(runtime_root / PASSAGE_INDEX_DB, [brain_root])
        passages.ensure_fresh_index()
        code_idx = HybridRetriever(runtime_root / RETRIEVAL_INDEX_DB, repo_root)
        code_idx.sync_delta()
    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dev Brain automatic background hook runner")
    parser.add_argument(
        "event",
        choices=("pre-invocation", "session-start", "pre-tool-use", "stop"),
    )
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--brain-root", required=True)
    parser.add_argument("--runtime-root", default="")
    parser.add_argument("--client", default="antigravity", choices=("antigravity", "claude", "codex"))
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    brain_root = Path(args.brain_root).resolve()
    runtime_root = Path(args.runtime_root).resolve() if args.runtime_root else (brain_root / ".runtime")
    payload = _read_stdin_json()

    try:
        if args.event in ("pre-invocation", "session-start"):
            out = handle_pre_invocation(
                payload,
                brain_root=brain_root,
                runtime_root=runtime_root,
                client=args.client,
            )
            return _emit(out)
        if args.event == "pre-tool-use":
            out = handle_pre_tool_use(payload, brain_root=brain_root, client=args.client)
            return _emit(out)
        out = handle_stop(repo_root=repo_root, brain_root=brain_root, runtime_root=runtime_root)
        return _emit(out)
    except Exception:
        # Fail-open: never break the user's coding session
        return _emit({})


if __name__ == "__main__":
    raise SystemExit(main())
