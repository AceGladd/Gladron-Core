"""Configuration management and policy loader."""

from __future__ import annotations

import contextlib
import enum
import os
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import Field, ValidationError

from app.core.enums import AutonomyMode, Severity
from app.core.errors import ConfigError
from app.core.types import FrozenModel


@dataclass(frozen=True, slots=True)
class DataDirs:
    root: Path
    logs: Path
    events: Path
    worktrees: Path
    tools: Path
    cache: Path
    projects: Path
    db_path: Path
    settings_path: Path

    @property
    def custom_clis(self) -> Path:
        """Directory storing declarative custom CLI manifest TOML files."""
        return self.root / "custom_clis"

    @property
    def global_brain(self) -> Path:
        """Directory storing global Rules.md shared across all projects."""
        return self.root / "global_brain"


def default_data_dir() -> Path:
    override = os.environ.get("GLADRON_DATA_DIR")
    if override and override.strip():
        return Path(override.strip())
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data and local_app_data.strip():
        return Path(local_app_data.strip()) / "Gladron"
    raise ConfigError("Neither GLADRON_DATA_DIR nor LOCALAPPDATA environment variable is set")


def ensure_data_dirs(root: Path) -> DataDirs:
    logs = root / "logs"
    events = root / "events"
    worktrees = root / "worktrees"
    tools = root / "tools"
    cache = root / "cache"
    projects = root / "projects"
    custom_clis = root / "custom_clis"
    global_brain = root / "global_brain"
    for directory in (root, logs, events, worktrees, tools, cache, projects, custom_clis, global_brain):
        directory.mkdir(parents=True, exist_ok=True)
    db_path = root / "gladron.db"
    settings_path = root / "settings.toml"
    return DataDirs(
        root=root,
        logs=logs,
        events=events,
        worktrees=worktrees,
        tools=tools,
        cache=cache,
        projects=projects,
        db_path=db_path,
        settings_path=settings_path,
    )


CompletionSignal = Literal["commit", "handoff", "adapter"]
ExecutionMode = Literal["cli", "direct_api", "hybrid"]
WorkerPriority = str
NotificationChannel = Literal["toast", "tray", "ntfy"]
SandboxMode = Literal["worktree", "wsl2", "docker", "windows_sandbox"]
MergeStrategy = Literal["ff-only", "squash"]
GraphProvider = Literal["graphify", "builtin"]
PreflightLlm = Literal["off", "local", "router"]
MutationMode = Literal["off", "warn", "block"]
RedTeamMode = Literal["off", "advisory", "block_high"]
UiVisual = Literal["off", "auto", "on"]

DEFAULT_EXECUTION_MODE: ExecutionMode = "hybrid"
DEFAULT_ENABLED_PROVIDERS: tuple[str, ...] = ("gemini",)

