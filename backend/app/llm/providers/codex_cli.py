"""OpenAI Codex CLI LLM provider adapter (ChatGPT Pro session quota, zero API key)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal

from app.core.errors import ExecError
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
    ModelInfo,
    ProviderClient,
    Usage,
)

__all__ = [
    "CODEX_DEFAULT_MODELS",
    "DEFAULT_CODEX_HEALTH_TIMEOUT_S",
    "DEFAULT_CODEX_TIMEOUT_S",
    "CodexCliProvider",
    "build_codex_command",
    "has_codex_session_auth",
    "read_codex_configured_model",
    "resolve_codex_binary",
]

DEFAULT_CODEX_TIMEOUT_S: Final[float] = 300.0
DEFAULT_CODEX_HEALTH_TIMEOUT_S: Final[float] = 10.0

_CODEX_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    *DEFAULT_ENV_ALLOWLIST,
    "HOME",
    "CODEX_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)

CODEX_DEFAULT_MODELS: Final[tuple[ModelInfo, ...]] = (
    ModelInfo(
        id="gpt-5.3-codex",
        provider="codex_cli",
        context_window=200_000,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["coding", "reasoning"],
    ),
    ModelInfo(
        id="gpt-5.2-codex",
        provider="codex_cli",
        context_window=200_000,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["coding", "reasoning"],
    ),
    ModelInfo(
        id="gpt-5.1-codex",
        provider="codex_cli",
        context_window=200_000,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["coding", "reasoning"],
    ),
    ModelInfo(
        id="gpt-5.1-codex-mini",
        provider="codex_cli",
        context_window=200_000,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["coding", "reasoning", "cheap"],
    ),
    ModelInfo(
        id="gpt-5",
        provider="codex_cli",
        context_window=200_000,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["coding", "reasoning"],
    ),
    ModelInfo(
        id="o3",
        provider="codex_cli",
        context_window=200_000,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["coding", "reasoning"],
    ),
    ModelInfo(
        id="o4-mini",
        provider="codex_cli",
        context_window=200_000,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["coding", "reasoning", "cheap"],
    ),
    ModelInfo(
        id="gpt-4.1",
        provider="codex_cli",
        context_window=1_000_000,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["coding"],
    ),
)


def _codex_home_dir() -> Path:
    """Return the Codex CLI config directory (`CODEX_HOME` or `~/.codex`)."""
    raw = os.environ.get("CODEX_HOME", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".codex"


def resolve_codex_binary(configured: str = "codex") -> str | None:
    """Locate the `codex` CLI binary on PATH or common Windows npm global locations."""
    candidate = configured.strip() or "codex"
    direct = shutil.which(candidate)
    if direct:
        return direct

    path_obj = Path(candidate)
    if path_obj.is_file():
        return str(path_obj)

    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        search_dirs: list[Path] = []
        if appdata:
            search_dirs.append(Path(appdata) / "npm")
        if localappdata:
            search_dirs.append(Path(localappdata) / "Programs" / "nodejs")
        search_dirs.append(Path.home() / ".npm-global")
        for directory in search_dirs:
            for name in ("codex.cmd", "codex.exe", "codex"):
                probe = directory / name
                if probe.is_file():
                    return str(probe)
    return None


def has_codex_session_auth(codex_home: Path | None = None) -> bool:
    """Return True if `~/.codex/auth.json` contains a non-empty OAuth/session credential."""
    auth_path = (codex_home or _codex_home_dir()) / "auth.json"
    if not auth_path.is_file():
        return False
    try:
        raw = auth_path.read_text(encoding="utf-8")
        data: object = json.loads(raw)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not data:
        return False
    tokens = data.get("tokens")
    if isinstance(tokens, dict) and any(
        isinstance(v, str) and bool(v.strip()) for v in tokens.values()
    ):
        return True
    for key in ("access_token", "id_token", "refresh_token", "OPENAI_API_KEY"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def read_codex_configured_model(codex_home: Path | None = None) -> str | None:
    """Read the user's configured default model from `~/.codex/config.toml` if present."""
    cfg_path = (codex_home or _codex_home_dir()) / "config.toml"
    if not cfg_path.is_file():
        return None
    try:
        raw = cfg_path.read_text(encoding="utf-8")
        parsed = tomllib.loads(raw)
    except (OSError, ValueError):
        return None
    model = parsed.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def build_codex_command(
    *,
    binary: str,
    output_file: Path,
    model: str | None = None,
    cwd: Path | None = None,
    mode: Literal["readonly", "full-auto"] = "readonly",
) -> list[str]:
    """Build a non-interactive `codex exec` command reading the prompt from stdin (`-`)."""
    argv: list[str] = [
        binary,
        "exec",
        "--skip-git-repo-check",
        "--output-last-message",
        str(output_file),
    ]
    if model and model.strip():
        argv.extend(["--model", model.strip()])
    if cwd is not None:
        argv.extend(["-C", str(cwd)])
    if mode == "full-auto":
        argv.append("--full-auto")
    else:
        argv.extend(["--sandbox", "read-only"])
    argv.append("-")
    return argv


