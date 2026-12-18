"""MCP client configuration writer and backup management for Antigravity integration."""

from __future__ import annotations

import contextlib
import json
import shutil
import sys
import tomllib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from app.core.errors import ValidationFailure
from app.core.paths import resolve_within


@dataclass(frozen=True, slots=True)
class McpEntry:
    """Specification of an MCP server executable entry."""

    name: str
    command: str
    args: tuple[str, ...]
    env: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class McpConfigSchema:
    """Schema descriptor for MCP client configuration file layout."""

    servers_key: str
    entry_shape: Mapping[str, str]


def load_mcp_config_schema(path: Path | None = None) -> McpConfigSchema:
    """Load MCP config schema descriptor from TOML facts file."""
    target_path = path if path is not None else Path(__file__).parent / "mcp_config_facts.toml"
    if not target_path.is_file():
        return McpConfigSchema(
            servers_key="mcpServers",
            entry_shape={"command": "command", "args": "args", "env": "env"},
        )

    with target_path.open("rb") as f:
        data = tomllib.load(f)

    schema = data.get("schema", {})
    servers_key = str(schema.get("servers_key", "mcpServers"))
    raw_shape = schema.get("entry_shape", {})
    entry_shape = (
        {str(k): str(v) for k, v in raw_shape.items()}
        if isinstance(raw_shape, dict)
        else {"command": "command", "args": "args", "env": "env"}
    )

    return McpConfigSchema(servers_key=servers_key, entry_shape=entry_shape)


def build_entry(
    *,
    python: Path,
    project_id: str,
    token: str,
    state_file: Path,
) -> McpEntry:
    """Build gladron MCP entry for client configuration. Does not read secret vault."""
    return McpEntry(
        name="gladron",
        command=str(python),
        args=("-m", "app.mcp_server.server"),
        env={
            "GLADRON_MCP_TOKEN": token,
            "GLADRON_PROJECT_ID": project_id,
            "GLADRON_STATE_FILE": str(state_file),
        },
    )


def write_workspace_mcp_config(
    repo_root: Path,
    *,
    brain_root: Path,
    runtime_root: Path | None = None,
    python_executable: Path | None = None,
    pythonpath: Path | None = None,
    project_id: str = "",
    enable_brain_tools: bool = False,
) -> Path:
    """Write shared Gladron MCP server config to `<repo_root>/.agents/mcp_config.json`."""
    py_path = (python_executable if python_executable is not None else Path(sys.executable)).resolve()
    config_path = resolve_within(repo_root / ".agents" / "mcp_config.json", [repo_root], must_exist=False)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    args_list: list[str] = [
        "-m",
        "app.mcp_server.server",
        "--repo-root",
        repo_root.resolve().as_posix(),
        "--brain-root",
        brain_root.resolve().as_posix(),
    ]
    env_map: dict[str, str] = {
        "GLADRON_REPO_ROOT": repo_root.resolve().as_posix(),
        "GLADRON_BRAIN_ROOT": brain_root.resolve().as_posix(),
        "GLADRON_PROJECT_ID": project_id,
    }
    if runtime_root is not None:
        args_list.extend(["--runtime-root", runtime_root.resolve().as_posix()])
        env_map["GLADRON_RUNTIME_ROOT"] = runtime_root.resolve().as_posix()
    if enable_brain_tools:
        args_list.append("--enable-brain-tools")
    if pythonpath is not None:
        env_map["PYTHONPATH"] = pythonpath.resolve().as_posix()

    entry = McpEntry(
        name="gladron",
        command=py_path.as_posix(),
        args=tuple(args_list),
        env=env_map,
    )
    schema = load_mcp_config_schema()
    return write_entry(config_path, entry, schema=schema)


def _detect_indent(raw_text: str) -> int:
    """Detect JSON indentation from existing file content, defaulting to 2."""
    for line in raw_text.splitlines():
        if line.startswith("  ") and not line.startswith("    "):
            return 2
        if line.startswith("    "):
            return 4
    return 2


def write_entry(
    config_path: Path,
    entry: McpEntry,
    *,
    schema: McpConfigSchema,
) -> Path:
    """Write or update MCP server entry preserving existing configuration semantics."""
    backup_path = Path(f"{config_path}.gladron-backup")

    # 1. Backup existing file once
    if config_path.is_file() and not backup_path.exists():
        shutil.copy2(config_path, backup_path)

    # 2. Parse existing JSON or start with empty dict
    if not config_path.is_file():
        data: dict[str, object] = {}
        indent = 2
    else:
        raw_text = config_path.read_text(encoding="utf-8")
        try:
            data_raw = json.loads(raw_text)
        except Exception as exc:
            raise ValidationFailure(f"malformed JSON in config file {config_path}: {exc}") from exc
        if not isinstance(data_raw, dict):
            raise ValidationFailure(f"config root must be a JSON object, got {type(data_raw).__name__}")
        data = data_raw
        indent = _detect_indent(raw_text)

    # 3. Configure servers mapping
    servers_raw = data.setdefault(schema.servers_key, {})
    if not isinstance(servers_raw, dict):
        raise ValidationFailure(f"{schema.servers_key} must be a JSON object")

    cmd_key = schema.entry_shape.get("command", "command")
    args_key = schema.entry_shape.get("args", "args")
    env_key = schema.entry_shape.get("env", "env")

    servers_raw[entry.name] = {
        cmd_key: entry.command,
        args_key: list(entry.args),
        env_key: dict(entry.env),
    }

    # 4. Atomic write
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = config_path.parent / f".tmp_{config_path.name}_{uuid.uuid4().hex}"
    temp_path.write_text(json.dumps(data, indent=indent) + "\n", encoding="utf-8")
    temp_path.replace(config_path)

    return config_path


def remove_entry(
    config_path: Path,
    *,
    schema: McpConfigSchema,
) -> bool:
    """Remove gladron MCP server entry; restore original backup if semantic equality holds."""
    if not config_path.is_file():
        return False

    raw_text = config_path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw_text)
    except Exception as exc:
        raise ValidationFailure(f"malformed JSON in config file {config_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValidationFailure(f"config root must be a JSON object, got {type(data).__name__}")

    servers = data.get(schema.servers_key)
    if not isinstance(servers, dict) or "gladron" not in servers:
        return False

    del servers["gladron"]

    # Check if restoring backup matches pre-install content
    backup_path = Path(f"{config_path}.gladron-backup")
    if backup_path.is_file():
        with contextlib.suppress(Exception):
            backup_data = json.loads(backup_path.read_text(encoding="utf-8"))
            if data == backup_data:
                shutil.copy2(backup_path, config_path)
                backup_path.unlink(missing_ok=True)
                return True

    indent = _detect_indent(raw_text)
    temp_path = config_path.parent / f".tmp_{config_path.name}_{uuid.uuid4().hex}"
    temp_path.write_text(json.dumps(data, indent=indent) + "\n", encoding="utf-8")
    temp_path.replace(config_path)
    return True
