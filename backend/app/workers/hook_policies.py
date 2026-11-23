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
    "IGNORE_TARGET_FILES",
    "cleanup_transient_hook_policy",
    "sync_ignore_files",
    "write_transient_hook_policy",
]

HOOK_SUPPORTED_TOOLS: Final[frozenset[str]] = frozenset(
    {"claude_code", "codex", "antigravity", "agy_headless"}
)
IGNORE_TARGET_FILES: Final[tuple[str, ...]] = (
    ".geminiignore",
    ".aiexclude",
    ".clineignore",
    ".graphifyignore",
)
_IGNORE_BEGIN: Final[str] = "# GLADRON:BEGIN ignore"
_IGNORE_END: Final[str] = "# GLADRON:END ignore"
_MANAGED_IGNORE_LINES: Final[tuple[str, ...]] = (
    ".venv/",
    "node_modules/",
    "dist/",
    "build/",
    "target/",
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "uv.lock",
    "graphify-out/",
    ".gladron_brain/archive/",
    "__pycache__/",
    ".pytest_cache/",
    ".env",
    ".env.*",
    "secrets/",
    "credentials/",
)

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


def _hooks_scripts_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "scripts" / "hooks"


def _write_antigravity_hooks_json(worktree: Path) -> Path:
    """Write or merge Gladron-managed entries into `<worktree>/.agents/hooks.json`."""
    agents_dir = resolve_within(worktree / ".agents", [worktree], must_exist=False)
    agents_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = agents_dir / "hooks.json"

    existing: dict[str, object] = {}
    if hooks_path.is_file():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing = dict(loaded)
        except (OSError, json.JSONDecodeError):
            existing = {}

    raw_hooks = existing.get("hooks")
    hooks_map: dict[str, list[dict[str, object]]] = {}
    if isinstance(raw_hooks, dict):
        for k, v in raw_hooks.items():
            if isinstance(v, list):
                hooks_map[str(k)] = [
                    dict(item)
                    for item in v
                    if isinstance(item, dict) and item.get("_managed_by") != "gladron_core"
                ]

    scripts_dir = _hooks_scripts_dir()
    py_exe = Path(sys.executable).resolve().as_posix()
    pre_tool_script = (scripts_dir / "agy_pre_tool_guard.py").resolve().as_posix()
    lifecycle_script = (scripts_dir / "agy_invocation_breaker.py").resolve().as_posix()

    gladron_entries: dict[str, dict[str, object]] = {
        "PreToolUse": {
            "_managed_by": "gladron_core",
            "matcher": "*",
            "hooks": [
                {
                    "type": "command",
                    "command": f'"{py_exe}" "{pre_tool_script}"',
                }
            ],
        },
        "PreInvocation": {
            "_managed_by": "gladron_core",
            "hooks": [
                {
                    "type": "command",
                    "command": f'"{py_exe}" "{lifecycle_script}"',
                }
            ],
        },
        "Stop": {
            "_managed_by": "gladron_core",
            "hooks": [
                {
                    "type": "command",
                    "command": f'"{py_exe}" "{lifecycle_script}"',
                }
            ],
        },
    }

    for event_name, entry in gladron_entries.items():
        bucket = hooks_map.setdefault(event_name, [])
        bucket.append(entry)

    existing["hooks"] = hooks_map
    hooks_path.write_text(
        json.dumps(existing, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return hooks_path


def write_transient_hook_policy(
    worktree: Path,
    *,
    tool_id: str,
    policy: AcpPermissionPolicy,
) -> Path | None:
    """Write ephemeral hook config (`.agents/hooks.json` for Antigravity, `.gladron/hooks` for others)."""
    clean_tool = tool_id.strip().lower()
    if clean_tool not in HOOK_SUPPORTED_TOOLS:
        return None

    if clean_tool in ("antigravity", "agy_headless"):
        return _write_antigravity_hooks_json(worktree)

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
    """Remove ephemeral `.gladron/hooks` and strip only Gladron-managed entries from `.agents/hooks.json`."""
    hooks_dir = resolve_within(worktree / ".gladron" / "hooks", [worktree], must_exist=False)
    if hooks_dir.exists():
        shutil.rmtree(hooks_dir, ignore_errors=True)

    agents_hooks = resolve_within(worktree / ".agents" / "hooks.json", [worktree], must_exist=False)
    if not agents_hooks.is_file():
        return
    try:
        loaded = json.loads(agents_hooks.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(loaded, dict):
        return
    raw_hooks = loaded.get("hooks")
    if not isinstance(raw_hooks, dict):
        return

    cleaned_hooks: dict[str, list[dict[str, object]]] = {}
    for k, v in raw_hooks.items():
        if isinstance(v, list):
            kept = [
                dict(item)
                for item in v
                if isinstance(item, dict) and item.get("_managed_by") != "gladron_core"
            ]
            if kept:
                cleaned_hooks[str(k)] = kept

    if cleaned_hooks:
        loaded["hooks"] = cleaned_hooks
        agents_hooks.write_text(
            json.dumps(loaded, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    else:
        agents_hooks.unlink(missing_ok=True)


def sync_ignore_files(repo_root: Path) -> list[Path]:
    """Idempotently synchronize managed Gladron ignore blocks across all 4 AI ignore files."""
    block = "\n".join([_IGNORE_BEGIN, *_MANAGED_IGNORE_LINES, _IGNORE_END]) + "\n"
    updated: list[Path] = []
    for name in IGNORE_TARGET_FILES:
        target = resolve_within(repo_root / name, [repo_root], must_exist=False)
        existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
        norm = existing.replace("\r\n", "\n").replace("\r", "\n")
        if _IGNORE_BEGIN in norm and _IGNORE_END in norm:
            start_idx = norm.index(_IGNORE_BEGIN)
            end_idx = norm.index(_IGNORE_END) + len(_IGNORE_END)
            prefix = norm[:start_idx].rstrip("\n")
            suffix = norm[end_idx:].lstrip("\n")
            parts = [p for p in (prefix, block.strip(), suffix) if p]
            new_content = "\n\n".join(parts).rstrip() + "\n"
        else:
            new_content = (norm.rstrip() + "\n\n" + block) if norm.strip() else block

        if new_content != norm or not target.is_file():
            target.write_text(new_content, encoding="utf-8", newline="\n")
        updated.append(target)
    return updated
