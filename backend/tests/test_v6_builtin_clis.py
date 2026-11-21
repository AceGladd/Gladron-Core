"""Tests for built-in multi-CLI worker adapters and Antigravity cache token parsing (V6 Sub-Task 1B)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest

from app.core.safe_exec import ExecResult
from app.core.types import ProbeResult
from app.llm.providers.antigravity_cli import AntigravityCliProvider
from app.llm.types import CompletionRequest, LLMMessage
from app.workers.base import DispatchHandle, TaskPackage, WorkerAdapter, WorkerPoll, WorkerState
from app.workers.builtin_clis import BUILTIN_CLI_MANIFESTS, register_builtin_cli_adapters
from app.workers.generic_cli import GenericCliAdapter, parse_manifest_mapping
from app.workers.process import ManagedProcess
from app.workers.registry import AdapterRegistry


class _FakeManagedProcess:
    last_argv: ClassVar[list[str]] = []

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env_allowlist: tuple[str, ...],
        stdin_text: str | None = None,
    ) -> None:
        _FakeManagedProcess.last_argv = list(argv)
        self._argv = list(argv)
        self._cwd = cwd
        self._stdin = stdin_text
        self._running = False

    def start(self) -> int:
        return 4242

    @property
    def is_running(self) -> bool:
        return self._running

    def poll(self) -> int | None:
        return 0

    def stdout_tail(self) -> str:
        return "done"

    def stderr_tail(self) -> str:
        return ""

    def close(self) -> None:
        self._running = False


class _ProbeOkAdapter(WorkerAdapter):
    def __init__(self, name: str, ok: bool = True) -> None:
        self.name = name
        self._ok = ok

    def probe(self) -> ProbeResult:
        return ProbeResult(name=self.name, ok=self._ok, detail="ok" if self._ok else "missing")

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        raise AssertionError("not invoked in select test")

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="ok",
            exit_code=0,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        return None


def test_builtin_cli_manifests_are_complete_and_valid() -> None:
    names = {m.name for m in BUILTIN_CLI_MANIFESTS}
    assert names == {"claude_code", "gemini_cli", "codex", "opencode", "aider"}
    for manifest in BUILTIN_CLI_MANIFESTS:
        parsed = parse_manifest_mapping(
            {
                "name": manifest.name,
                "command": list(manifest.command),
                "prompt_via": manifest.prompt_via,
                "cwd_mode": manifest.cwd_mode,
                "quota_patterns": list(manifest.quota_patterns),
                "auth_patterns": list(manifest.auth_patterns),
                "version_args": list(manifest.version_args),
                "timeout_s": manifest.timeout_s,
                "model_flag": manifest.model_flag,
            }
        )
        assert parsed.name == manifest.name
        assert parsed.model_flag == manifest.model_flag


def test_register_builtin_cli_adapters_respects_custom_overrides() -> None:
    custom = _ProbeOkAdapter("gemini_cli", ok=True)
    adapters: dict[str, WorkerAdapter] = {"gemini_cli": custom}
    added = register_builtin_cli_adapters(adapters)
    assert "gemini_cli" not in added
    assert adapters["gemini_cli"] is custom
    assert {"claude_code", "codex", "opencode", "aider"}.issubset(set(adapters.keys()))


@pytest.mark.asyncio
async def test_generic_cli_adapter_appends_model_flag_and_substitutes_prompt(tmp_path: Path) -> None:
    manifest = next(m for m in BUILTIN_CLI_MANIFESTS if m.name == "claude_code")
    runner_factory = cast(Callable[..., ManagedProcess], _FakeManagedProcess)
    adapter = GenericCliAdapter(manifest, runner_factory=runner_factory)
    prompt_path = tmp_path / ".gladron" / "tasks" / "mod-1.md"
    task = TaskPackage(
        task_id="t1",
        project_id="a" * 32,
        module_id="m1",
        module_order=1,
        attempt=1,
        prompt_text="Fix login bug",
        prompt_path=prompt_path,
        handoff_path=tmp_path / ".gladron" / "handoff" / "mod-1.json",
        cwd=tmp_path,
        branch="gladron/mod-1",
        timeout_s=120.0,
        context_sha256="abc123",
        tool_id="claude_code",
        model="claude-sonnet-4-5",
    )
    handle = await adapter.dispatch(task)
    assert handle.adapter == "claude_code"
    assert "--model" in _FakeManagedProcess.last_argv
    model_idx = _FakeManagedProcess.last_argv.index("--model")
    assert _FakeManagedProcess.last_argv[model_idx + 1] == "claude-sonnet-4-5"
    assert any("mod-1.md" in arg for arg in _FakeManagedProcess.last_argv)


@pytest.mark.asyncio
async def test_adapter_registry_selects_preferred_builtin_cli() -> None:
    adapters: dict[str, WorkerAdapter] = {
        "agy_headless": _ProbeOkAdapter("agy_headless", ok=True),
        "gemini_cli": _ProbeOkAdapter("gemini_cli", ok=True),
        "claude_code": _ProbeOkAdapter("claude_code", ok=True),
    }
    registry = AdapterRegistry(
        adapters=adapters,
        priority=["agy_headless", "gemini_cli", "claude_code"],
        aliases={"antigravity": "agy_headless"},
    )
    chosen_gemini = await registry.select(preferred="gemini_cli")
    assert chosen_gemini.name == "gemini_cli"

    chosen_claude = await registry.select(preferred="claude_code")
    assert chosen_claude.name == "claude_code"

    chosen_alias = await registry.select(preferred="antigravity")
    assert chosen_alias.name == "agy_headless"


@pytest.mark.asyncio
async def test_antigravity_cli_provider_parses_cache_token_usage() -> None:
    payload: dict[str, Any] = {
        "status": "SUCCESS",
        "response": "All checks passed.",
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 350,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 150,
        },
        "conversation_id": "conv_cache_01",
    }

    def _fake_runner(argv: list[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        return ExecResult(
            args=tuple(argv),
            returncode=0,
            stdout=json.dumps(payload),
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        )

    provider = AntigravityCliProvider(binary_path="agy", runner=_fake_runner)
    resp = await provider.complete(
        CompletionRequest(
            model="gemini-4-neon-medium",
            messages=[LLMMessage(role="user", content="Hello")],
        )
    )
    assert resp.usage.tokens_in == 1200
    assert resp.usage.tokens_out == 350
    assert resp.usage.tokens_cache_read == 900
    assert resp.usage.tokens_cache_write == 150
    assert resp.usage.cache_hit_ratio > 0.35
