"""Safe read-only CLI subscription backends (`codex exec` and `claude -p`).

All subprocess invocations inject `GLADRON_INTERNAL_AUDIT=1` so Gladron hooks
short-circuit immediately without recursing or polluting session memory files.
Third-party OAuth tokens are never read, extracted, or replayed.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from app.core.errors import ExecError
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run
from app.llm.providers.codex_cli import (
    DEFAULT_CODEX_HEALTH_TIMEOUT_S,
    DEFAULT_CODEX_TIMEOUT_S,
    INTERNAL_AUDIT_ENV,
    CodexCliProvider,
    build_codex_command,
    resolve_codex_binary,
)
from app.llm.registry import seed_models_for_provider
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
    "CLAUDE_DISALLOWED_TOOLS",
    "DEFAULT_CLAUDE_HEALTH_TIMEOUT_S",
    "DEFAULT_CLAUDE_MODELS",
    "DEFAULT_CLAUDE_TIMEOUT_S",
    "DEFAULT_CODEX_HEALTH_TIMEOUT_S",
    "DEFAULT_CODEX_TIMEOUT_S",
    "INTERNAL_AUDIT_ENV",
    "ClaudeCliProvider",
    "CodexCliProvider",
    "build_claude_print_command",
    "build_codex_command",
    "build_codex_exec_command",
    "parse_claude_json_output",
    "resolve_claude_binary",
    "resolve_codex_binary",
]

CLAUDE_DISALLOWED_TOOLS: Final[str] = "Edit,Write,MultiEdit,NotebookEdit,Bash,PowerShell"
DEFAULT_CLAUDE_TIMEOUT_S: Final[float] = 300.0
DEFAULT_CLAUDE_HEALTH_TIMEOUT_S: Final[float] = 10.0
DEFAULT_CLAUDE_MODELS: Final[tuple[str, ...]] = tuple(
    m.id for m in seed_models_for_provider("claude_cli")
)

_CLAUDE_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    *DEFAULT_ENV_ALLOWLIST,
    "HOME",
    "CLAUDE_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)
_LOGIN_TTL_S: Final[float] = 15.0


def build_codex_exec_command(
    *,
    binary: str,
    prompt: str,
    output_file: Path,
    schema_path: Path | None = None,
    model: str | None = None,
    cwd: Path | None = None,
    effort: str | None = None,
) -> list[str]:
    """Build a read-only ephemeral `codex exec` command matching the Gladron v2 contract."""
    return build_codex_command(
        binary=binary,
        output_file=output_file,
        prompt=prompt,
        schema_path=schema_path,
        model=model,
        cwd=cwd,
        effort=effort,
        mode="readonly",
    )


def resolve_claude_binary(configured: str = "claude") -> str | None:
    """Locate the native `claude` CLI executable without spawning a shell."""
    candidate = configured.strip() or "claude"
    direct = shutil.which(candidate)
    if direct:
        return direct
    path = Path(candidate)
    if path.is_file():
        return str(path)
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        user_home = os.environ.get("USERPROFILE", "")
        appdata = os.environ.get("APPDATA", "")
        candidates = [
            Path(local_app) / "Programs" / "claude" / "claude.exe" if local_app else None,
            Path(user_home) / ".local" / "bin" / "claude.exe" if user_home else None,
            Path(appdata) / "npm" / "claude.cmd" if appdata else None,
        ]
        for cand in candidates:
            if cand is not None and cand.is_file():
                return str(cand)
    return None


def build_claude_print_command(
    *,
    binary: str,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
) -> list[str]:
    """Build a read-only non-interactive `claude -p` command with mutating tools disabled."""
    argv: list[str] = [
        binary,
        "-p",
        "--permission-mode",
        "plan",
        "--disallowedTools",
        CLAUDE_DISALLOWED_TOOLS,
        "--output-format",
        "json",
    ]
    if model and model.strip():
        argv.extend(["--model", model.strip()])
    if effort and effort.strip():
        argv.extend(["--effort", effort.strip()])
    argv.append(prompt)
    return argv


def _format_messages_for_claude(
    messages: Sequence[LLMMessage],
    *,
    json_schema: Mapping[str, object] | None = None,
) -> str:
    """Render LLM messages into a single read-only audit prompt string for `claude -p`."""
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
    if json_schema is not None:
        schema_str = json.dumps(dict(json_schema), ensure_ascii=False)
        parts.append(
            "[OUTPUT FORMAT]\nReturn ONLY valid JSON matching this schema:\n"
            f"{schema_str}\nDo not wrap in markdown fences or add commentary."
        )
    return "\n\n".join(parts).strip()


def _classify_claude_error_text(text: str) -> None:
    low = text.lower()
    if any(tok in low for tok in ("not logged in", "unauthorized", "401", "auth", "sign in")):
        raise LLMAuthError(
            "Claude Code CLI is not authenticated. Run `claude login` in a terminal."
        )
    if any(tok in low for tok in ("quota", "usage limit", "limit reached", "overloaded")):
        raise LLMQuotaExhausted("Claude Code CLI subscription quota exhausted.")
    if any(tok in low for tok in ("rate limit", "too many requests", "429")):
        raise LLMRateLimited("Claude Code CLI is rate limited.")
    if any(tok in low for tok in ("unknown model", "invalid model", "model not found")):
        raise LLMBadRequest("Claude Code CLI rejected the selected model.")


def parse_claude_json_output(raw_stdout: str) -> str:
    """Parse `claude -p --output-format json` stdout, checking `is_error` before `result`."""
    cleaned = raw_stdout.strip()
    if not cleaned:
        raise LLMProviderDown("Claude Code CLI returned empty output.")
    try:
        payload: object = json.loads(cleaned)
    except ValueError as exc:
        raise LLMProviderDown("Claude Code CLI returned malformed JSON output.") from exc
    if not isinstance(payload, dict):
        raise LLMProviderDown("Claude Code CLI JSON payload must be an object.")

    if bool(payload.get("is_error")):
        err_detail = str(payload.get("result") or payload.get("error") or "unknown error").strip()
        _classify_claude_error_text(err_detail)
        raise LLMProviderDown(f"Claude Code CLI reported error: {err_detail[:300]}")

    result = payload.get("result")
    if not isinstance(result, str) or not result.strip():
        raise LLMProviderDown("Claude Code CLI JSON payload missing non-empty 'result'.")
    return result.strip()


class ClaudeCliProvider(ProviderClient):
    """Anthropic Claude Code CLI provider operating strictly in read-only plan mode."""

    name: str = "claude_cli"
    keyless: bool = True
    local: bool = False
    cli_provider: bool = True

    def __init__(
        self,
        *,
        binary: str = "claude",
        timeout_s: float = DEFAULT_CLAUDE_TIMEOUT_S,
        default_cwd: Path | None = None,
    ) -> None:
        self._binary = binary
        self._timeout_s = max(10.0, float(timeout_s))
        self._default_cwd = default_cwd
        self._cache_lock = threading.Lock()
        self._avail_cache: tuple[str, float, bool] | None = None

    def _working_dir(self) -> Path:
        if self._default_cwd is not None and self._default_cwd.is_dir():
            return self._default_cwd
        return Path.cwd()

    def _resolve_or_raise(self) -> str:
        resolved = resolve_claude_binary(self._binary)
        if not resolved:
            raise LLMProviderDown(
                "Claude Code CLI (`claude`) is not installed or not on PATH."
            )
        return resolved

    def is_available(self) -> bool:
        """Return True when the local `claude` executable is discoverable and responds to --version."""
        binary = resolve_claude_binary(self._binary)
        if binary is None:
            return False
        with self._cache_lock:
            cached = self._avail_cache
            if cached and cached[0] == binary and cached[1] > time.monotonic():
                return cached[2]
            try:
                res = safe_run(
                    [binary, "--version"],
                    cwd=self._working_dir(),
                    timeout_s=DEFAULT_CLAUDE_HEALTH_TIMEOUT_S,
                    env_allowlist=_CLAUDE_ENV_ALLOWLIST,
                    extra_env=INTERNAL_AUDIT_ENV,
                    stdin_text=None,
                )
            except ExecError:
                ready = False
            else:
                ready = res.returncode == 0 and not res.timed_out
            self._avail_cache = (binary, time.monotonic() + _LOGIN_TTL_S, ready)
            return ready

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        binary = self._resolve_or_raise()
        prompt = _format_messages_for_claude(request.messages, json_schema=request.json_schema)
        if not prompt:
            raise LLMBadRequest("Claude Code CLI completion request has empty prompt.")

        cwd = request.cwd or self._working_dir()
        timeout_s = max(10.0, float(request.timeout_s or self._timeout_s))
        model = request.model.strip() or None
        cmd = build_claude_print_command(
            binary=binary,
            prompt=prompt,
            model=model,
            effort=request.effort,
        )

        try:
            res = await asyncio.to_thread(
                safe_run,
                cmd,
                cwd=cwd,
                timeout_s=timeout_s,
                env_allowlist=_CLAUDE_ENV_ALLOWLIST,
                extra_env=INTERNAL_AUDIT_ENV,
                stdin_text=None,
            )
        except ExecError as exc:
            raise LLMProviderDown("Failed to launch Claude Code CLI.") from exc

        if res.timed_out:
            raise LLMTimeout(f"Claude Code CLI timed out after {timeout_s:.1f}s.")
        if res.returncode != 0:
            combined = f"{res.stderr}\n{res.stdout}".strip()
            _classify_claude_error_text(combined)
            raise LLMProviderDown(f"Claude Code CLI failed (exit {res.returncode}).")

        text = parse_claude_json_output(res.stdout)
        in_tokens = max(1, len(prompt) // 4)
        out_tokens = max(1, len(text) // 4)
        return CompletionResponse(
            text=text,
            model=model or (DEFAULT_CLAUDE_MODELS[0] if DEFAULT_CLAUDE_MODELS else ""),
            provider=self.name,
            usage=Usage(tokens_in=in_tokens, tokens_out=out_tokens),
            finish_reason="stop",
        )

    async def list_models(self) -> list[ModelInfo]:
        return list(seed_models_for_provider(self.name))

    async def health_check(self) -> bool:
        return await asyncio.to_thread(self.is_available)
