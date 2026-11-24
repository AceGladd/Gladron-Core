"""Coding CLI tool catalog, live model discovery, and PowerShell setup guide."""

from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import Field

from app.core.errors import GladronError, NotFoundError
from app.core.safe_exec import safe_run
from app.core.types import FrozenModel
from app.llm.providers.antigravity_cli import parse_agy_models_output, resolve_agy_binary
from app.llm.providers.codex_cli import resolve_codex_binary
from app.llm.registry import ModelRegistry
from app.llm.types import ModelInfo
from app.workers.generic_cli import CliManifest


class CliSetupStep(FrozenModel):
    """Single actionable step in a coding CLI tool's Windows setup guide."""

    step_number: int
    title: str
    description: str
    command: str
    verification_hint: str


class CliToolModelOption(FrozenModel):
    """Compatible LLM option surfaced for a coding CLI tool with live pricing."""

    id: str
    display_name: str
    provider: str
    brand: str
    context_window: int
    input_price_per_mtok: float
    output_price_per_mtok: float
    recommended: bool = False


class CliToolEntry(FrozenModel):
    """Complete discovery, model compatibility, and setup metadata for one coding CLI tool."""

    tool_id: str
    display_name: str
    brand: str
    binary_names: list[str]
    installed: bool
    resolved_path: str | None
    version: str | None
    default_model: str
    available_models: list[CliToolModelOption]
    setup_steps: list[CliSetupStep]
    docs_url: str
    env_var_name: str
    auth_mode: str = "api_key"
    requires_api_key: bool = True
    is_custom: bool = False
    command: list[str] = Field(default_factory=list)
    prompt_via: str = "arg"
    version_args: list[str] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _CliToolSpec:
    tool_id: str
    display_name: str
    brand: str
    binary_names: tuple[str, ...]
    default_model: str
    env_var_name: str
    docs_url: str
    install_command: str
    prereq_command: str
    prereq_hint: str
    compatible_providers: frozenset[str]
    auth_mode: str = "api_key"
    requires_api_key: bool = True


_CLI_TOOL_SPECS: Final[tuple[_CliToolSpec, ...]] = (
    _CliToolSpec(
        tool_id="opencode",
        display_name="OpenCode CLI",
        brand="opencode",
        binary_names=("opencode",),
        default_model="claude-sonnet-4-5",
        env_var_name="OPENAI_API_KEY",
        docs_url="https://opencode.ai/docs",
        install_command="npm install -g opencode-ai",
        prereq_command="node --version",
        prereq_hint="Prints v20.x or newer for Node.js LTS.",
        compatible_providers=frozenset(
            {"gemini", "anthropic", "openai", "deepseek", "xai", "ollama"}
        ),
    ),
    _CliToolSpec(
        tool_id="claude_code",
        display_name="Claude Code CLI",
        brand="claude",
        binary_names=("claude",),
        default_model="claude-sonnet-4-5",
        env_var_name="ANTHROPIC_API_KEY",
        docs_url="https://docs.anthropic.com/en/docs/claude-code",
        install_command="npm install -g @anthropic-ai/claude-code",
        prereq_command="node --version",
        prereq_hint="Prints v20.x or newer for Node.js LTS.",
        compatible_providers=frozenset({"anthropic"}),
    ),
    _CliToolSpec(
        tool_id="antigravity",
        display_name="Antigravity CLI",
        brand="gemini",
        binary_names=("agy",),
        default_model="gemini-3.8-flash-high",
        env_var_name="",
        docs_url="https://antigravity.google/docs",
        install_command="irm https://antigravity.google/cli/install.ps1 | iex",
        prereq_command="agy --version",
        prereq_hint="Prints the installed Antigravity CLI version (for example 1.5.9).",
        compatible_providers=frozenset({"antigravity_cli", "gemini", "anthropic", "openai"}),
        auth_mode="session_quota",
        requires_api_key=False,
    ),
    _CliToolSpec(
        tool_id="codex",
        display_name="ChatGPT Pro · Codex CLI",
        brand="codex",
        binary_names=("codex",),
        default_model="gpt-5.3-codex",
        env_var_name="",
        docs_url="https://developers.openai.com/codex/cli/",
        install_command="npm install -g @openai/codex",
        prereq_command="node --version",
        prereq_hint="Prints v20.x or newer for Node.js LTS.",
        compatible_providers=frozenset({"codex_cli", "openai"}),
        auth_mode="session_quota",
        requires_api_key=False,
    ),
    _CliToolSpec(
        tool_id="gemini_cli",
        display_name="Gemini CLI",
        brand="gemini",
        binary_names=("gemini",),
        default_model="gemini-2.5-pro",
        env_var_name="GEMINI_API_KEY",
        docs_url="https://ai.google.dev/gemini-api/docs",
        install_command="npm install -g @google/gemini-cli",
        prereq_command="node --version",
        prereq_hint="Prints v20.x or newer for Node.js LTS.",
        compatible_providers=frozenset({"gemini", "anthropic", "openai"}),
    ),
    _CliToolSpec(
        tool_id="aider",
        display_name="Aider Coding CLI",
        brand="meta",
        binary_names=("aider",),
        default_model="claude-sonnet-4-5",
        env_var_name="OPENAI_API_KEY",
        docs_url="https://aider.chat/docs/",
        install_command="uv tool install aider-chat",
        prereq_command="uv --version",
        prereq_hint="Prints the installed uv version (for example uv 0.5+).",
        compatible_providers=frozenset(
            {"gemini", "anthropic", "openai", "deepseek", "xai", "ollama"}
        ),
    ),
)

