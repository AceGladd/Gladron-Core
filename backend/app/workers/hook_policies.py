"""Transient PreToolUse hook guardrails for external coding CLIs (V7-P4)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Final

from app.core.paths import resolve_within
from app.workers.acp_adapter import AcpPermissionPolicy

__all__ = [
    "HOOK_SUPPORTED_TOOLS",
    "cleanup_transient_hook_policy",
    "write_transient_hook_policy",
]

HOOK_SUPPORTED_TOOLS: Final[frozenset[str]] = frozenset({"claude_code", "codex"})

_GUARD_SCRIPT: Final[str] = '''"""Gladron transient PreToolUse guardrail (exits 2 to block)."""
from __future__ import annotations
import json
import re
import sys
from pathlib import Path

POLICY = json.loads(Path(__file__).with_name("policy.json").read_text(encoding="utf-8"))
RAW = sys.stdin.read().strip()
EVENT = json.loads(RAW) if RAW else {}
TOOL = str(EVENT.get("tool_name") or EVENT.get("tool") or "").lower()
INPUT = EVENT.get("tool_input") if isinstance(EVENT.get("tool_input"), dict) else {}

def _norm(p: str) -> str:
    s = p.strip().replace("\\\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/").lower()

def _matches(path: str, prefixes: list[str]) -> bool:
    n = _norm(path)
    return any(n == _norm(x).rstrip("/") or n.startswith(_norm(x).rstrip("/") + "/") for x in prefixes if x)

if TOOL in {"write", "edit", "multiedit", "write_file", "edit_file"}:
    target = str(INPUT.get("file_path") or INPUT.get("path") or "")
    if _matches(target, POLICY.get("protected_paths", [])):
        sys.stderr.write(f"GLADRON BLOCK: protected path {target}\\n")
        raise SystemExit(2)
    writable = POLICY.get("writable_paths", [])
    if writable and not _matches(target, writable):
        sys.stderr.write(f"GLADRON BLOCK: out-of-scope write {target}\\n")
        raise SystemExit(2)
elif TOOL in {"read", "read_file"}:
    target = str(INPUT.get("file_path") or INPUT.get("path") or "")
    if _matches(target, POLICY.get("already_injected_files", [])):
        sys.stderr.write(f"GLADRON BLOCK: {target} already in Zone C; use gladron_slice\\n")
        raise SystemExit(2)
elif TOOL in {"bash", "terminal", "shell"}:
    cmd = str(INPUT.get("command") or "")
    if re.search(r"(?i)\\bgit\\s+push\\b", cmd):
        sys.stderr.write("GLADRON BLOCK: git push is forbidden\\n")
        raise SystemExit(2)
    if POLICY.get("block_root_grep", True) and re.search(r"(?i)(?:^|\\s)grep\\s+-[a-z]*r", cmd):
        sys.stderr.write("GLADRON BLOCK: use MCP gladron_find instead of grep -r\\n")
        raise SystemExit(2)

raise SystemExit(0)
'''


def write_transient_hook_policy(
    worktree: Path,
    *,
    tool_id: str,
    policy: AcpPermissionPolicy,
) -> Path | None:
    """Write ephemeral PreToolUse hook config + deterministic guard.py inside worktree/.gladron/hooks/."""
    if tool_id.strip().lower() not in HOOK_SUPPORTED_TOOLS:
        return None

    hooks_dir = resolve_within(worktree / ".gladron" / "hooks", [worktree], must_exist=False)
    hooks_dir.mkdir(parents=True, exist_ok=True)

    policy_path = hooks_dir / "policy.json"
    policy_path.write_text(
        json.dumps(policy.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    guard_path = hooks_dir / "guard.py"
    guard_path.write_text(_GUARD_SCRIPT, encoding="utf-8", newline="\n")

    manifest_path = hooks_dir / "pre_tool_use.json"
    manifest = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "onFailure": "block",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'"{sys.executable}" "{guard_path.as_posix()}"',
                        }
                    ],
                }
            ]
        }
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest_path


def cleanup_transient_hook_policy(worktree: Path) -> None:
    """Remove ephemeral .gladron/hooks directory so no hook config leaks into commits."""
    hooks_dir = resolve_within(worktree / ".gladron" / "hooks", [worktree], must_exist=False)
    if hooks_dir.exists():
        shutil.rmtree(hooks_dir, ignore_errors=True)
