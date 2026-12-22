"""OpenAI Codex CLI LLM provider adapter (ChatGPT Pro session quota, zero API key)."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import subprocess  # nosec B404
import tempfile
import threading
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Final, Literal

from app.core.errors import ExecError
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, build_env, safe_run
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
    "DEFAULT_CODEX_HEALTH_TIMEOUT_S",
    "DEFAULT_CODEX_TIMEOUT_S",
    "INTERNAL_AUDIT_ENV",
    "CodexCliProvider",
    "build_codex_command",
    "read_codex_configured_model",
    "resolve_codex_binary",
]

DEFAULT_CODEX_TIMEOUT_S: Final[float] = 300.0
DEFAULT_CODEX_HEALTH_TIMEOUT_S: Final[float] = 10.0
INTERNAL_AUDIT_ENV: Final[dict[str, str]] = {"GLADRON_INTERNAL_AUDIT": "1"}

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

_CODEX_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_EFFORT_RE = re.compile(r"[a-z][a-z0-9_]{0,19}")
_LOGIN_TTL_S = 15.0
_MODELS_TTL_S = 300.0
_STDIN_PROMPT_THRESHOLD_CHARS: Final[int] = 4_000
_STRICT_SCHEMA_STRIP_KEYS: Final[frozenset[str]] = frozenset(
    {"maxItems", "minItems", "minimum", "maximum", "default"}
)


def _normalize_codex_strict_schema(node: object) -> object:
    """Ensure JSON schema satisfies OpenAI/Codex strict structured-output requirements."""
    if isinstance(node, list):
        return [_normalize_codex_strict_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, object] = {}
    for key, val in node.items():
        if key in _STRICT_SCHEMA_STRIP_KEYS:
            continue
        out[str(key)] = _normalize_codex_strict_schema(val)
    if out.get("type") == "object" or "properties" in out:
        out["additionalProperties"] = False
        props = out.get("properties")
        if isinstance(props, dict):
            out["required"] = list(props.keys())
    return out


def _extract_codex_error_detail(stdout: str, stderr: str) -> str:
    """Extract concise API/CLI failure reason from Codex JSONL stdout or stderr."""
    for raw_line in reversed(stdout.splitlines()):
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj: object = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        msg = ""
        if obj.get("type") == "turn.failed" and isinstance(obj.get("error"), dict):
            msg = str(obj["error"].get("message") or "")
        elif obj.get("type") == "error":
            msg = str(obj.get("message") or "")
        if msg:
            # Unwrap nested JSON error envelope if present.
            if msg.lstrip().startswith("{"):
                try:
                    inner: object = json.loads(msg)
                    if isinstance(inner, dict) and isinstance(inner.get("error"), dict):
                        inner_msg = inner["error"].get("message")
                        if isinstance(inner_msg, str) and inner_msg.strip():
                            return inner_msg.strip()[:260]
                except ValueError:
                    return msg.strip()[:260]
            return msg.strip()[:260]
    for raw_line in reversed(stderr.splitlines()):
        cleaned = raw_line.strip()
        if cleaned and not cleaned.startswith(("-", "Reading additional input", "WARNING:")):
            return cleaned[:260]
    return ""


def _codex_home_dir() -> Path:
    """Return the Codex CLI config directory (`CODEX_HOME` or `~/.codex`)."""
    raw = os.environ.get("CODEX_HOME", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".codex"


def resolve_codex_binary(configured: str = "codex") -> str | None:
    """Resolve Codex without launching a Windows command script."""
    candidate = configured.strip() or "codex"
    direct = shutil.which(candidate)
    path = Path(direct or candidate)
    if os.name != "nt":
        return str(path) if direct or path.is_file() else None
    if path.suffix.lower() == ".exe" and path.is_file():
        return str(path)
    if path.suffix.lower() in (".cmd", ".bat") or candidate == "codex":
        npm_roots = [path.parent] if direct or path.is_absolute() else []
        appdata = os.environ.get("APPDATA")
        if appdata:
            npm_roots.append(Path(appdata) / "npm")
        arch = {"amd64": ("x64", "x86_64"), "arm64": ("arm64", "aarch64")}.get(
            platform.machine().lower()
        )
        if arch is not None:
            npm_arch, rust_arch = arch
            for root in npm_roots:
                package = root / "node_modules" / "@openai" / "codex"
                paths = (
                    package / "node_modules" / "@openai" / f"codex-win32-{npm_arch}",
                    root / "node_modules" / "@openai" / f"codex-win32-{npm_arch}",
                    package,
                )
                for base in paths:
                    target = base / "vendor" / f"{rust_arch}-pc-windows-msvc"
                    for bin_dir in ("bin", "codex"):
                        binary = target / bin_dir / "codex.exe"
                        if binary.is_file():
                            return str(binary)
        if candidate == "codex":
            return shutil.which("codex.exe")
    return None


def _split_model_choice(choice: str) -> tuple[str, str | None]:
    model, separator, effort = choice.partition(":")
    if not _CODEX_MODEL_RE.fullmatch(model) or (separator and not _EFFORT_RE.fullmatch(effort)):
        raise LLMBadRequest("Invalid Codex model or reasoning effort.")
    return model, effort if separator else None


def _query_codex_models(binary: str, cwd: Path) -> list[ModelInfo]:
    """Read picker-visible models and efforts from Codex's local stdio app server."""
    lines: Queue[str | None] = Queue(maxsize=32)
    deadline = time.monotonic() + DEFAULT_CODEX_HEALTH_TIMEOUT_S
    # The executable was located by resolve_codex_binary; the argument is fixed.
    try:
        process = subprocess.Popen(  # noqa: S603  # nosec B603
            [binary, "app-server"],
            cwd=cwd,
            env=build_env(_CODEX_ENV_ALLOWLIST),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise LLMProviderDown("Could not start the Codex model catalog.") from exc

    stdin = process.stdin
    stdout = process.stdout
    if stdin is None or stdout is None:
        process.kill()
        process.wait(timeout=2.0)
        raise LLMProviderDown("Could not open Codex catalog pipes.")
    stopped = threading.Event()

    def read_lines() -> None:
        try:
            while not stopped.is_set():
                line = stdout.readline(1_000_001)
                if not line or len(line) > 1_000_000:
                    lines.put(None, timeout=0.1)
                    return
                lines.put(line, timeout=0.1)
        except (OSError, Full):
            return

    def send(message: dict[str, object]) -> None:
        stdin.write(json.dumps(message) + "\n")
        stdin.flush()

    def response(request_id: int) -> dict[str, object]:
        while (remaining := deadline - time.monotonic()) > 0:
            line = lines.get(timeout=remaining)
            if line is None:
                break
            payload: object = json.loads(line)
            if isinstance(payload, dict) and payload.get("id") == request_id:
                result = payload.get("result")
                if isinstance(result, dict):
                    return {str(key): value for key, value in result.items()}
                break
        raise LLMProviderDown("Codex did not return a model catalog.")

    reader = threading.Thread(target=read_lines, daemon=True)
    reader.start()
    try:
        send({
            "id": 0,
            "method": "initialize",
            "params": {"clientInfo": {"name": "gladron_core", "version": "1"}},
        })
        response(0)
        send({"method": "initialized"})
        models: list[ModelInfo] = []
        cursor: str | None = None
        for request_id in range(1, 11):
            params: dict[str, object] = {"includeHidden": False, "limit": 50}
            if cursor is not None:
                params["cursor"] = cursor
            send({"id": request_id, "method": "model/list", "params": params})
            page = response(request_id)
            data = page.get("data")
            if not isinstance(data, list):
                raise LLMProviderDown("Codex returned an invalid model catalog.")
            models.extend(_catalog_entries(data))
            next_cursor = page.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                return models
            cursor = next_cursor
        raise LLMProviderDown("Codex model catalog exceeded the supported page limit.")
    except (OSError, Empty, ValueError) as exc:
        raise LLMProviderDown("Could not read the Codex model catalog.") from exc
    finally:
        stopped.set()
        process.kill()
        process.wait(timeout=2.0)
        reader.join(timeout=0.5)
        stdin.close()
        stdout.close()


def _catalog_entries(data: list[object]) -> list[ModelInfo]:
    models: list[ModelInfo] = []
    for item in data:
        if not isinstance(item, dict) or item.get("hidden"):
            continue
        model = item.get("model")
        if not isinstance(model, str) or not _CODEX_MODEL_RE.fullmatch(model):
            continue
        supported = item.get("supportedReasoningEfforts")
        efforts = (
            [
                entry["reasoningEffort"]
                for entry in supported
                if isinstance(entry, dict)
                and isinstance(entry.get("reasoningEffort"), str)
                and _EFFORT_RE.fullmatch(entry["reasoningEffort"])
            ]
            if isinstance(supported, list)
            else []
        )
        default = item.get("defaultReasoningEffort")
        if isinstance(default, str) and default in efforts:
            efforts = [default, *(effort for effort in efforts if effort != default)]
        ids = [f"{model}:{effort}" for effort in dict.fromkeys(efforts)] or [model]
        models.extend(
            ModelInfo(
                id=model_id,
                provider="codex_cli",
                input_price_per_mtok=0.0,
                output_price_per_mtok=0.0,
                tags=["coding", "reasoning"] if efforts else ["coding"],
            )
            for model_id in ids
        )
    return models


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
    prompt: str | None = None,
    schema_path: Path | None = None,
    model: str | None = None,
    cwd: Path | None = None,
    effort: str | None = None,
    mode: Literal["readonly"] = "readonly",
) -> list[str]:
    """Build a read-only ephemeral `codex exec` command with DEVNULL stdin (`-o` output file)."""
    _ = mode
    argv: list[str] = [
        binary,
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
    ]
    if schema_path is not None:
        argv.extend(["--output-schema", str(schema_path)])
    argv.extend(["-o", str(output_file)])
    if schema_path is not None:
        argv.extend(["--disable", "hooks", "--ignore-rules"])
    if model and model.strip():
        argv.extend(["--model", model.strip()])
    if effort is not None:
        argv.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
    if cwd is not None:
        argv.extend(["-C", str(cwd)])
    argv.append("--json")
    if prompt is not None:
        argv.append(prompt)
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
            "and sign in with your ChatGPT account."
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
        raise LLMQuotaExhausted("Codex CLI subscription quota exhausted.")
    if any(tok in low for tok in ("rate limit", "too many requests", "429")):
        raise LLMRateLimited("Codex CLI is rate limited.")
    if any(
        tok in low
        for tok in ("unknown model", "model not found", "invalid model", "does not exist")
    ):
        raise LLMBadRequest("Codex CLI rejected the selected model or reasoning effort.")
    detail = _extract_codex_error_detail(stdout, stderr)
    if any(tok in low for tok in ("invalid_json_schema", "invalid_request_error", "invalid schema")):
        suffix = f" {detail}" if detail else ""
        raise LLMBadRequest(f"Codex CLI rejected request schema.{suffix}".strip())
    suffix = f" {detail}" if detail else ""
    raise LLMProviderDown(f"Codex CLI failed (exit {returncode}).{suffix}".strip())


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
        self._cache_lock = threading.Lock()
        self._login_cache: tuple[str, float, bool] | None = None
        self._model_cache: tuple[str, float, list[ModelInfo]] | None = None

    def _working_dir(self) -> Path:
        if self._default_cwd is not None and self._default_cwd.is_dir():
            return self._default_cwd
        return Path.cwd()

    def _resolve_or_raise(self) -> str:
        resolved = resolve_codex_binary(self._binary)
        if not resolved:
            raise LLMProviderDown(
                "OpenAI Codex CLI (`codex`) is not installed or not on PATH. "
                "Install it with `npm install -g @openai/codex` and sign in via `codex login`."
            )
        return resolved

    def _check_login(self, *, force: bool = False) -> bool:
        binary = resolve_codex_binary(self._binary)
        if binary is None:
            return False
        with self._cache_lock:
            cached = self._login_cache
            if not force and cached and cached[0] == binary and cached[1] > time.monotonic():
                return cached[2]
            try:
                result = safe_run(
                    [binary, "login", "status"],
                    cwd=self._working_dir(),
                    timeout_s=DEFAULT_CODEX_HEALTH_TIMEOUT_S,
                    env_allowlist=_CODEX_ENV_ALLOWLIST,
                    extra_env=INTERNAL_AUDIT_ENV,
                )
            except ExecError:
                ready = False
            else:
                status = f"{result.stdout}\n{result.stderr}".lower()
                ready = result.returncode == 0 and not result.timed_out and "using chatgpt" in status
            if not ready:
                self._model_cache = None
            self._login_cache = (binary, time.monotonic() + _LOGIN_TTL_S, ready)
            return ready

    def is_available(self) -> bool:
        """Check the CLI's own ChatGPT login, including OS credential storage."""
        return self._check_login()

    async def complete(self, req: CompletionRequest) -> CompletionResponse:
        binary = self._resolve_or_raise()
        prompt = _format_messages_for_codex(
            req.messages, json_mode=req.json_schema is not None
        )
        if not prompt:
            raise LLMBadRequest("Codex CLI completion request has empty prompt.")

        cwd = req.cwd or self._working_dir()
        timeout_s = max(10.0, float(req.timeout_s or self._timeout_s))
        choice = req.model.strip()
        model, parsed_effort = _split_model_choice(choice) if choice else (None, None)
        effort = req.effort or parsed_effort

        def _run_sync() -> tuple[str, str, str, int | None, bool, float]:
            with tempfile.TemporaryDirectory(prefix="gladron_codex_") as tmp_dir:
                tmp_root = Path(tmp_dir)
                out_file = tmp_root / "last_message.json"
                schema_path: Path | None = None
                effective_cwd = cwd
                if req.json_schema is not None:
                    schema_path = tmp_root / "schema.json"
                    strict_schema = _normalize_codex_strict_schema(req.json_schema)
                    schema_path.write_text(
                        json.dumps(strict_schema, indent=2),
                        encoding="utf-8",
                        newline="\n",
                    )
                    # Isolate structured read-only JSON audits from target-repo interactive chat
                    # hooks (e.g. 200-char Stop caps) and untrusted target AGENTS.md instructions.
                    isolated_cwd = tmp_root / "audit_cwd"
                    isolated_cwd.mkdir(parents=True, exist_ok=True)
                    effective_cwd = isolated_cwd
                use_stdin = len(prompt) > _STDIN_PROMPT_THRESHOLD_CHARS
                cmd = build_codex_command(
                    binary=binary,
                    output_file=out_file,
                    prompt="-" if use_stdin else prompt,
                    schema_path=schema_path,
                    model=model,
                    cwd=effective_cwd,
                    effort=effort,
                    mode="readonly",
                )
                result = safe_run(
                    cmd,
                    cwd=effective_cwd,
                    timeout_s=timeout_s,
                    env_allowlist=_CODEX_ENV_ALLOWLIST,
                    extra_env=INTERNAL_AUDIT_ENV,
                    stdin_text=prompt if use_stdin else None,
                )
                last_msg = ""
                if out_file.is_file():
                    try:
                        last_msg = out_file.read_text(encoding="utf-8").strip()
                    except OSError:
                        last_msg = ""
                return (
                    last_msg,
                    result.stdout,
                    result.stderr,
                    result.returncode,
                    result.timed_out,
                    result.duration_s,
                )

        try:
            text, stdout, stderr, returncode, timed_out, _duration_s = await asyncio.to_thread(
                _run_sync
            )
        except ExecError as exc:
            raise LLMProviderDown("Failed to launch Codex CLI.") from exc

        if timed_out:
            raise LLMTimeout(f"Codex CLI timed out after {timeout_s:.1f}s.")
        if returncode != 0:
            _classify_codex_failure(returncode, stdout or text, stderr)
        if not text:
            raise LLMProviderDown("Codex CLI completed without writing its output file.")

        in_tokens = max(1, len(prompt) // 4)
        out_tokens = max(1, len(text) // 4) if text else 0
        return CompletionResponse(
            text=text,
            model=choice or read_codex_configured_model() or "default",
            provider=self.name,
            usage=Usage(
                tokens_in=in_tokens,
                tokens_out=out_tokens,
            ),
            finish_reason="stop",
        )

    def _list_models(self) -> list[ModelInfo]:
        binary = self._resolve_or_raise()
        if not self._check_login():
            return []
        with self._cache_lock:
            cached = self._model_cache
            if cached and cached[0] == binary and cached[1] > time.monotonic():
                return list(cached[2])
            models = _query_codex_models(binary, self._working_dir())
            self._model_cache = (binary, time.monotonic() + _MODELS_TTL_S, models)
            return list(models)

    async def list_models(self) -> list[ModelInfo]:
        return await asyncio.to_thread(self._list_models)

    async def health_check(self) -> bool:
        return await asyncio.to_thread(self._check_login, force=True)