_CLI_TOOL_SPEC_MAP: Final[dict[str, _CliToolSpec]] = {
    spec.tool_id: spec for spec in _CLI_TOOL_SPECS
}
SUPPORTED_CLI_TOOL_IDS: Final[tuple[str, ...]] = tuple(
    spec.tool_id for spec in _CLI_TOOL_SPECS
)
CORE_CLI_TOOL_IDS: Final[frozenset[str]] = frozenset({"antigravity", "gemini_cli"})


def _build_setup_steps(spec: _CliToolSpec) -> list[CliSetupStep]:
    """Build the 5-step Windows PowerShell setup guide for a coding CLI tool."""
    verify_cmd = f"{spec.binary_names[0]} --version"
    if not spec.requires_api_key:
        if spec.tool_id == "codex":
            step3 = CliSetupStep(
                step_number=3,
                title="Sign In with ChatGPT Pro",
                description=(
                    "Sign in with your ChatGPT Pro / Plus account via OAuth — "
                    "no OpenAI API key is required."
                ),
                command="codex login",
                verification_hint=(
                    "Opens your browser for ChatGPT login and saves session auth in ~/.codex/auth.json."
                ),
            )
        else:
            step3 = CliSetupStep(
                step_number=3,
                title="Verify Session Quota Login",
                description=(
                    f"{spec.display_name} runs on your active Antigravity session quota "
                    "— no paid API key is required."
                ),
                command=f"{spec.binary_names[0]} models",
                verification_hint=(
                    "Lists your Antigravity session quota models without API key prompts."
                ),
            )
    else:
        auth_cmd = f"$env:{spec.env_var_name} = '<your-key>'"
        step3 = CliSetupStep(
            step_number=3,
            title="Configure API Key / Auth",
            description=(
                f"Export {spec.env_var_name} in your shell session or store the key in "
                "Settings > Providers & Keys."
            ),
            command=auth_cmd,
            verification_hint="Environment variable or vault entry is populated.",
        )

    return [
        CliSetupStep(
            step_number=1,
            title="Prerequisites",
            description="Verify the required runtime is installed and available on PATH.",
            command=spec.prereq_command,
            verification_hint=spec.prereq_hint,
        ),
        CliSetupStep(
            step_number=2,
            title="Install CLI",
            description=f"Install {spec.display_name} globally in PowerShell.",
            command=spec.install_command,
            verification_hint="Installer finishes with exit code 0.",
        ),
        step3,
        CliSetupStep(
            step_number=4,
            title="Bind Project Hooks",
            description=(
                "Attach Gladron managed Git hooks to your project repository, or click "
                "Settings > Workers (CLI) > Install / Repair hooks."
            ),
            command="python -m app hooks install --project <project_id>",
            verification_hint="Hook status shows post-commit and pre-push installed.",
        ),
        CliSetupStep(
            step_number=5,
            title="Verify Integration",
            description=f"Confirm {spec.display_name} responds cleanly from PowerShell.",
            command=verify_cmd,
            verification_hint=f"Prints the {spec.display_name} version without errors.",
        ),
    ]


