"""Canonical 6-IDE adapter compiler producing portable `.devbrain/` and machine-local IDE configs."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.edge_binary import resolve_edge_binary, run_edge_exclude, run_edge_junction
from app.core.errors import ExecError
from app.core.redactor import get_redactor
from app.core.types import FrozenModel
from app.sync.companion import build_edge_mcp_args

IdeName = Literal["antigravity", "codex", "claude", "gemini", "cursor", "opencode"]
ALL_IDES: Final[tuple[IdeName, ...]] = (
    "antigravity",
    "codex",
    "claude",
    "gemini",
    "cursor",
    "opencode",
)
MANIFEST_SCHEMA_VERSION: Final[int] = 2

_CORE_TOOLS: Final[tuple[str, ...]] = (
    "gladron_brain_recall",
    "gladron_brain_learn",
    "gladron_brain_checkpoint",
    "gladron_brain_status",
    "gladron_query_output",
)

_MACHINE_LOCAL_EXCLUDES: Final[tuple[str, ...]] = (
    ".agents/mcp_config.json",
    ".agents/hooks.json",
    ".agents/rules/",
    ".codex/config.toml",
    ".codex/hooks.json",
    ".mcp.json",
    ".claude/settings.local.json",
    ".claude/skills/",
    ".gemini/settings.json",
    ".cursor/mcp.json",
    ".cursor/hooks.json",
    "opencode.jsonc",
    ".opencode/",
)


class PlanDiffEntry(FrozenModel):
    """Single key-level dry-run plan entry before writing to disk."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    key_path: list[str] = Field(default_factory=list)
    action: Literal["create", "update", "unchanged", "skip"]
    zone: Literal["portable", "machine_local"]
    risk_warning: str | None = None


