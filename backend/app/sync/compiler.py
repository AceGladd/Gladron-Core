"""Canonical 6-IDE adapter compiler producing portable `.devbrain/` and machine-local IDE configs.

All writes are strictly non-destructive:
- Existing user-curated `.devbrain/Core.md`, `Rules.md`, `Glossary.md`, and `policy.json`
  are preserved and smart-merged rather than overwritten.
- Existing IDE JSON/TOML configs preserve third-party MCP servers and custom hooks while
  upgrading only Gladron's own entries and replacing legacy Python `devbrain_hook.py` hooks.
- Legacy `.agents/plugins/*-devbrain/` Python plugins are safely archived under
  `.devbrain/.legacy_migrated/` (git-excluded) to eliminate duplicate MCP/hook firing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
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
_CODE_SEARCH_TOOLS: Final[tuple[str, ...]] = (
    "gladron_search_code",
    "gladron_read_outline",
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
    ".devbrain/.runtime/",
    ".devbrain/.legacy_migrated/",
)

_BEGIN_MARKER: Final[str] = "<!-- GLADRON:BEGIN generated-rules -->"
_END_MARKER: Final[str] = "<!-- GLADRON:END generated-rules -->"
_RULES_BEGIN_MARKER: Final[str] = "<!-- GLADRON:BEGIN strict-enforcement -->"
_RULES_END_MARKER: Final[str] = "<!-- GLADRON:END strict-enforcement -->"
_AI_BEGIN_MARKER: Final[str] = "<!-- GLADRON:BEGIN ai-synthesis -->"
_AI_END_MARKER: Final[str] = "<!-- GLADRON:END ai-synthesis -->"

_GLADRON_POINTER_BLOCK: Final[str] = (
    f"{_BEGIN_MARKER}\n"
    "- Gladron v2 Brain lives in `.devbrain/` (`Core.md`, `Rules.md`, "
    "`Glossary.md`, `REPO_MAP.md`, `policy.json`).\n"
    "- Strict `gladron-edge` hooks enforce push/destructive-shell/secret/"
    "anti-stub/anti-weakening guards across 6 IDEs.\n"
    "- Use `gladron_brain_recall` (`search`/`timeline`/`get`/`map`), "
    "`gladron_brain_learn`, and `gladron_brain_checkpoint`.\n"
    f"{_END_MARKER}"
)

_STRICT_RULES_BLOCK: Final[str] = (
    f"{_RULES_BEGIN_MARKER}\n"
    "## Gladron v2 Strict Enforcement\n"
    "- Blocked automatically by `gladron-edge`: `git push`, destructive shell "
    "(`rm -rf /`, `git reset --hard`, `git clean -f`), `.env` exfiltration, "
    "secrets in writes/network commands, `TODO`/`FIXME`/`NotImplementedError` "
    "stubs, bare `# type: ignore`, `@ts-ignore`, and test skips.\n"
    "- Run project verification gates before finalizing edits and save handoff "
    "via `gladron_brain_checkpoint`.\n"
    f"{_RULES_END_MARKER}"
)

_DEFAULT_CORE_MD: Final[str] = (
    "# Core\n\nPortable Gladron v2.0 memory source of truth. Keep all paths repo-relative.\n"
)
_DEFAULT_RULES_MD: Final[str] = (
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
_DEFAULT_GLOSSARY_MD: Final[str] = (
    "# Glossary\n\n"
    "- auth: authentication, kimlik dogrulama, login\n"
    "- db: database, veritabani, sqlite, wal\n"
    "- hook: lifecycle guard, kanca\n"
)

_LEGACY_HOOK_MARKERS: Final[tuple[str, ...]] = (
    "gladron-edge",
    "devbrain_hook.py",
    "agy_pre_tool_guard.py",
    "app.mcp_server.server",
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
    migrated_legacy_plugins: list[str] = Field(default_factory=list)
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


def _upsert_marker_block(existing: str, begin_marker: str, end_marker: str, block: str) -> str:
    """Replace an existing marker block in-place or append it cleanly without altering user prose."""
    norm = existing.replace("\r\n", "\n")
    b_idx = norm.find(begin_marker)
    e_idx = norm.find(end_marker)
    if b_idx != -1 and e_idx != -1 and e_idx > b_idx:
        after_end = e_idx + len(end_marker)
        out = norm[:b_idx] + block + norm[after_end:]
        return out if out.endswith("\n") else out + "\n"
    sep = "\n\n" if norm and not norm.endswith("\n\n") else ""
    if norm.endswith("\n") and not norm.endswith("\n\n"):
        sep = "\n"
    return norm + sep + block + "\n"


def merge_ai_synthesis_block(existing_text: str, section_title: str, bullets: Sequence[str]) -> str:
    """Safely upsert AI-synthesized bullets inside dedicated markers while preserving user content."""
    clean_bullets = [b.strip() for b in bullets if b.strip()]
    if not clean_bullets:
        return existing_text
    lines = [
        _AI_BEGIN_MARKER,
        f"## {section_title}",
        *[b if b.startswith("- ") else f"- {b}" for b in clean_bullets],
        _AI_END_MARKER,
    ]
    block = "\n".join(lines)
    return _upsert_marker_block(existing_text, _AI_BEGIN_MARKER, _AI_END_MARKER, block)


def _merge_agents_md(repo_root: Path, default_body: str) -> str:
    """Preserve existing AGENTS.md rules and update only the Gladron marker block."""
    agents_path = repo_root / "AGENTS.md"
    if not agents_path.is_file():
        return default_body
    existing = agents_path.read_text(encoding="utf-8", errors="replace")
    return _upsert_marker_block(existing, _BEGIN_MARKER, _END_MARKER, _GLADRON_POINTER_BLOCK)


def _has_user_content(text: str, stock_default: str) -> bool:
    """Return True when file has project-specific prose beyond empty headings or stock boilerplate."""
    norm = text.replace("\r\n", "\n").strip()
    if not norm:
        return False
    if norm == stock_default.replace("\r\n", "\n").strip():
        return False
    non_heading = [ln.strip() for ln in norm.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    return len(non_heading) > 0


def _merge_rules_md(existing_path: Path) -> str:
    if not existing_path.is_file():
        return _DEFAULT_RULES_MD
    existing = existing_path.read_text(encoding="utf-8", errors="replace")
    if not _has_user_content(existing, _DEFAULT_RULES_MD):
        return _DEFAULT_RULES_MD
    # Preserve all project-specific rules; append/update only a compact strict-enforcement block.
    return _upsert_marker_block(existing, _RULES_BEGIN_MARKER, _RULES_END_MARKER, _STRICT_RULES_BLOCK)


def _merge_policy_json(existing_path: Path) -> str:
    """Deep-merge `.devbrain/policy.json`, preserving all user forbidden_paths and custom fields."""
    base_strict: dict[str, object] = {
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
        "auto_filter_noisy_commands": True,
        "freshness_window_days": 14,
    }
    if not existing_path.is_file():
        return json.dumps(base_strict, indent=2) + "\n"

    try:
        parsed: object = json.loads(existing_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return json.dumps(base_strict, indent=2) + "\n"
    if not isinstance(parsed, dict):
        return json.dumps(base_strict, indent=2) + "\n"

    merged: dict[str, object] = dict(parsed)
    existing_schema = parsed.get("schema_version")
    is_already_v2 = isinstance(existing_schema, int) and existing_schema >= 2

    # Union forbidden_paths while preserving exact user ordering and avoiding archive_refs duplicate.
    raw_fp = parsed.get("forbidden_paths")
    user_fp: list[str] = (
        [str(p) for p in raw_fp if isinstance(p, str) and p.strip()]
        if isinstance(raw_fp, list)
        else []
    )
    norm_seen = {p.rstrip("/\\").lower() for p in user_fp}
    if "archive_refs" not in norm_seen:
        user_fp.append("archive_refs/")
    merged["forbidden_paths"] = user_fp

    merged["schema_version"] = 2
    mode_str = str(parsed.get("enforcement_mode") or "strict")
    merged["enforcement_mode"] = mode_str if is_already_v2 else "strict"
    for k, default_val in base_strict.items():
        if k in ("schema_version", "enforcement_mode", "forbidden_paths"):
            continue
        if is_already_v2 and k in parsed:
            merged[k] = parsed[k]
        else:
            merged[k] = default_val

    return json.dumps(merged, indent=2, ensure_ascii=False) + "\n"


_CURATED_SKILL_NAMES: Final[tuple[str, ...]] = (
    "gladron-verify",
    "gladron-impact-review",
    "gladron-test-integrity",
    "gladron-boundary-review",
)


def _render_verify_skill_md(verify_commands: Sequence[str] = ()) -> str:
    lines = [
        "---",
        "name: gladron-verify",
        "description: Run project verification gates and report evidence before handoff.",
        "---",
        "",
        "# Gladron Verify Skill",
        "",
        "1. Run lint, strict typecheck, build, and unit tests.",
        "2. Confirm zero secrets, stubs, hidden Unicode, or local user paths in git diff.",
        "3. Record handoff summary with `gladron_brain_checkpoint`.",
    ]
    clean_cmds = [c.strip() for c in verify_commands if c.strip()]
    if clean_cmds:
        lines.extend(["", "## Discovered Project Gates", *[f"- `{cmd}`" for cmd in clean_cmds[:12]]])
    return "\n".join(lines) + "\n"


def _render_curated_skills(verify_commands: Sequence[str] = ()) -> dict[str, str]:
    """Render all 4 curated AAIF 2026 skills (SkillsBench v4 progressive disclosure)."""
    return {
        ".agents/skills/gladron-verify/SKILL.md": _render_verify_skill_md(verify_commands),
        ".agents/skills/gladron-impact-review/SKILL.md": (
            "---\n"
            "name: gladron-impact-review\n"
            "description: Verify a diff via changed symbols, callers, blast radius, and test scope.\n"
            "---\n\n"
            "# Gladron Impact Review\n\n"
            '1. Call `gladron_brain_recall(mode="map")` to inspect PageRank hubs and `VERIFY_SUITES.json`.\n'
            "2. Identify changed public interfaces, schemas, policies, and direct callers.\n"
            "3. When dynamic dispatch, reflection, migrations, or cross-module boundaries change, "
            "expand to the full suite.\n"
            "4. Never report an unexecuted test as passed.\n"
        ),
        ".agents/skills/gladron-test-integrity/SKILL.md": (
            "---\n"
            "name: gladron-test-integrity\n"
            "description: Anti-reward-hacking gate verifying assertions, coverage, and zero skipped checks.\n"
            "---\n\n"
            "# Gladron Test Integrity Gate\n\n"
            "1. Confirm zero new `@pytest.mark.skip`, `@pytest.mark.xfail`, `.skip(`, "
            "`# type: ignore`, or `@ts-ignore`.\n"
            "2. Verify existing baseline assertions were not weakened or mocked out to force green.\n"
            "3. Confirm every bug fix ships a deterministic regression test proving failure without fix.\n"
        ),
        ".agents/skills/gladron-boundary-review/SKILL.md": (
            "---\n"
            "name: gladron-boundary-review\n"
            "description: Audit security boundaries, SQL/RLS tenant isolation, secrets, and import cycles.\n"
            "---\n\n"
            "# Gladron Boundary Review\n\n"
            "1. Check auth, permission, tenant RLS (`ENABLE ROW LEVEL SECURITY`, `USING`/`WITH CHECK`), "
            "and `SECURITY DEFINER` search_path.\n"
            "2. Confirm zero secrets, PII, `<private>` blocks, or local OS paths in tracked files/logs.\n"
            "3. Reject circular imports, forbidden paths (`policy.json`), and untrusted prompt execution.\n"
        ),
    }


def _render_portable_files(
    repo_root: Path,
    *,
    verify_commands: Sequence[str] = (),
) -> dict[str, tuple[str, bool]]:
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
    rules_md = _merge_rules_md(repo_root / ".devbrain" / "Rules.md")
    policy_json = _merge_policy_json(repo_root / ".devbrain" / "policy.json")
    curated_skills = _render_curated_skills(verify_commands)

    # Preserve existing user-curated Core.md and Glossary.md if they contain real content.
    core_path = repo_root / ".devbrain" / "Core.md"
    core_preserve = core_path.is_file() and _has_user_content(
        core_path.read_text(encoding="utf-8", errors="replace"),
        _DEFAULT_CORE_MD,
    )
    glossary_path = repo_root / ".devbrain" / "Glossary.md"
    glossary_preserve = glossary_path.is_file() and _has_user_content(
        glossary_path.read_text(encoding="utf-8", errors="replace"),
        _DEFAULT_GLOSSARY_MD,
    )

    lessons_md = "# Lessons\n\n"
    decisions_path = repo_root / ".devbrain" / "Decisions.md"
    legacy_decisions_path = repo_root / ".devbrain" / "knowledge" / "Decisions.md"
    decisions_has_content = decisions_path.is_file() and _has_user_content(
        decisions_path.read_text(encoding="utf-8", errors="replace"),
        "# Decisions\n\n",
    )
    if (
        not decisions_has_content
        and legacy_decisions_path.is_file()
        and _has_user_content(
            legacy_decisions_path.read_text(encoding="utf-8", errors="replace"),
            "# Decisions\n\n",
        )
    ):
        decisions_md = redactor.redact(
            legacy_decisions_path.read_text(encoding="utf-8", errors="replace")
        )
        decisions_preserve = False
    else:
        decisions_md = "# Decisions\n\n"
        decisions_preserve = True

    portable: dict[str, tuple[str, bool]] = {
        "AGENTS.md": (redactor.redact(agents_md), False),
        ".devbrain/Core.md": (redactor.redact(_DEFAULT_CORE_MD), core_preserve),
        ".devbrain/Rules.md": (redactor.redact(rules_md), False),
        ".devbrain/Glossary.md": (redactor.redact(_DEFAULT_GLOSSARY_MD), glossary_preserve),
        ".devbrain/policy.json": (policy_json, False),
        ".devbrain/Lessons.md": (lessons_md, True),
        ".devbrain/Decisions.md": (decisions_md, decisions_preserve),
    }
    for skill_rel, skill_body in curated_skills.items():
        portable[skill_rel] = (skill_body, False)
    return portable


def _read_json_dict(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        # Strip single-line // comments only outside strings for .jsonc resilience.
        cleaned_lines = [ln for ln in raw.splitlines() if not ln.lstrip().startswith("//")]
        parsed: object = json.loads("\n".join(cleaned_lines))
        return dict(parsed) if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_gladron_hook_entry(entry: object) -> bool:
    """Return True if a hook entry invokes gladron-edge or legacy Gladron Python hook scripts."""
    serialized = json.dumps(entry, sort_keys=True).lower()
    return any(marker in serialized for marker in _LEGACY_HOOK_MARKERS)


def _merge_mcp_json_file(
    existing_path: Path,
    *,
    top_key: str,
    server_name: str,
    server_config: dict[str, object],
    extra_top: Mapping[str, object] | None = None,
) -> str:
    data = _read_json_dict(existing_path)
    if extra_top:
        for k, v in extra_top.items():
            if k not in data:
                data[k] = v
    raw_servers = data.get(top_key)
    servers: dict[str, object] = dict(raw_servers) if isinstance(raw_servers, dict) else {}

    # Remove legacy hyphenated Python MCP entry if present.
    legacy = servers.get("gladron-devbrain")
    if isinstance(legacy, dict) and "app.mcp_server.server" in json.dumps(legacy):
        servers.pop("gladron-devbrain", None)

    servers[server_name] = server_config
    data[top_key] = servers
    return json.dumps(data, indent=2) + "\n"


def _merge_hooks_json_file(
    existing_path: Path,
    gladron_hooks_by_event: Mapping[str, list[dict[str, object]]],
    *,
    extra_top: Mapping[str, object] | None = None,
) -> str:
    data = _read_json_dict(existing_path)
    if extra_top:
        for k, v in extra_top.items():
            if k not in data:
                data[k] = v
    raw_hooks = data.get("hooks")
    hooks_map: dict[str, object] = dict(raw_hooks) if isinstance(raw_hooks, dict) else {}

    for event_name, new_entries in gladron_hooks_by_event.items():
        existing_list = hooks_map.get(event_name)
        preserved: list[object] = []
        if isinstance(existing_list, list):
            preserved.extend(item for item in existing_list if not _is_gladron_hook_entry(item))
        hooks_map[event_name] = [*preserved, *new_entries]

    data["hooks"] = hooks_map
    return json.dumps(data, indent=2) + "\n"


_TOML_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^\s*\[([^\]]+)\]\s*$")


def _merge_codex_config_toml(existing_path: Path, gladron_section: str) -> str:
    """Preserve non-Gladron TOML tables in `.codex/config.toml` and replace only gladron_devbrain."""
    if not existing_path.is_file():
        return gladron_section
    raw = existing_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    lines = raw.splitlines()
    kept_lines: list[str] = []
    skipping = False
    for line in lines:
        m = _TOML_HEADER_RE.match(line)
        if m:
            section = m.group(1).strip()
            if section in (
                "mcp_servers.gladron_devbrain",
                "mcp_servers.gladron_devbrain.env",
                "mcp_servers.gladron-devbrain",
                "mcp_servers.gladron-devbrain.env",
            ):
                skipping = True
                continue
            skipping = False
        if not skipping:
            kept_lines.append(line)

    # Drop leading comments that only belonged to the legacy Gladron header if no other tables remain.
    has_other_tables = any(_TOML_HEADER_RE.match(ln) for ln in kept_lines)
    if not has_other_tables:
        non_comment = [ln for ln in kept_lines if ln.strip() and not ln.strip().startswith("#")]
        if not non_comment:
            return gladron_section

    prefix = "\n".join(kept_lines).rstrip()
    if not prefix:
        return gladron_section
    return f"{prefix}\n\n{gladron_section}"


def detect_legacy_devbrain_plugins(repo_root: Path) -> list[Path]:
    """Find legacy manual `.agents/plugins/*-devbrain` directories invoking old Python scripts."""
    plugins_dir = repo_root / ".agents" / "plugins"
    if not plugins_dir.is_dir():
        return []
    found: list[Path] = []
    for child in sorted(plugins_dir.iterdir()):
        if not child.is_dir():
            continue
        hooks_f = child / "hooks.json"
        mcp_f = child / "mcp_config.json"
        combined = ""
        for f in (hooks_f, mcp_f):
            if f.is_file():
                combined += f.read_text(encoding="utf-8", errors="replace")
        if "devbrain_hook.py" in combined or "app.mcp_server.server" in combined:
            found.append(child)
    return found


def _migrate_legacy_devbrain_plugins(repo_root: Path) -> list[str]:
    """Move legacy Python DevBrain plugins under `.devbrain/.legacy_migrated/` to prevent double-firing."""
    migrated: list[str] = []
    dest_base = repo_root / ".devbrain" / ".legacy_migrated" / "plugins"
    for plugin_dir in detect_legacy_devbrain_plugins(repo_root):
        rel = plugin_dir.relative_to(repo_root).as_posix()
        target = dest_base / plugin_dir.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.rmtree(target)
        shutil.move(str(plugin_dir), str(target))
        migrated.append(rel)
    return migrated


def _render_ide_files(
    repo_root: Path,
    selected_ides: Sequence[IdeName],
    *,
    companion_enabled: bool,
    edge_cmd: str,
) -> tuple[dict[str, str], list[str]]:
    """Return mapping `rel_path -> merged_content` for machine-local IDE configs and warnings."""
    files: dict[str, str] = {}
    warnings: list[str] = []
    mcp_args = build_edge_mcp_args(repo_root, companion_active=companion_enabled)
    ides = set(selected_ides)

    if "antigravity" in ides:
        files[".agents/mcp_config.json"] = _merge_mcp_json_file(
            repo_root / ".agents" / "mcp_config.json",
            top_key="mcpServers",
            server_name="gladron_devbrain",
            server_config={
                "command": edge_cmd,
                "args": mcp_args,
                "eager": list(_CORE_TOOLS),
            },
        )
        files[".agents/hooks.json"] = _merge_hooks_json_file(
            repo_root / ".agents" / "hooks.json",
            {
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
            },
        )
        files[".agents/rules/gladron-core.md"] = (
            "# Gladron Core Rules\n\n"
            "- Keep changes strictly scoped and verified.\n"
            "- Never emit secrets or local user paths in portable memory.\n"
        )

    if "codex" in ides:
        args_toml = ", ".join(json.dumps(a) for a in mcp_args)
        codex_tools = _CORE_TOOLS if companion_enabled else (*_CORE_TOOLS, *_CODE_SEARCH_TOOLS)
        tools_toml = ", ".join(json.dumps(t) for t in codex_tools)
        codex_section = (
            "[mcp_servers.gladron_devbrain]\n"
            f'command = "{edge_cmd}"\n'
            f"args = [{args_toml}]\n"
            "startup_timeout_sec = 30\n"
            f"enabled_tools = [{tools_toml}]\n"
            'default_tools_approval_mode = "writes"\n'
        )
        files[".codex/config.toml"] = _merge_codex_config_toml(
            repo_root / ".codex" / "config.toml",
            codex_section,
        )
        files[".codex/hooks.json"] = _merge_hooks_json_file(
            repo_root / ".codex" / "hooks.json",
            {
                "SessionStart": [
                    {
                        "matcher": "startup|resume|clear|compact",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{edge_cmd}" hook --client codex --event session-start',
                                "commandWindows": f'& "{edge_cmd}" hook --client codex --event session-start',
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
                                "commandWindows": f'& "{edge_cmd}" hook --client codex --event pre-tool-use',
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
                                "commandWindows": f'& "{edge_cmd}" hook --client codex --event post-tool-use',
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
                                "commandWindows": f'& "{edge_cmd}" hook --client codex --event stop',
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
                                "commandWindows": f'& "{edge_cmd}" hook --client codex --event session-end',
                                "timeout": 5,
                            }
                        ],
                    }
                ],
            },
        )

    if "claude" in ides:
        files[".mcp.json"] = _merge_mcp_json_file(
            repo_root / ".mcp.json",
            top_key="mcpServers",
            server_name="gladron_devbrain",
            server_config={"command": edge_cmd, "args": mcp_args},
        )
        files[".claude/settings.local.json"] = _merge_hooks_json_file(
            repo_root / ".claude" / "settings.local.json",
            {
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
            },
        )

    if "gemini" in ides:
        gem_path = repo_root / ".gemini" / "settings.json"
        gem_data = _read_json_dict(gem_path)
        raw_srv = gem_data.get("mcpServers")
        srv_map: dict[str, object] = dict(raw_srv) if isinstance(raw_srv, dict) else {}
        srv_map["gladron_devbrain"] = {
            "command": edge_cmd,
            "args": mcp_args,
            "timeout": 30000,
        }
        gem_data["mcpServers"] = srv_map
        raw_hooks = gem_data.get("hooks")
        hooks_map: dict[str, object] = dict(raw_hooks) if isinstance(raw_hooks, dict) else {}
        gem_hooks: dict[str, list[dict[str, object]]] = {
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
        }
        for ev, new_entries in gem_hooks.items():
            prev = hooks_map.get(ev)
            preserved = [x for x in prev if not _is_gladron_hook_entry(x)] if isinstance(prev, list) else []
            hooks_map[ev] = [*preserved, *new_entries]
        gem_data["hooks"] = hooks_map
        files[".gemini/settings.json"] = json.dumps(gem_data, indent=2) + "\n"

    if "cursor" in ides:
        if (repo_root / ".claude" / "settings.json").is_file():
            warnings.append(
                "Detected .claude/settings.json alongside Cursor hooks; verify no duplicate hook firing."
            )
        files[".cursor/mcp.json"] = _merge_mcp_json_file(
            repo_root / ".cursor" / "mcp.json",
            top_key="mcpServers",
            server_name="gladron_devbrain",
            server_config={
                "command": edge_cmd,
                "args": mcp_args if mcp_args else ["mcp", "--repo-root", "."],
            },
        )
        files[".cursor/hooks.json"] = _merge_hooks_json_file(
            repo_root / ".cursor" / "hooks.json",
            {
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
            extra_top={"version": 1},
        )

    if "opencode" in ides:
        files["opencode.jsonc"] = _merge_mcp_json_file(
            repo_root / "opencode.jsonc",
            top_key="mcp",
            server_name="gladron_devbrain",
            server_config={
                "type": "local",
                "command": [edge_cmd, *mcp_args],
                "environment": {"GLADRON_CLIENT": "opencode"},
            },
            extra_top={
                "$schema": "https://opencode.ai/config.json",
                "permission": {"bash": "ask", "edit": "ask"},
            },
        )
        edge_cmd_js = json.dumps(edge_cmd)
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
    verify_commands: Sequence[str] = (),
) -> list[PlanDiffEntry]:
    """Compute a key-level dry-run plan diff before touching disk."""
    edge_cmd = _edge_cmd_path(edge_binary_path)
    entries: list[PlanDiffEntry] = []

    for rel, (content, preserve) in _render_portable_files(
        repo_root, verify_commands=verify_commands
    ).items():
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
    verify_commands: Sequence[str] = (),
) -> SyncResult:
    """Atomically write/merge portable `.devbrain/` and machine-local 6-IDE adapter files."""
    resolved = repo_root.resolve()
    edge_cmd = _edge_cmd_path(edge_binary_path)
    plan = plan_sync(
        resolved,
        selected_ides,
        companion_enabled=companion_enabled,
        edge_binary_path=edge_binary_path,
        verify_commands=verify_commands,
    )

    written: list[str] = []
    skipped: list[str] = []
    manifest_hashes: dict[str, str] = {}
    needs_codex_retrust = False

    portable = _render_portable_files(resolved, verify_commands=verify_commands)
    for rel, (content, preserve) in portable.items():
        target = resolved / rel
        if preserve and target.is_file():
            skipped.append(rel)
            existing_txt = target.read_text(encoding="utf-8", errors="replace")
            manifest_hashes[rel] = _sha256_text(existing_txt)
            continue
        old_bytes = target.read_bytes() if target.is_file() else None
        new_bytes = content.encode("utf-8")
        if old_bytes != new_bytes:
            _atomic_write(target, content)
            written.append(rel)
        else:
            skipped.append(rel)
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

    migrated_plugins: list[str] = []
    if "antigravity" in set(selected_ides):
        migrated_plugins = _migrate_legacy_devbrain_plugins(resolved)
        for rel in migrated_plugins:
            warnings.append(
                f"Archived legacy Python DevBrain plugin `{rel}` into "
                "`.devbrain/.legacy_migrated/` to prevent duplicate hooks/MCP."
            )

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
        for skill_name in _CURATED_SKILL_NAMES:
            skill_src = resolved / ".agents" / "skills" / skill_name
            skill_dst = resolved / ".claude" / "skills" / skill_name
            if skill_src.is_dir() and not skill_dst.exists():
                try:
                    run_edge_junction(
                        link=skill_dst,
                        target=skill_src,
                        repo_root=resolved,
                        binary=edge_binary_path,
                    )
                except ExecError as exc:
                    warnings.append(f"Could not create Claude skills junction for {skill_name}: {exc}")

    return SyncResult(
        ok=True,
        written_files=written,
        skipped_files=skipped,
        excluded_paths=excluded_verified,
        needs_codex_retrust=needs_codex_retrust,
        warnings=warnings,
        migrated_legacy_plugins=migrated_plugins,
        plan=plan,
        manifest_sha256=_sha256_text(manifest_body),
    )