def _model_to_cli_option(model: ModelInfo, *, default_model: str) -> CliToolModelOption:
    return CliToolModelOption(
        id=model.id,
        display_name=model.id,
        provider=model.provider,
        brand=model.provider,
        context_window=(
            model.context_window
            if model.context_window is not None and model.context_window > 0
            else 128000
        ),
        input_price_per_mtok=model.input_price_per_mtok or 0.0,
        output_price_per_mtok=model.output_price_per_mtok or 0.0,
        recommended=(model.id == default_model),
    )


def _compatible_models(
    spec: _CliToolSpec,
    all_models: list[ModelInfo],
) -> list[CliToolModelOption]:
    options = [
        _model_to_cli_option(m, default_model=spec.default_model)
        for m in all_models
        if m.provider in spec.compatible_providers
    ]
    options.sort(
        key=lambda opt: (
            opt.provider not in ("antigravity_cli", "codex_cli"),
            not opt.recommended,
            opt.provider,
            opt.id,
        )
    )
    return options


def _resolve_binary(binary_names: tuple[str, ...]) -> str | None:
    for binary in binary_names:
        resolved = shutil.which(binary)
        if resolved is not None:
            return str(Path(resolved))
    if any(Path(name.strip()).stem.lower() in ("agy", "antigravity") for name in binary_names):
        return resolve_agy_binary(binary_names)
    if any(Path(name.strip()).stem.lower() == "codex" for name in binary_names):
        return resolve_codex_binary()
    return None


_PROBE_CACHE_TTL_S: Final[float] = 15.0
_PROBE_CACHE_LOCK: Final[threading.Lock] = threading.Lock()
_PROBE_VERSION_CACHE: dict[tuple[tuple[str, ...], int, int], tuple[float, str | None]] = {}


def clear_probe_version_cache() -> None:
    """Clear the cached CLI binary `--version` probe results."""
    with _PROBE_CACHE_LOCK:
        _PROBE_VERSION_CACHE.clear()


def _binary_mtime_ns(exe_arg: str) -> int:
    try:
        return int(Path(exe_arg).stat().st_mtime_ns)
    except OSError:
        return 0


def _probe_binary_version(resolved_path: str, *, use_cache: bool = True) -> str | None:
    return _probe_args_version([str(Path(resolved_path)), "--version"], use_cache=use_cache)


def _probe_args_version(args: Sequence[str], *, use_cache: bool = True) -> str | None:
    if not args:
        return None
    cache_key = (tuple(args), _binary_mtime_ns(args[0]), id(safe_run))
    now = time.monotonic()
    if use_cache:
        with _PROBE_CACHE_LOCK:
            cached = _PROBE_VERSION_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _PROBE_CACHE_TTL_S:
                return cached[1]
    try:
        result = safe_run(
            list(args),
            cwd=Path.cwd(),
            timeout_s=5.0,
        )
    except (GladronError, OSError):
        return None
    version: str | None = None
    if not result.timed_out and result.returncode == 0:
        raw_output = (result.stdout or result.stderr).strip()
        if raw_output:
            version = raw_output.splitlines()[0].strip()
    if use_cache:
        with _PROBE_CACHE_LOCK:
            _PROBE_VERSION_CACHE[cache_key] = (time.monotonic(), version)
    return version


def _resolve_custom_binary(cmd0: str) -> str | None:
    resolved = shutil.which(cmd0)
    if resolved is not None:
        return str(Path(resolved))
    candidate = Path(cmd0)
    if candidate.is_file():
        return str(candidate)
    return _resolve_binary((cmd0,))