def _format_messages_for_codex(
    messages: Sequence[LLMMessage],
    *,
    json_mode: bool = False,
) -> str:
    """Render structured LLM messages into a single prompt string for `codex exec`."""
    parts: list[str] = []
    for msg in messages:
        role = msg.role.strip().upper()
        content = msg.content.strip()
        if not content:
            continue
        if role == "SYSTEM":
            parts.append(f"[SYSTEM INSTRUCTIONS]\n{content}")
        elif role == "ASSISTANT":
            parts.append(f"[ASSISTANT]\n{content}")
        else:
            parts.append(content)
    if json_mode:
        parts.append(
            "[OUTPUT FORMAT]\nReturn ONLY valid JSON matching the requested schema. "
            "Do not wrap in markdown fences or add commentary."
        )
    return "\n\n".join(parts).strip()


def _classify_codex_failure(returncode: int | None, stdout: str, stderr: str) -> None:
    """Translate Codex CLI non-zero exit output into typed Gladron LLM errors."""
    combined = f"{stderr}\n{stdout}".strip()
    low = combined.lower()
    snippet = combined[:400] if combined else f"codex exited with code {returncode}"

    if any(
        tok in low
        for tok in (
            "not logged in",
            "codex login",
            "unauthorized",
            "authentication",
            "401",
            "invalid_api_key",
            "sign in",
        )
    ):
        raise LLMAuthError(
            "ChatGPT Pro Codex CLI is not authenticated. Run `codex login` in a terminal "
            f"and sign in with your ChatGPT account. ({snippet})"
        )
    if any(
        tok in low
        for tok in (
            "usage limit",
            "quota",
            "insufficient_quota",
            "limit reached",
            "upgrade to",
        )
    ):
        raise LLMQuotaExhausted(f"ChatGPT Pro Codex CLI quota exhausted: {snippet}")
    if any(tok in low for tok in ("rate limit", "too many requests", "429")):
        raise LLMRateLimited(f"ChatGPT Pro Codex CLI rate limited: {snippet}")
    if any(
        tok in low
        for tok in ("unknown model", "model not found", "invalid model", "does not exist")
    ):
        raise LLMBadRequest(f"ChatGPT Pro Codex CLI rejected model: {snippet}")
    raise LLMProviderDown(f"ChatGPT Pro Codex CLI failed (exit {returncode}): {snippet}")


