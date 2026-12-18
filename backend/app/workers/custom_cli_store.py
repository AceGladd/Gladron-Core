"""Persistent TOML manifest store for custom user-registered coding CLIs."""

from __future__ import annotations

import contextlib
import logging
import re
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from app.core.errors import ValidationFailure
from app.core.paths import resolve_within
from app.workers.generic_cli import CliManifest, load_manifest, parse_manifest_mapping

logger = logging.getLogger(__name__)

CUSTOM_CLI_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{1,40}$")
BUILTIN_RESERVED_IDS: Final[frozenset[str]] = frozenset(
    {
        "opencode",
        "claude_code",
        "antigravity",
        "codex",
        "gemini_cli",
        "aider",
        "antigravity_cli",
        "agy_headless",
        "mcp_file",
        "gui_cdp",
        "gui_uia",
        "generic_cli",
    }
)
WINDOWS_DEVICE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def validate_custom_cli_id(raw_id: str) -> str:
    """Validate and normalize a custom CLI tool/manifest identifier."""
    cleaned = raw_id.strip().lower()
    if not cleaned:
        raise ValidationFailure("Custom CLI id must not be empty")
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValidationFailure("Custom CLI id must not contain path separators")
    if not CUSTOM_CLI_ID_RE.match(cleaned):
        raise ValidationFailure(
            f"Custom CLI id {raw_id!r} must match ^[a-z][a-z0-9_-]{{1,40}}$",
            details={"tool_id": raw_id},
        )
    if cleaned in WINDOWS_DEVICE_NAMES:
        raise ValidationFailure(
            f"Custom CLI id {cleaned!r} collides with a reserved OS device name",
            details={"tool_id": cleaned},
        )
    if cleaned in BUILTIN_RESERVED_IDS:
        raise ValidationFailure(
            f"Custom CLI id {cleaned!r} collides with a built-in worker or tool ID",
            details={"tool_id": cleaned},
        )
    return cleaned