def probe_custom_cli_manifest(
    manifest: CliManifest,
    registry: ModelRegistry,
) -> CliToolEntry:
    """Build a CliToolEntry by probing a user-registered custom CLI manifest."""
    cmd0 = manifest.command[0] if manifest.command else manifest.name
    resolved_path = _resolve_custom_binary(cmd0)
    probe_args = list(manifest.version_args) if manifest.version_args else [cmd0, "--version"]
    if resolved_path is not None and probe_args:
        probe_args = [resolved_path, *probe_args[1:]]
    version = _probe_args_version(probe_args) if resolved_path is not None else None
    installed = resolved_path is not None and (version is not None or Path(resolved_path).is_file())

    all_models = registry.list()
    compat_provs = set(manifest.compatible_providers) if manifest.compatible_providers else None
    filtered_models = [
        m for m in all_models if compat_provs is None or m.provider in compat_provs
    ]
    default_model = manifest.default_model or (filtered_models[0].id if filtered_models else "default")
    options = [_model_to_cli_option(m, default_model=default_model) for m in filtered_models]
    options.sort(key=lambda opt: (not opt.recommended, opt.provider, opt.id))

    cmd_preview = " ".join(manifest.command)
    steps = [
        CliSetupStep(
            step_number=1,
            title="Custom CLI Manifest Loaded",
            description=f"Loaded declarative TOML manifest for {manifest.display_name or manifest.name}.",
            command=f"# Manifest binary: {cmd0}",
            verification_hint="Manifest validated against forbidden shell policy.",
        ),
        CliSetupStep(
            step_number=2,
            title="Verify Probe Command",
            description="Run safe non-shell version probe.",
            command=" ".join(probe_args),
            verification_hint="Command exits cleanly with code 0.",
        ),
        CliSetupStep(
            step_number=3,
            title="Dispatch Preview",
            description=f"Prompt mode: {manifest.prompt_via} | Timeout: {manifest.timeout_s:.0f}s",
            command=cmd_preview,
            verification_hint="Ready for Coder or Reviewer assignment.",
        ),
    ]

    return CliToolEntry(
        tool_id=manifest.name,
        display_name=manifest.display_name or manifest.name,
        brand="custom",
        binary_names=[cmd0],
        installed=installed,
        resolved_path=resolved_path,
        version=version,
        default_model=default_model,
        available_models=options,
        setup_steps=steps,
        docs_url=manifest.docs_url,
        env_var_name=manifest.env_var_name,
        auth_mode=manifest.auth_mode,
        requires_api_key=manifest.requires_api_key,
        is_custom=True,
        command=list(manifest.command),
        prompt_via=manifest.prompt_via,
        version_args=list(manifest.version_args),
    )


def probe_cli_tool(
    tool_id: str,
    registry: ModelRegistry,
    *,
    custom_manifests: Sequence[CliManifest] = (),
) -> CliToolEntry:
    """Discover binary, probe version, and build live model catalog for one CLI tool."""
    spec = _CLI_TOOL_SPEC_MAP.get(tool_id)
    if spec is None:
        custom_map = {m.name: m for m in custom_manifests}
        custom = custom_map.get(tool_id)
        if custom is not None:
            return probe_custom_cli_manifest(custom, registry)
        raise NotFoundError(
            f"Unknown coding CLI tool: {tool_id!r}",
            details={
                "tool_id": tool_id,
                "supported": [*SUPPORTED_CLI_TOOL_IDS, *custom_map.keys()],
            },
        )

    resolved_path = _resolve_binary(spec.binary_names)
    installed = resolved_path is not None
    version = _probe_binary_version(resolved_path) if resolved_path is not None else None
    all_models = registry.list()

    return CliToolEntry(
        tool_id=spec.tool_id,
        display_name=spec.display_name,
        brand=spec.brand,
        binary_names=list(spec.binary_names),
        installed=installed,
        resolved_path=resolved_path,
        version=version,
        default_model=spec.default_model,
        available_models=_compatible_models(spec, all_models),
        setup_steps=_build_setup_steps(spec),
        docs_url=spec.docs_url,
        env_var_name=spec.env_var_name,
        auth_mode=spec.auth_mode,
        requires_api_key=spec.requires_api_key,
    )