class CodexCliProvider(ProviderClient):
    """OpenAI Codex CLI provider backed by ChatGPT Pro / Plus OAuth session quota."""

    name: str = "codex_cli"
    keyless: bool = True
    local: bool = False
    cli_provider: bool = True

    def __init__(
        self,
        *,
        binary: str = "codex",
        timeout_s: float = DEFAULT_CODEX_TIMEOUT_S,
        default_cwd: Path | None = None,
    ) -> None:
        self._binary = binary
        self._timeout_s = max(10.0, float(timeout_s))
        self._default_cwd = default_cwd

    def _resolve_or_raise(self) -> str:
        resolved = resolve_codex_binary(self._binary)
        if not resolved:
            raise LLMProviderDown(
                "OpenAI Codex CLI (`codex`) is not installed or not on PATH. "
                "Install it with `npm install -g @openai/codex` and sign in via `codex login`."
            )
        return resolved

    def is_available(self) -> bool:
        """Return True when the `codex` binary is installed and ChatGPT session auth exists."""
        return resolve_codex_binary(self._binary) is not None and has_codex_session_auth()

    async def complete(self, req: CompletionRequest) -> CompletionResponse:
        binary = self._resolve_or_raise()
        prompt = _format_messages_for_codex(
            req.messages, json_mode=req.json_schema is not None
        )
        if not prompt:
            raise LLMBadRequest("Codex CLI completion request has empty prompt.")

        cwd = self._default_cwd if self._default_cwd and self._default_cwd.is_dir() else Path.cwd()
        timeout_s = max(10.0, float(req.timeout_s or self._timeout_s))
        model_id = req.model.strip() if req.model and req.model.strip() else "gpt-5.3-codex"

        def _run_sync() -> tuple[str, str, int | None, bool, float]:
            with tempfile.TemporaryDirectory(prefix="gladron_codex_") as tmp_dir:
                out_file = Path(tmp_dir) / "last_message.txt"
                cmd = build_codex_command(
                    binary=binary,
                    output_file=out_file,
                    model=model_id,
                    cwd=cwd,
                    mode="readonly",
                )
                result = safe_run(
                    cmd,
                    cwd=cwd,
                    timeout_s=timeout_s,
                    env_allowlist=_CODEX_ENV_ALLOWLIST,
                    stdin_text=prompt,
                )
                last_msg = ""
                if out_file.is_file():
                    try:
                        last_msg = out_file.read_text(encoding="utf-8").strip()
                    except OSError:
                        last_msg = ""
                text = last_msg or result.stdout.strip()
                return (text, result.stderr, result.returncode, result.timed_out, result.duration_s)

        try:
            text, stderr, returncode, timed_out, _duration_s = await asyncio.to_thread(_run_sync)
        except ExecError as exc:
            raise LLMProviderDown(f"Failed to launch Codex CLI: {exc}") from exc

        if timed_out:
            raise LLMTimeout(f"Codex CLI timed out after {timeout_s:.1f}s.")
        if returncode != 0:
            _classify_codex_failure(returncode, text, stderr)

        in_tokens = max(1, len(prompt) // 4)
        out_tokens = max(1, len(text) // 4) if text else 0
        return CompletionResponse(
            text=text,
            model=model_id,
            provider=self.name,
            usage=Usage(
                tokens_in=in_tokens,
                tokens_out=out_tokens,
            ),
            finish_reason="stop",
        )

    async def list_models(self) -> list[ModelInfo]:
        models: list[ModelInfo] = list(CODEX_DEFAULT_MODELS)
        configured = read_codex_configured_model()
        if configured and not any(m.id == configured for m in models):
            models.insert(
                0,
                ModelInfo(
                    id=configured,
                    provider=self.name,
                    context_window=200_000,
                    input_price_per_mtok=0.0,
                    output_price_per_mtok=0.0,
                    tags=["coding", "reasoning"],
                ),
            )
        return models

    async def health_check(self) -> bool:
        binary = resolve_codex_binary(self._binary)
        if not binary:
            return False
        cwd = self._default_cwd if self._default_cwd and self._default_cwd.is_dir() else Path.cwd()
        try:
            res = await asyncio.to_thread(
                safe_run,
                [binary, "--version"],
                cwd=cwd,
                timeout_s=DEFAULT_CODEX_HEALTH_TIMEOUT_S,
                env_allowlist=_CODEX_ENV_ALLOWLIST,
            )
        except ExecError:
            return False
        return not (res.timed_out or res.returncode != 0)