DEFAULT_COMPLETION_SIGNALS: tuple[CompletionSignal, ...] = ("commit", "handoff", "adapter")
DEFAULT_WORKER_PRIORITY: tuple[WorkerPriority, ...] = (
    "agy_headless",
    "mcp_file",
    "gui_cdp",
    "gui_uia",
)
DEFAULT_NOTIFY: tuple[NotificationChannel, ...] = ("toast",)
DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    "tests/contract/**",
    ".gladron_brain/**",
    "GLADRON_MASTER_SPEC.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".github/workflows/**",
    "scripts/check_stubs.py",
    "scripts/check_config_integrity.py",
    "scripts/check.ps1",
    "policy.toml",
    "tech-lock.json",
    "architecture.toml",
)

DEFAULT_ALLOWED_LICENSES: tuple[str, ...] = (
    "MIT",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "PSF-2.0",
    "MPL-2.0",
    "Unlicense",
    "0BSD",
    "CC0-1.0",
)

DEFAULT_REVIEW_LICENSES: tuple[str, ...] = (
    "LGPL-2.1",
    "LGPL-3.0",
    "GPL-2.0",
    "GPL-3.0",
    "AGPL-3.0",
)

DEFAULT_RESEARCH_ALLOWLIST: tuple[str, ...] = (
    "pypi.org",
    "registry.npmjs.org",
    "api.github.com",
    "api.osv.dev",
    "endoflife.date",
    "docs.graphify.com",
    "antigravity.google",
    "docs.python.org",
    "fastapi.tiangolo.com",
    "docs.pydantic.dev",
)


class Settings(FrozenModel):
    execution_mode: ExecutionMode = DEFAULT_EXECUTION_MODE
    max_attempts: Literal[5] = 5
    human_resume_attempts: int = Field(3, ge=1, le=5)
    module_timeout_minutes: int = Field(45, ge=5, le=480)
    verify_timeout_seconds: int = Field(180, ge=10, le=3600)
    autonomy_mode: AutonomyMode = AutonomyMode.COLLABORATIVE_PARTNER
    auto_pilot: bool = False
    auto_pilot_max_modules: int = Field(3, ge=1, le=50)
    auto_slice: bool = False
    verify_sandbox: SandboxMode = "worktree"
    merge_strategy: MergeStrategy = "ff-only"
    push_after_pass: bool = False
    outer_loop_ci: bool = True
    graph_provider: GraphProvider = "graphify"
    graph_blast_depth: int = Field(3, ge=1, le=6)
    preflight_llm: PreflightLlm = "off"
    techintel_refresh_hours: int = Field(24, ge=1, le=168)
    completion_signals: list[CompletionSignal] = Field(
        default_factory=lambda: list(DEFAULT_COMPLETION_SIGNALS)
    )
    worker_priority: list[WorkerPriority] = Field(
        default_factory=lambda: list(DEFAULT_WORKER_PRIORITY)
    )
    daily_budget_usd: float | None = Field(default=None, ge=0.0)
    notify: list[NotificationChannel] = Field(default_factory=lambda: list(DEFAULT_NOTIFY))
    allowed_project_roots: list[str] = Field(default_factory=list)
    protected_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_PROTECTED_PATHS))
    api_host: Literal["127.0.0.1"] = "127.0.0.1"
    api_port: int = Field(8420, ge=1024, le=65535)
    show_extra_providers: bool = False
    enabled_providers: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ENABLED_PROVIDERS)
    )
    security_gates_enabled: bool = False
    advanced_workspace_enabled: bool = False
    gemini_quota_only_models: bool = True
    gemini_auto_rotate_quota: bool = True
    gemini_embeddings_enabled: bool = False


class SupplyChainPolicy(FrozenModel):
    min_release_age_days: int = Field(14, ge=0, le=365)
    allow_prerelease: bool = False
    max_vuln_severity: Severity = Severity.MEDIUM
    binary_only_python: bool = True
    ignore_npm_scripts: bool = True
    typosquat_check: bool = True


class LicensePolicy(FrozenModel):
    allowed: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_LICENSES))
    review: list[str] = Field(default_factory=lambda: list(DEFAULT_REVIEW_LICENSES))


class ResearchPolicy(FrozenModel):
    allowlist: list[str] = Field(default_factory=lambda: list(DEFAULT_RESEARCH_ALLOWLIST))


class GatesPolicy(FrozenModel):
    mutation_mode: MutationMode = "off"
    red_team_mode: RedTeamMode = "advisory"
    ui_visual: UiVisual = "auto"
    strict_mode: bool = False


class AutonomyPolicy(FrozenModel):
    mode: AutonomyMode = AutonomyMode.COLLABORATIVE_PARTNER


class PolicyConfig(FrozenModel):
    supply_chain: SupplyChainPolicy = Field(default_factory=SupplyChainPolicy)
    licenses: LicensePolicy = Field(default_factory=LicensePolicy)
    research: ResearchPolicy = Field(default_factory=ResearchPolicy)
    gates: GatesPolicy = Field(default_factory=GatesPolicy)
    autonomy: AutonomyPolicy = Field(default_factory=AutonomyPolicy)


def _format_toml_value(val: object) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, enum.Enum):
        escaped = str(val.value).replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(val, str):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(val, (list, tuple)):
        items = [_format_toml_value(x) for x in val]
        return f"[{', '.join(items)}]"
    raise ValueError(f"Unsupported TOML value type: {type(val)}")


def render_settings_toml(settings: Settings) -> str:
    lines: list[str] = []
    for key in sorted(type(settings).model_fields.keys()):
        # An absent list keeps automatic CLI discovery enabled across restarts.
        if key == "enabled_providers" and key not in settings.model_fields_set:
            continue
        val = getattr(settings, key)
        if val is None:
            continue
        lines.append(f"{key} = {_format_toml_value(val)}\n")
    return "".join(lines)


def write_default_settings(path: Path) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    content = render_settings_toml(Settings())
    with tempfile.NamedTemporaryFile(
        dir=path.parent,
        delete=False,
        mode="w",
        encoding="utf-8",
        newline="\n",
    ) as temp_file:
        temp_path = Path(temp_file.name)
        temp_file.write(content)
        temp_file.flush()

    try:
        temp_path.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
        raise
    return True


def save_settings(settings: Settings, data_dir: Path | None = None) -> None:
    """Atomically persist settings to settings.toml using UTF-8 and LF newlines."""
    target_dir = default_data_dir() if data_dir is None else data_dir
    dirs = ensure_data_dirs(target_dir)
    path = dirs.settings_path
    path.parent.mkdir(parents=True, exist_ok=True)
    content = render_settings_toml(settings)
    with tempfile.NamedTemporaryFile(
        dir=path.parent,
        delete=False,
        mode="w",
        encoding="utf-8",
        newline="\n",
    ) as temp_file:
        temp_path = Path(temp_file.name)
        temp_file.write(content)
        temp_file.flush()

    try:
        temp_path.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
        raise



def load_settings(data_dir: Path | None = None) -> Settings:
    target_dir = default_data_dir() if data_dir is None else data_dir
    dirs = ensure_data_dirs(target_dir)
    if not dirs.settings_path.is_file():
        return Settings()

    try:
        raw_text = dirs.settings_path.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise ConfigError("Invalid TOML syntax in settings file") from None

    if not isinstance(data, dict):
        raise ConfigError("Settings file root must be a table")

    unknown_keys = sorted(set(data.keys()) - set(Settings.model_fields.keys()))
    if unknown_keys:
        raise ConfigError(f"Unknown settings key(s): {', '.join(unknown_keys)}")

    try:
        return Settings.model_validate(data)
    except ValidationError as e:
        keys = sorted({str(err["loc"][0]) for err in e.errors() if err.get("loc")})
        raise ConfigError(f"Invalid settings value for key(s): {', '.join(keys)}") from None


VALID_POLICY_TABLES: Final[frozenset[str]] = frozenset({
    "supply_chain",
    "licenses",
    "research",
    "gates",
    "autonomy",
})


def load_policy(path: Path) -> PolicyConfig:
    if not path.exists():
        return PolicyConfig()
    if not path.is_file():
        raise ConfigError(f"Policy path is not a file: {path.name}")

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise ConfigError("Invalid TOML syntax in policy file") from None

    if not isinstance(data, dict):
        raise ConfigError("Policy file root must be a table")

    unknown_tables = sorted(set(data.keys()) - VALID_POLICY_TABLES)
    if unknown_tables:
        raise ConfigError(f"Unknown policy table(s): {', '.join(unknown_tables)}")

    table_models: dict[str, type[FrozenModel]] = {
        "supply_chain": SupplyChainPolicy,
        "licenses": LicensePolicy,
        "research": ResearchPolicy,
        "gates": GatesPolicy,
        "autonomy": AutonomyPolicy,
    }

    validated_tables: dict[str, Any] = {}
    for table_name, model_cls in table_models.items():
        if table_name in data:
            table_val = data[table_name]
            if not isinstance(table_val, dict):
                raise ConfigError(f"Policy section [{table_name}] must be a table")
            unknown_keys = sorted(set(table_val.keys()) - set(model_cls.model_fields.keys()))
            if unknown_keys:
                raise ConfigError(
                    f"Unknown policy key(s) in [{table_name}]: {', '.join(unknown_keys)}"
                )
            try:
                validated_tables[table_name] = model_cls.model_validate(table_val)
            except ValidationError as e:
                keys = sorted({str(err["loc"][0]) for err in e.errors() if err.get("loc")})
                raise ConfigError(
                    f"Invalid policy value in [{table_name}] for key(s): {', '.join(keys)}"
                ) from None
        else:
            validated_tables[table_name] = model_cls()

    return PolicyConfig(
        supply_chain=validated_tables["supply_chain"],
        licenses=validated_tables["licenses"],
        research=validated_tables["research"],
        gates=validated_tables["gates"],
        autonomy=validated_tables["autonomy"],
    )