def _fetch_live_agy_models(resolved_path: str) -> list[ModelInfo]:
    """Query `agy models` with bounded timeout and return parsed ModelInfo entries."""
    try:
        res = safe_run(
            [str(Path(resolved_path)), "models"],
            cwd=Path.cwd(),
            timeout_s=15.0,
        )
    except (GladronError, OSError):
        return []
    if res.timed_out or res.returncode != 0:
        return []
    return parse_agy_models_output(res.stdout)


def sync_cli_tool_models(
    tool_id: str,
    registry: ModelRegistry,
    *,
    custom_manifests: Sequence[CliManifest] = (),
) -> tuple[CliToolEntry, str]:
    """Refresh available models for a coding CLI tool using live CLI query when supported."""
    spec = _CLI_TOOL_SPEC_MAP.get(tool_id)
    if spec is None:
        custom_map = {m.name: m for m in custom_manifests}
        custom = custom_map.get(tool_id)
        if custom is not None:
            return probe_custom_cli_manifest(custom, registry), "registry_cache"
        raise NotFoundError(
            f"Unknown coding CLI tool: {tool_id!r}",
            details={
                "tool_id": tool_id,
                "supported": [*SUPPORTED_CLI_TOOL_IDS, *custom_map.keys()],
            },
        )

    resolved_path = _resolve_binary(spec.binary_names)
    installed = resolved_path is not None
    version = _probe_binary_version(resolved_path) if resolved_path is not None else None
    all_models = list(registry.list())
    sync_source = "registry_cache"

    if tool_id == "antigravity" and resolved_path is not None:
        live_models = _fetch_live_agy_models(resolved_path)
        if live_models:
            sync_source = "live_cli"
            seen_live = {m.id for m in live_models}
            remaining = [
                m
                for m in all_models
                if not (m.provider == "antigravity_cli" and m.id in seen_live)
            ]
            all_models = [*live_models, *remaining]

    entry = CliToolEntry(
        tool_id=spec.tool_id,
        display_name=spec.display_name,
        brand=spec.brand,
        binary_names=list(spec.binary_names),
        installed=installed,
        resolved_path=resolved_path,
        version=version,
        default_model=spec.default_model,
        available_models=_compatible_models(spec, all_models),
        setup_steps=_build_setup_steps(spec),
        docs_url=spec.docs_url,
        env_var_name=spec.env_var_name,
        auth_mode=spec.auth_mode,
        requires_api_key=spec.requires_api_key,
    )
    return entry, sync_source


def list_cli_catalog(
    registry: ModelRegistry,
    *,
    custom_manifests: Sequence[CliManifest] = (),
    tool_ids: Collection[str] | None = None,
) -> list[CliToolEntry]:
    """Probe and return catalog entries for requested built-in and custom coding CLI tools."""
    allowed = set(tool_ids) if tool_ids is not None else None
    specs = (
        tuple(spec for spec in _CLI_TOOL_SPECS if spec.tool_id in allowed)
        if allowed is not None
        else _CLI_TOOL_SPECS
    )
    manifests = (
        tuple(m for m in custom_manifests if m.name in allowed)
        if allowed is not None
        else tuple(custom_manifests)
    )
    total_jobs = len(specs) + len(manifests)
    if total_jobs <= 1:
        entries = [probe_cli_tool(spec.tool_id, registry) for spec in specs]
        entries.extend(probe_custom_cli_manifest(manifest, registry) for manifest in manifests)
        return entries

    max_workers = min(total_jobs, 6)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        builtin_futures = [
            pool.submit(probe_cli_tool, spec.tool_id, registry)
            for spec in specs
        ]
        custom_futures = [
            pool.submit(probe_custom_cli_manifest, manifest, registry)
            for manifest in manifests
        ]
        entries = [fut.result() for fut in builtin_futures]
        entries.extend(fut.result() for fut in custom_futures)
    return entries