class SyncResult(FrozenModel):
    """Outcome of compiling and applying `.devbrain/` plus selected IDE adapters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    written_files: list[str] = Field(default_factory=list)
    skipped_files: list[str] = Field(default_factory=list)
    excluded_paths: dict[str, bool] = Field(default_factory=dict)
    needs_codex_retrust: bool = False
    warnings: list[str] = Field(default_factory=list)
    plan: list[PlanDiffEntry] = Field(default_factory=list)
    manifest_sha256: str = ""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    tmp.write_text(content, encoding="utf-8", newline="\n")
    tmp.replace(path)


def _edge_cmd_path(edge_binary_path: Path | None) -> str:
    if edge_binary_path is not None:
        return edge_binary_path.as_posix()
    resolved = resolve_edge_binary()
    if resolved is not None:
        return resolved.as_posix()
    return "gladron-edge.exe" if os.name == "nt" else "gladron-edge"


_BEGIN_MARKER: Final[str] = "<!-- GLADRON:BEGIN generated-rules -->"
_END_MARKER: Final[str] = "<!-- GLADRON:END generated-rules -->"
_GLADRON_POINTER_BLOCK: Final[str] = (
    f"{_BEGIN_MARKER}\n"
    "<!-- Gladron Core regenerates this block (rules, code-map instructions, tech-lock summary). "
    "Do not edit between the markers. -->\n"
    "- Portable Gladron v2.0 memory lives in `.devbrain/` "
    "(`Core.md`, `Rules.md`, `Glossary.md`, `Lessons.md`, `Decisions.md`, `policy.json`).\n"
    "- Mandatory strict hooks (`gladron-edge`) enforce git-push block, destructive-shell block, "
    "secret/PII redaction, anti-stub, and anti-quality-weakening across all 6 IDEs.\n"
    "- Recall relevant context via `gladron_brain_recall` before multi-file edits; "
    "record verified fixes via `gladron_brain_learn` and hand off via `gladron_brain_checkpoint`.\n"
    f"{_END_MARKER}"
)


def _merge_agents_md(repo_root: Path, default_body: str) -> str:
    """Preserve existing AGENTS.md rules and update only the Gladron marker block."""
    agents_path = repo_root / "AGENTS.md"
    if not agents_path.is_file():
        return default_body
    existing = agents_path.read_text(encoding="utf-8")
    begin_idx = existing.find(_BEGIN_MARKER)
    end_idx = existing.find(_END_MARKER)
    if begin_idx != -1 and end_idx != -1 and end_idx > begin_idx:
        after_end = end_idx + len(_END_MARKER)
        return existing[:begin_idx] + _GLADRON_POINTER_BLOCK + existing[after_end:]
    sep = "\n\n" if existing and not existing.endswith("\n\n") else ""
    if existing.endswith("\n") and not existing.endswith("\n\n"):
        sep = "\n"
    return existing + sep + _GLADRON_POINTER_BLOCK + "\n"


def _render_portable_files(repo_root: Path) -> dict[str, tuple[str, bool]]:
    """Return mapping `rel_path -> (content, preserve_if_exists)` for portable zone files."""
    redactor = get_redactor()
    default_agents_md = (
        "# AGENTS.md\n\n"
        "Portable project instructions managed by Gladron Brain.\n\n"
        "## Working Rules\n"
        "- Recall relevant project context via `gladron_brain_recall` before multi-file edits.\n"
        "- Record verified fixes via `gladron_brain_learn` with evidence receipts.\n"
        "- Never push to remote repositories from automated hooks.\n"
        "- Never write PII, OS usernames, secrets, or `<private>` blocks into portable files.\n\n"
        f"{_GLADRON_POINTER_BLOCK}\n"
    )
    agents_md = _merge_agents_md(repo_root, default_agents_md)
    core_md = "# Core\n\nPortable Gladron v2.0 memory source of truth. Keep all paths repo-relative.\n"
    rules_md = (
        "# Rules (Mandatory Strict Enforcement)\n\n"
        "- All quality and safety rules are enforced automatically by `gladron-edge` "
        "hooks across all 6 IDEs.\n"
        "- Blocked automatically: `git push`, destructive shell (`rm -rf /`, "
        "`git reset --hard`, `git clean -f`), `.env` exfiltration, secrets in network "
        "commands or writes, `TODO`/`FIXME`/`NotImplementedError` stubs, bare "
        "`# type: ignore`, `@ts-ignore`, and test skips.\n"
        "- Run lint, strict typecheck, and tests before finalizing changes and record "
        "handoff via `gladron_brain_checkpoint`.\n"
        "- Prefer lossless output externalization over lossy shell rewriting.\n"
    )
    glossary_md = (
        "# Glossary\n\n"
        "- auth: authentication, kimlik dogrulama, login\n"
        "- db: database, veritabani, sqlite, wal\n"
        "- hook: lifecycle guard, kanca\n"
    )
    policy_json = (
        json.dumps(
            {
                "schema_version": 2,
                "enforcement_mode": "strict",
                "forbidden_paths": ["archive_refs/"],
                "block_git_push": True,
                "block_destructive_shell": True,
                "block_env_exfiltration": True,
                "block_secrets_in_network_commands": True,
                "block_secrets_in_writes": True,
                "block_stubs_in_writes": True,
                "block_quality_weakening": True,
                "enforce_freshness_in_devbrain": True,
                "auto_capture_observations": True,
                "enforce_verify_on_stop": True,
                "freshness_window_days": 14,
            },
            indent=2,
        )
        + "\n"
    )
    skill_md = (
        "---\n"
        "name: gladron-verify\n"
        "description: Run project verification gates and report evidence before handoff.\n"
        "---\n\n"
        "# Gladron Verify Skill\n\n"
        "1. Run lint, strict typecheck, and unit tests.\n"
        "2. Confirm zero secrets or local user paths in git diff.\n"
        "3. Record handoff summary with `gladron_brain_checkpoint`.\n"
    )
    lessons_md = "# Lessons\n\n"
    decisions_md = "# Decisions\n\n"

    _ = repo_root
    return {
        "AGENTS.md": (redactor.redact(agents_md), False),
        ".devbrain/Core.md": (redactor.redact(core_md), False),
        ".devbrain/Rules.md": (redactor.redact(rules_md), False),
        ".devbrain/Glossary.md": (redactor.redact(glossary_md), False),
        ".devbrain/policy.json": (policy_json, False),
        ".agents/skills/gladron-verify/SKILL.md": (skill_md, False),
        ".devbrain/Lessons.md": (lessons_md, True),
        ".devbrain/Decisions.md": (decisions_md, True),
    }


def _render_ide_files(
    repo_root: Path,
    selected_ides: Sequence[IdeName],
    *,
    companion_enabled: bool,
    edge_cmd: str,
) -> tuple[dict[str, str], list[str]]:
    """Return mapping `rel_path -> content` for machine-local IDE configs and warnings."""
    files: dict[str, str] = {}
    warnings: list[str] = []
    mcp_args = build_edge_mcp_args(repo_root, companion_active=companion_enabled)
    ides = set(selected_ides)

    if "antigravity" in ides:
        ag_mcp = {
            "mcpServers": {
                "gladron_devbrain": {
                    "command": edge_cmd,
                    "args": mcp_args,
                    "eager": list(_CORE_TOOLS),
                }
            }
        }
        ag_hooks = {
            "hooks": {
                "SessionStart": [
                    {
                        "command": edge_cmd,
                        "args": ["hook", "--client", "antigravity", "--event", "session-start"],
                    }
                ],
                "PreToolUse": [
                    {
                        "command": edge_cmd,
                        "args": ["hook", "--client", "antigravity", "--event", "pre-tool-use"],
                    }
                ],
                "PostToolUse": [
                    {
                        "command": edge_cmd,
                        "args": ["hook", "--client", "antigravity", "--event", "post-tool-use"],
                    }
                ],
                "Stop": [
                    {"command": edge_cmd, "args": ["hook", "--client", "antigravity", "--event", "stop"]}
                ],
            }
        }
        files[".agents/mcp_config.json"] = json.dumps(ag_mcp, indent=2) + "\n"
        files[".agents/hooks.json"] = json.dumps(ag_hooks, indent=2) + "\n"
        files[".agents/rules/gladron-core.md"] = (
            "# Gladron Core Rules\n\n"
            "- Keep changes strictly scoped and verified.\n"
            "- Never emit secrets or local user paths in portable memory.\n"
        )

    if "codex" in ides:
        args_toml = ", ".join(json.dumps(a) for a in mcp_args)
        tools_toml = ", ".join(json.dumps(t) for t in _CORE_TOOLS)
        files[".codex/config.toml"] = (
            "[mcp_servers.gladron_devbrain]\n"
            f'command = "{edge_cmd}"\n'
            f"args = [{args_toml}]\n"
            "startup_timeout_sec = 30\n"
            f"enabled_tools = [{tools_toml}]\n"
            'default_tools_approval_mode = "writes"\n'
        )
        codex_hooks = {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "startup|resume|clear|compact",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client codex --event session-start',
                                "commandWindows": f'"{edge_cmd}" hook --client codex --event session-start',
                                "timeout": 5,
                            }
                        ],
                    }
                ],
                "PreToolUse": [
                    {
                        "matcher": ".*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client codex --event pre-tool-use',
                                "commandWindows": f'"{edge_cmd}" hook --client codex --event pre-tool-use',
                                "timeout": 5,
                            }
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": ".*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client codex --event post-tool-use',
                                "commandWindows": f'"{edge_cmd}" hook --client codex --event post-tool-use',
                                "timeout": 5,
                            }
                        ],
                    }
                ],
                "Stop": [
                    {
                        "matcher": "",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client codex --event stop',
                                "commandWindows": f'"{edge_cmd}" hook --client codex --event stop',
                                "timeout": 5,
                            }
                        ],
                    }
                ],
                "SessionEnd": [
                    {
                        "matcher": "",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client codex --event session-end',
                                "commandWindows": f'"{edge_cmd}" hook --client codex --event session-end',
                                "timeout": 5,
                            }
                        ],
                    }
                ],
            }
        }
        files[".codex/hooks.json"] = json.dumps(codex_hooks, indent=2) + "\n"

    if "claude" in ides:
        claude_mcp = {
            "mcpServers": {
                "gladron_devbrain": {
                    "command": edge_cmd,
                    "args": mcp_args,
                }
            }
        }
        claude_local = {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client claude --event session-start',
                            }
                        ],
                    }
                ],
                "PreToolUse": [
                    {
                        "matcher": "Bash|PowerShell|Write|Edit|MultiEdit|NotebookEdit",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client claude --event pre-tool-use',
                                "onFailure": "block",
                            }
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "Bash|PowerShell|Write|Edit|MultiEdit|NotebookEdit",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client claude --event post-tool-use',
                            }
                        ],
                    }
                ],
                "Stop": [
                    {
                        "matcher": "",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client claude --event stop',
                            }
                        ],
                    }
                ],
                "SessionEnd": [
                    {
                        "matcher": "",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client claude --event session-end',
                            }
                        ],
                    }
                ],
            }
        }
        files[".mcp.json"] = json.dumps(claude_mcp, indent=2) + "\n"
        files[".claude/settings.local.json"] = json.dumps(claude_local, indent=2) + "\n"

    if "gemini" in ides:
        gemini_settings = {
            "mcpServers": {
                "gladron_devbrain": {
                    "command": edge_cmd,
                    "args": mcp_args,
                    "timeout": 30000,
                }
            },
            "hooks": {
                "SessionStart": [
                    {
                        "command": f'"{edge_cmd}" hook --client gemini --event SessionStart',
                        "timeout": 5000,
                    }
                ],
                "BeforeTool": [
                    {
                        "command": f'"{edge_cmd}" hook --client gemini --event BeforeTool',
                        "timeout": 5000,
                    }
                ],
                "AfterTool": [
                    {
                        "command": f'"{edge_cmd}" hook --client gemini --event AfterTool',
                        "timeout": 5000,
                    }
                ],
                "SessionEnd": [
                    {
                        "command": f'"{edge_cmd}" hook --client gemini --event SessionEnd',
                        "timeout": 5000,
                    }
                ],
            },
        }
        files[".gemini/settings.json"] = json.dumps(gemini_settings, indent=2) + "\n"

    if "cursor" in ides:
        if (repo_root / ".claude" / "settings.json").is_file():
            warnings.append(
                "Detected .claude/settings.json alongside Cursor hooks; verify no duplicate hook firing."
            )
        cursor_mcp = {
            "mcpServers": {
                "gladron_devbrain": {
                    "command": edge_cmd,
                    "args": mcp_args if mcp_args else ["mcp", "--repo-root", "."],
                }
            }
        }
        cursor_hooks = {
            "version": 1,
            "hooks": {
                "sessionStart": [
                    {
                        "command": f'"{edge_cmd}" hook --client cursor --event sessionStart',
                        "failClosed": True,
                    }
                ],
                "beforeShellExecution": [
                    {
                        "command": f'"{edge_cmd}" hook --client cursor --event beforeShellExecution',
                        "failClosed": True,
                    }
                ],
                "preToolUse": [
                    {
                        "command": f'"{edge_cmd}" hook --client cursor --event preToolUse',
                        "matcher": "Shell|Write|Edit|MultiEdit",
                        "failClosed": True,
                    }
                ],
                "afterFileEdit": [
                    {
                        "command": f'"{edge_cmd}" hook --client cursor --event afterFileEdit',
                    }
                ],
                "stop": [
                    {
                        "command": f'"{edge_cmd}" hook --client cursor --event stop',
                    }
                ],
            },
        }
        files[".cursor/mcp.json"] = json.dumps(cursor_mcp, indent=2) + "\n"
        files[".cursor/hooks.json"] = json.dumps(cursor_hooks, indent=2) + "\n"

    if "opencode" in ides:
        opencode_cfg = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                "gladron_devbrain": {
                    "type": "local",
                    "command": [edge_cmd, *mcp_args],
                    "environment": {"GLADRON_CLIENT": "opencode"},
                }
            },
            "permission": {"bash": "ask", "edit": "ask"},
        }
        edge_cmd_js = json.dumps(edge_cmd)
        files["opencode.jsonc"] = json.dumps(opencode_cfg, indent=2) + "\n"
        files[".opencode/plugins/gladron-guard.ts"] = (
            'import { spawnSync } from "node:child_process";\n'
            'import { Plugin } from "@opencode-ai/plugin";\n\n'
            f"const EDGE_BIN = {edge_cmd_js};\n\n"
            "export default Plugin.define({\n"
            '  id: "gladron-guard",\n'
            "  setup(ctx) {\n"
            "    return {\n"
            "      tool: {\n"
            "        execute: {\n"
            "          before(input) {\n"
            "            const cmd = String(input?.command ?? '');\n"
            "            const hookArgs = [\n"
            "              'hook', '--client', 'opencode', '--event', 'pre-tool-use',\n"
            "            ];\n"
            "            const payload = JSON.stringify({\n"
            "              tool_name: String(input?.tool ?? 'bash'),\n"
            "              tool_input: input ?? {},\n"
            "            });\n"
            "            const res = spawnSync(EDGE_BIN, hookArgs, {\n"
            "              input: payload,\n"
            "              encoding: 'utf-8',\n"
            "              timeout: 5000,\n"
            "            });\n"
            "            if (res.stdout) {\n"
            "              try {\n"
            "                const parsed = JSON.parse(res.stdout.trim());\n"
            "                if (parsed?.decision === 'deny') {\n"
            "                  const msg = String(\n"
            "                    parsed.reason ?? 'Blocked by Gladron strict policy.',\n"
            "                  );\n"
            "                  throw new Error(msg);\n"
            "                }\n"
            "              } catch (err) {\n"
            "                if (\n"
            "                  err instanceof Error &&\n"
            "                  err.message.startsWith('Blocked by Gladron')\n"
            "                ) {\n"
            "                  throw err;\n"
            "                }\n"
            "              }\n"
            "            } else if (/\\bgit\\b.*\\bpush\\b|\\brm\\s+-rf\\s+\\/\\b/i.test(cmd)) {\n"
            '              throw new Error("Blocked by Gladron policy: forbidden shell command.");\n'
            "            }\n"
            "            return ctx;\n"
            "          },\n"
            "        },\n"
            "      },\n"
            "    };\n"
            "  },\n"
            "});\n"
        )

    return files, warnings


def _classify_action(
    path: Path, new_content: str, *, preserve_if_exists: bool
) -> Literal["create", "update", "unchanged", "skip"]:
    if not path.is_file():
        return "create"
    if preserve_if_exists:
        return "skip"
    existing = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    return "unchanged" if existing == new_content.replace("\r\n", "\n") else "update"


def plan_sync(
    repo_root: Path,
    selected_ides: Sequence[IdeName],
    *,
    companion_enabled: bool = False,
    edge_binary_path: Path | None = None,
) -> list[PlanDiffEntry]:
    """Compute a key-level dry-run plan diff before touching disk."""
    edge_cmd = _edge_cmd_path(edge_binary_path)
    entries: list[PlanDiffEntry] = []

    for rel, (content, preserve) in _render_portable_files(repo_root).items():
        action = _classify_action(repo_root / rel, content, preserve_if_exists=preserve)
        entries.append(PlanDiffEntry(path=rel, key_path=[rel], action=action, zone="portable"))

    ide_files, warnings = _render_ide_files(
        repo_root,
        selected_ides,
        companion_enabled=companion_enabled,
        edge_cmd=edge_cmd,
    )
    warn_text = warnings[0] if warnings else None
    for rel, content in ide_files.items():
        action = _classify_action(repo_root / rel, content, preserve_if_exists=False)
        entries.append(
            PlanDiffEntry(
                path=rel,
                key_path=[rel],
                action=action,
                zone="machine_local",
                risk_warning=warn_text if rel.startswith(".cursor/") else None,
            )
        )
    return entries


def apply_sync(
    repo_root: Path,
    selected_ides: Sequence[IdeName],
    *,
    companion_enabled: bool = False,
    edge_binary_path: Path | None = None,
) -> SyncResult:
    """Atomically write portable `.devbrain/` and machine-local 6-IDE adapter files."""
    resolved = repo_root.resolve()
    edge_cmd = _edge_cmd_path(edge_binary_path)
    plan = plan_sync(
        resolved,
        selected_ides,
        companion_enabled=companion_enabled,
        edge_binary_path=edge_binary_path,
    )

    written: list[str] = []
    skipped: list[str] = []
    manifest_hashes: dict[str, str] = {}
    needs_codex_retrust = False

    portable = _render_portable_files(resolved)
    for rel, (content, preserve) in portable.items():
        target = resolved / rel
        if preserve and target.is_file():
            skipped.append(rel)
            continue
        _atomic_write(target, content)
        written.append(rel)
        manifest_hashes[rel] = _sha256_text(content)

    # Append short @AGENTS.md pointer only if CLAUDE.md or GEMINI.md already exist.
    for alias in ("CLAUDE.md", "GEMINI.md"):
        alias_path = resolved / alias
        if alias_path.is_file():
            raw = alias_path.read_text(encoding="utf-8", errors="replace")
            if "@AGENTS.md" not in raw:
                _atomic_write(alias_path, raw.rstrip() + "\n\n@AGENTS.md\n")
                written.append(alias)

    ide_files, warnings = _render_ide_files(
        resolved,
        selected_ides,
        companion_enabled=companion_enabled,
        edge_cmd=edge_cmd,
    )
    for rel, content in ide_files.items():
        target = resolved / rel
        old_bytes = target.read_bytes() if target.is_file() else None
        new_bytes = content.encode("utf-8")
        if rel == ".codex/hooks.json" and old_bytes != new_bytes:
            needs_codex_retrust = True
        if old_bytes != new_bytes:
            _atomic_write(target, content)
            written.append(rel)
        else:
            skipped.append(rel)
        manifest_hashes[rel] = _sha256_text(content)

    manifest_body = (
        json.dumps(
            {
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "selected_ides": list(selected_ides),
                "companion_enabled": companion_enabled,
                "hashes": manifest_hashes,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    _atomic_write(resolved / ".devbrain" / "manifest.json", manifest_body)
    written.append(".devbrain/manifest.json")

    excluded_verified: dict[str, bool] = {}
    if (resolved / ".git").exists():
        try:
            exc_res = run_edge_exclude(resolved, _MACHINE_LOCAL_EXCLUDES, binary=edge_binary_path)
            raw_v = exc_res.get("verified")
            if isinstance(raw_v, dict):
                excluded_verified = {str(k): bool(v) for k, v in raw_v.items()}
        except ExecError as exc:
            warnings.append(f"Could not update .git/info/exclude via gladron-edge: {exc}")

    if "claude" in set(selected_ides):
        skill_src = resolved / ".agents" / "skills" / "gladron-verify"
        skill_dst = resolved / ".claude" / "skills" / "gladron-verify"
        if skill_src.is_dir() and not skill_dst.exists():
            try:
                run_edge_junction(
                    link=skill_dst,
                    target=skill_src,
                    repo_root=resolved,
                    binary=edge_binary_path,
                )
            except ExecError as exc:
                warnings.append(f"Could not create Claude skills junction: {exc}")

    return SyncResult(
        ok=True,
        written_files=written,
        skipped_files=skipped,
        excluded_paths=excluded_verified,
        needs_codex_retrust=needs_codex_retrust,
        warnings=warnings,
        plan=plan,
        manifest_sha256=_sha256_text(manifest_body),
    )
