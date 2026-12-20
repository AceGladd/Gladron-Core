"""Built-in declarative CLI worker manifests for supported coding CLI agents.

Each manifest maps a cataloged coding CLI tool (`claude_code`, `gemini_cli`,
`codex`, `opencode`, `aider`) to a `GenericCliAdapter` so selecting any
installed CLI tool in Settings dispatches through a real WorkerAdapter.
Custom TOML manifests in `%LOCALAPPDATA%\\Gladron\\custom_clis\\` always take
precedence over these built-in defaults.
"""

from __future__ import annotations

from typing import Final

from app.workers.base import WorkerAdapter
from app.workers.generic_cli import CliManifest, GenericCliAdapter

__all__ = [
    "BUILTIN_CLI_MANIFESTS",
    "register_builtin_cli_adapters",
]

_COMMON_QUOTA_PATTERNS: Final[tuple[str, ...]] = (
    r"quota\s+exceeded",
    r"resource[_\s]+exhausted",
    r"usage\s+limit",
    r"rate[_\s]+limit",
    r"too\s+many\s+requests",
    r"\b429\b",
)

_COMMON_AUTH_PATTERNS: Final[tuple[str, ...]] = (
    r"authentication\s+required",
    r"not\s+logged\s*in",
    r"unauthenticated",
    r"unauthorized",
    r"invalid\s+api\s+key",
    r"missing\s+api\s+key",
    r"\b401\b",
)

BUILTIN_CLI_MANIFESTS: Final[tuple[CliManifest, ...]] = (
    CliManifest(
        name="claude_code",
        command=("claude", "-p", "{instruction}", "--output-format", "text"),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=_COMMON_QUOTA_PATTERNS,
        auth_patterns=_COMMON_AUTH_PATTERNS,
        version_args=("claude", "--version"),
        timeout_s=1800.0,
        display_name="Claude Code CLI",
        default_model="claude-opus-5-5",
        compatible_providers=("claude_cli", "anthropic"),
        docs_url="https://docs.anthropic.com/en/docs/claude-code",
        env_var_name="",
        requires_api_key=False,
        auth_mode="session_quota",
        model_flag="--model",
    ),
    CliManifest(
        name="gemini_cli",
        command=("gemini", "-p", "{instruction}"),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=_COMMON_QUOTA_PATTERNS,
        auth_patterns=_COMMON_AUTH_PATTERNS,
        version_args=("gemini", "--version"),
        timeout_s=1800.0,
        display_name="Gemini CLI (API Key)",
        default_model="gemini-4-neon",
        compatible_providers=("gemini",),
        docs_url="https://ai.google.dev/gemini-api/docs",
        env_var_name="GEMINI_API_KEY",
        requires_api_key=True,
        auth_mode="api_key",
        model_flag="-m",
    ),
    CliManifest(
        name="codex",
        command=(
            "codex",
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--json",
            "{instruction}",
        ),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=_COMMON_QUOTA_PATTERNS,
        auth_patterns=_COMMON_AUTH_PATTERNS,
        version_args=("codex", "--version"),
        timeout_s=1800.0,
        display_name="ChatGPT Pro · Codex CLI",
        default_model="gpt-6.2-sol",
        compatible_providers=("codex_cli", "openai"),
        docs_url="https://developers.openai.com/codex/cli/",
        env_var_name="",
        requires_api_key=False,
        auth_mode="session_quota",
        model_flag="--model",
    ),
    CliManifest(
        name="opencode",
        command=("opencode", "run", "{instruction}"),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=_COMMON_QUOTA_PATTERNS,
        auth_patterns=_COMMON_AUTH_PATTERNS,
        version_args=("opencode", "--version"),
        timeout_s=1800.0,
        display_name="OpenCode CLI",
        default_model="claude-sonnet-5-5",
        compatible_providers=("gemini", "anthropic", "openai", "deepseek", "zhipu", "xai", "ollama"),
        docs_url="https://opencode.ai/docs",
        env_var_name="OPENAI_API_KEY",
        requires_api_key=True,
        auth_mode="api_key",
        model_flag="--model",
    ),
    CliManifest(
        name="aider",
        command=("aider", "--yes-always", "--no-auto-commits", "--message", "{instruction}"),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=_COMMON_QUOTA_PATTERNS,
        auth_patterns=_COMMON_AUTH_PATTERNS,
        version_args=("aider", "--version"),
        timeout_s=1800.0,
        display_name="Aider Coding CLI",
        default_model="claude-sonnet-5-5",
        compatible_providers=("gemini", "anthropic", "openai", "deepseek", "zhipu", "xai", "ollama"),
        docs_url="https://aider.chat/docs/",
        env_var_name="OPENAI_API_KEY",
        requires_api_key=True,
        auth_mode="api_key",
        model_flag="--model",
    ),
)


def register_builtin_cli_adapters(adapters: dict[str, WorkerAdapter]) -> list[str]:
    """Register built-in CLI adapters for any tool not already registered.

    Custom manifests loaded beforehand take precedence and are never overwritten.
    Returns the list of newly registered adapter names.
    """
    added: list[str] = []
    for manifest in BUILTIN_CLI_MANIFESTS:
        if manifest.name not in adapters:
            adapters[manifest.name] = GenericCliAdapter(manifest)
            added.append(manifest.name)
    return added