def _quote_toml_str(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _quote_toml_list(items: Sequence[str]) -> str:
    return f"[{', '.join(_quote_toml_str(item) for item in items)}]"


def render_custom_cli_toml(manifest: CliManifest) -> str:
    """Render a validated CliManifest into canonical LF TOML text."""
    lines = [
        f"name = {_quote_toml_str(manifest.name)}\n",
        f"command = {_quote_toml_list(manifest.command)}\n",
        f"prompt_via = {_quote_toml_str(manifest.prompt_via)}\n",
        f"cwd_mode = {_quote_toml_str(manifest.cwd_mode)}\n",
        f"version_args = {_quote_toml_list(manifest.version_args)}\n",
        f"timeout_s = {manifest.timeout_s}\n",
    ]
    if manifest.quota_patterns:
        lines.append(f"quota_patterns = {_quote_toml_list(manifest.quota_patterns)}\n")
    if manifest.auth_patterns:
        lines.append(f"auth_patterns = {_quote_toml_list(manifest.auth_patterns)}\n")
    if manifest.display_name:
        lines.append(f"display_name = {_quote_toml_str(manifest.display_name)}\n")
    if manifest.default_model:
        lines.append(f"default_model = {_quote_toml_str(manifest.default_model)}\n")
    if manifest.compatible_providers:
        lines.append(
            f"compatible_providers = {_quote_toml_list(manifest.compatible_providers)}\n"
        )
    if manifest.docs_url:
        lines.append(f"docs_url = {_quote_toml_str(manifest.docs_url)}\n")
    if manifest.env_var_name:
        lines.append(f"env_var_name = {_quote_toml_str(manifest.env_var_name)}\n")
    if manifest.requires_api_key:
        lines.append("requires_api_key = true\n")
    if manifest.auth_mode and manifest.auth_mode != "cli_manifest":
        lines.append(f"auth_mode = {_quote_toml_str(manifest.auth_mode)}\n")
    return "".join(lines)


def manifest_from_raw_toml(raw_toml: str) -> CliManifest:
    """Parse and validate a user-submitted custom CLI TOML manifest string."""
    try:
        parsed = tomllib.loads(raw_toml)
    except tomllib.TOMLDecodeError as exc:
        raise ValidationFailure(f"Invalid TOML syntax in custom CLI manifest: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise ValidationFailure("Custom CLI manifest TOML root must be a table")
    manifest = parse_manifest_mapping(parsed)
    valid_id = validate_custom_cli_id(manifest.name)
    if valid_id != manifest.name:
        manifest = CliManifest(
            name=valid_id,
            command=manifest.command,
            prompt_via=manifest.prompt_via,
            cwd_mode=manifest.cwd_mode,
            quota_patterns=manifest.quota_patterns,
            auth_patterns=manifest.auth_patterns,
            version_args=manifest.version_args,
            timeout_s=manifest.timeout_s,
            display_name=manifest.display_name,
            default_model=manifest.default_model,
            compatible_providers=manifest.compatible_providers,
            docs_url=manifest.docs_url,
            env_var_name=manifest.env_var_name,
            requires_api_key=manifest.requires_api_key,
            auth_mode=manifest.auth_mode,
        )
    return manifest


def load_custom_cli_manifests(custom_dir: Path) -> tuple[list[CliManifest], list[str]]:
    """Load all valid custom CLI manifests from the configured directory."""
    if not custom_dir.is_dir():
        return [], []
    manifests: list[CliManifest] = []
    errors: list[str] = []
    seen_ids: set[str] = set()
    for path in sorted(custom_dir.glob("*.toml"), key=lambda p: p.name.lower()):
        try:
            resolved = resolve_within(path, [custom_dir], must_exist=True)
            manifest = load_manifest(resolved)
            valid_id = validate_custom_cli_id(manifest.name)
            if valid_id in seen_ids:
                errors.append(f"{path.name}: duplicate custom CLI id '{valid_id}'")
                continue
            if valid_id != manifest.name:
                manifest = CliManifest(
                    name=valid_id,
                    command=manifest.command,
                    prompt_via=manifest.prompt_via,
                    cwd_mode=manifest.cwd_mode,
                    quota_patterns=manifest.quota_patterns,
                    auth_patterns=manifest.auth_patterns,
                    version_args=manifest.version_args,
                    timeout_s=manifest.timeout_s,
                    display_name=manifest.display_name,
                    default_model=manifest.default_model,
                    compatible_providers=manifest.compatible_providers,
                    docs_url=manifest.docs_url,
                    env_var_name=manifest.env_var_name,
                    requires_api_key=manifest.requires_api_key,
                    auth_mode=manifest.auth_mode,
                )
            seen_ids.add(valid_id)
            manifests.append(manifest)
        except Exception as exc:
            logger.warning("Skipping invalid custom CLI manifest %s: %s", path.name, exc)
            errors.append(f"{path.name}: {exc}")
    return manifests, errors


def save_custom_cli_manifest(custom_dir: Path, manifest: CliManifest) -> Path:
    """Validate and atomically persist a custom CLI manifest TOML file."""
    valid_id = validate_custom_cli_id(manifest.name)
    normalized = (
        manifest
        if manifest.name == valid_id
        else CliManifest(
            name=valid_id,
            command=manifest.command,
            prompt_via=manifest.prompt_via,
            cwd_mode=manifest.cwd_mode,
            quota_patterns=manifest.quota_patterns,
            auth_patterns=manifest.auth_patterns,
            version_args=manifest.version_args,
            timeout_s=manifest.timeout_s,
            display_name=manifest.display_name,
            default_model=manifest.default_model,
            compatible_providers=manifest.compatible_providers,
            docs_url=manifest.docs_url,
            env_var_name=manifest.env_var_name,
            requires_api_key=manifest.requires_api_key,
            auth_mode=manifest.auth_mode,
        )
    )
    custom_dir.mkdir(parents=True, exist_ok=True)
    target = resolve_within(custom_dir / f"{valid_id}.toml", [custom_dir], must_exist=False)
    content = render_custom_cli_toml(normalized)
    with tempfile.NamedTemporaryFile(
        dir=custom_dir,
        delete=False,
        mode="w",
        encoding="utf-8",
        newline="\n",
    ) as tmp_file:
        tmp_path = Path(tmp_file.name)
        tmp_file.write(content)
        tmp_file.flush()
    try:
        tmp_path.replace(target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def delete_custom_cli_manifest(custom_dir: Path, tool_id: str) -> bool:
    """Remove a custom CLI manifest TOML file inside custom_dir if it exists."""
    valid_id = validate_custom_cli_id(tool_id)
    if not custom_dir.is_dir():
        return False
    target = resolve_within(custom_dir / f"{valid_id}.toml", [custom_dir], must_exist=False)
    if not target.is_file():
        return False
    target.unlink()
    return True
