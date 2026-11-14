"""Coding CLI tool catalog, live model discovery, and PowerShell setup guide."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.core.errors import GladronError, NotFoundError
from app.core.safe_exec import safe_run
from app.core.types import FrozenModel
from app.llm.registry import ModelRegistry
from app.llm.types import ModelInfo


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
        binary_names=("agy", "antigravity"),
        default_model="gemini-3.8-flash",
        env_var_name="GEMINI_API_KEY",
        docs_url="https://ai.google.dev/gemini-api/docs",
        install_command="npm install -g @google/gemini-cli",
        prereq_command="node --version",
        prereq_hint="Prints v20.x or newer for Node.js LTS.",
        compatible_providers=frozenset({"gemini", "anthropic", "openai"}),
    ),
    _CliToolSpec(
        tool_id="codex",
        display_name="OpenAI Codex CLI",
        brand="openai",
        binary_names=("codex",),
        default_model="gpt-4o",
        env_var_name="OPENAI_API_KEY",
        docs_url="https://platform.openai.com/docs",
        install_command="npm install -g @openai/codex",
        prereq_command="node --version",
        prereq_hint="Prints v20.x or newer for Node.js LTS.",
        compatible_providers=frozenset({"openai"}),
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


def _build_setup_steps(spec: _CliToolSpec) -> list[CliSetupStep]:
    """Build the 5-step Windows PowerShell setup guide for a coding CLI tool."""
    auth_cmd = f"$env:{spec.env_var_name} = '<your-key>'"
    verify_cmd = f"{spec.binary_names[0]} --version"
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
        CliSetupStep(
            step_number=3,
            title="Configure API Key / Auth",
            description=(
                f"Export {spec.env_var_name} in your shell session or store the key in "
                "Settings > Providers & Keys."
            ),
            command=auth_cmd,
            verification_hint="Environment variable or vault entry is populated.",
        ),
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
    options.sort(key=lambda opt: (not opt.recommended, opt.provider, opt.id))
    return options


def _resolve_binary(binary_names: tuple[str, ...]) -> str | None:
    for binary in binary_names:
        resolved = shutil.which(binary)
        if resolved is not None:
            return str(Path(resolved))
    return None


def _probe_binary_version(resolved_path: str) -> str | None:
    try:
        result = safe_run(
            [str(Path(resolved_path)), "--version"],
            cwd=Path.cwd(),
            timeout_s=5.0,
        )
    except (GladronError, OSError):
        return None
    if result.timed_out or result.returncode != 0:
        return None
    raw_output = (result.stdout or result.stderr).strip()
    if not raw_output:
        return None
    return raw_output.splitlines()[0].strip()


def probe_cli_tool(tool_id: str, registry: ModelRegistry) -> CliToolEntry:
    """Discover binary, probe version, and build live model catalog for one CLI tool."""
    spec = _CLI_TOOL_SPEC_MAP.get(tool_id)
    if spec is None:
        raise NotFoundError(
            f"Unknown coding CLI tool: {tool_id!r}",
            details={"tool_id": tool_id, "supported": list(SUPPORTED_CLI_TOOL_IDS)},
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
    )


def list_cli_catalog(registry: ModelRegistry) -> list[CliToolEntry]:
    """Probe and return catalog entries for all supported coding CLI tools."""
    return [probe_cli_tool(spec.tool_id, registry) for spec in _CLI_TOOL_SPECS]
