"""Unit tests for Gladron v2 Dec 2026 model catalog, router guards, and read-only CLI backends."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.safe_exec import ExecResult
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory
from app.llm.cli_backends import (
    CLAUDE_DISALLOWED_TOOLS,
    INTERNAL_AUDIT_ENV,
    ClaudeCliProvider,
    CodexCliProvider,
    build_claude_print_command,
    build_codex_exec_command,
    parse_claude_json_output,
)
from app.llm.providers.gemini import GeminiProvider
from app.llm.providers.openai_compat import OpenAICompatProvider
from app.llm.registry import (
    DEFAULT_OVERRIDES_PATH,
    ModelRegistry,
    _parse_overrides_file,
    discover_ollama_tags,
    discover_provider_models,
    inspect_ollama_ps,
)
from app.llm.router import LLMRouter, Route, RouterSettings
from app.llm.types import (
    BudgetExceeded,
    CompletionRequest,
    CompletionResponse,
    LLMMessage,
    LLMProviderDown,
    ModelInfo,
    ProviderClient,
    Usage,
)


def _setup_router_db(tmp_path: Path) -> tuple[sessionmaker[Session], str]:
    engine = make_engine(tmp_path / "router.sqlite3")
    Base.metadata.create_all(engine)
    sf = make_session_factory(engine)
    pid = "a" * 32
    with sf() as session:
        session.add(
            Project(id=pid, name="RouterTest", target_repo_path=str(tmp_path), base_branch="main")
        )
        session.commit()
    return sf, pid


class _CapturingProvider(ProviderClient):
    def __init__(self, name: str, models: list[ModelInfo]) -> None:
        self.name = name
        self._models = models
        self.requests: list[CompletionRequest] = []

    async def list_models(self) -> list[ModelInfo]:
        return list(self._models)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        return CompletionResponse(
            text="ok",
            usage=Usage(tokens_in=10, tokens_out=5),
            model=request.model,
            provider=self.name,
        )


def test_models_toml_dec_2026_catalog_and_tos_boundaries() -> None:
    models, _defaults, _meta = _parse_overrides_file(DEFAULT_OVERRIDES_PATH)
    by_key = {(m.provider, m.id): m for m in models}

    # Retired models and prohibited personal OAuth wrapper must be absent
    all_ids = {m.id for m in models}
    all_providers = {m.provider for m in models}
    assert "antigravity_cli" not in all_providers
    for retired in (
        "gpt-4o",
        "gpt-4.1",
        "o3",
        "o4-mini",
        "gemini-2.0-flash",
        "gemini-2.5-pro",
        "deepseek-chat",
        "deepseek-reasoner",
        "gpt-5-codex",
    ):
        assert retired not in all_ids

    # Anthropic Dec 2026
    fable = by_key[("anthropic", "claude-fable-5-2")]
    assert fable.cache_read_price_per_mtok == 0.20
    assert fable.retention_warning is not None and "30d" in fable.retention_warning
    assert by_key[("anthropic", "claude-opus-5-5")].zdr_supported is True
    assert by_key[("anthropic", "claude-sonnet-5-5")].zdr_supported is True
    haiku = by_key[("anthropic", "claude-haiku-5-5")]
    assert haiku.price_cliff_tokens == 100_000
    assert haiku.price_cliff_multiplier == 5.0

    # OpenAI Dec 2026
    astra = by_key[("openai", "gpt-6.3-astra")]
    assert astra.price_cliff_tokens == 272_000
    assert astra.price_cliff_multiplier == 2.0
    assert by_key[("openai", "gpt-6.2-sol")].price_cliff_tokens == 272_000
    assert by_key[("openai", "gpt-6.1-terra")].cache_read_price_per_mtok == 0.05
    assert ("openai", "gpt-6-luna") in by_key

    # Google API-key-only Dec 2026
    for gid in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen", "gemini-3.5-flash-lite"):
        assert by_key[("gemini", gid)].strip_sampling_params is True

    # Ollama num_ctx >= 65536
    for oid in ("qwen3.8:27b", "devstral-small-2:24b", "qwen3.6:35b-a3b", "gpt-oss:20b", "gemma4:12b"):
        assert by_key[("ollama", oid)].default_num_ctx == 65_536

    # Open-weight API
    for key in (
        ("deepseek", "deepseek-v4-pro"),
        ("deepseek", "deepseek-v4-flash"),
        ("zhipu", "glm-5.3-flash"),
    ):
        assert key in by_key

    # Safe CLI subscription slots with effort tiers
    assert by_key[("codex_cli", "gpt-6.3-astra")].effort_tiers == ["low", "medium", "high", "xhigh"]
    assert by_key[("claude_cli", "claude-opus-5-5")].effort_tiers == ["low", "medium", "high", "xhigh"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_id",
    ["gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen", "gemini-3.5-flash-lite"],
)
async def test_gemini_and_router_strip_sampling_params(tmp_path: Path, model_id: str) -> None:
    captured_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
            },
        )

    gem = GeminiProvider(key_getter=lambda: "fake-key", transport=httpx.MockTransport(_handler))
    sf, pid = _setup_router_db(tmp_path)
    reg = ModelRegistry(cache_path=tmp_path / "c.json", providers={"gemini": gem})
    router = LLMRouter(
        providers={"gemini": gem},
        registry=reg,
        session_factory=sf,
        routes_for=lambda _p: {"audit": Route(provider="gemini", model=model_id)},
        settings_for=lambda _p: RouterSettings(
            daily_budget_usd=None, local_only=False, worker_family=None
        ),
    )
    await router.complete(
        pid,
        "audit",
        [LLMMessage(role="user", content="check")],
        temperature=0.7,
        top_p=0.9,
    )
    assert len(captured_payloads) == 1
    gen_cfg = captured_payloads[0].get("generationConfig", {})
    assert "temperature" not in gen_cfg
    assert "topP" not in gen_cfg


@pytest.mark.asyncio
async def test_ollama_injects_num_ctx_65536_and_discovery_helpers(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "qwen3.8:27b"}, {"name": "gemma4:12b"}]})
        if request.url.path.endswith("/api/ps"):
            return httpx.Response(200, json={"models": [{"name": "qwen3.8:27b", "size_vram": 18000}]})
        if request.url.path.endswith("/v1/models"):
            return httpx.Response(200, json={"data": [{"id": "gpt-6.3-astra"}, {"id": "gpt-6.2-sol"}]})
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3},
            },
        )

    transport = httpx.MockTransport(_handler)
    assert await discover_ollama_tags(transport=transport) == ["gemma4:12b", "qwen3.8:27b"]
    ps = await inspect_ollama_ps(transport=transport)
    assert ps and ps[0]["name"] == "qwen3.8:27b"
    assert await discover_provider_models("openai", api_key="k", transport=transport) == [
        "gpt-6.2-sol",
        "gpt-6.3-astra",
    ]

    ollama = OpenAICompatProvider(
        name="ollama",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: None,
        keyless=True,
        transport=transport,
    )
    sf, pid = _setup_router_db(tmp_path)
    reg = ModelRegistry(cache_path=tmp_path / "c.json", providers={"ollama": ollama})
    router = LLMRouter(
        providers={"ollama": ollama},
        registry=reg,
        session_factory=sf,
        routes_for=lambda _p: {"audit": Route(provider="ollama", model="qwen3.8:27b")},
        settings_for=lambda _p: RouterSettings(
            daily_budget_usd=None, local_only=False, worker_family=None
        ),
    )
    await router.complete(
        pid,
        "audit",
        [LLMMessage(role="user", content="check")],
        num_ctx=4096,
    )
    assert captured[0]["options"]["num_ctx"] >= 65_536


@pytest.mark.asyncio
async def test_price_cliff_budget_guard_and_explicit_override(tmp_path: Path) -> None:
    haiku = ModelInfo(
        id="claude-haiku-5-5",
        provider="anthropic",
        context_window=1_000_000,
        input_price_per_mtok=0.10,
        output_price_per_mtok=0.50,
        price_cliff_tokens=100_000,
        price_cliff_multiplier=5.0,
    )
    astra = ModelInfo(
        id="gpt-6.3-astra",
        provider="openai",
        context_window=1_050_000,
        input_price_per_mtok=8.0,
        output_price_per_mtok=40.0,
        price_cliff_tokens=272_000,
        price_cliff_multiplier=2.0,
    )
    ant = _CapturingProvider("anthropic", [haiku])
    oai = _CapturingProvider("openai", [astra])
    sf, pid = _setup_router_db(tmp_path)
    reg = ModelRegistry(cache_path=tmp_path / "c.json", providers={"anthropic": ant, "openai": oai})
    router = LLMRouter(
        providers={"anthropic": ant, "openai": oai},
        registry=reg,
        session_factory=sf,
        routes_for=lambda _p: {"audit": Route(provider="anthropic", model="claude-haiku-5-5")},
        settings_for=lambda _p: RouterSettings(
            daily_budget_usd=None, local_only=False, worker_family=None
        ),
    )

    # Under 100K succeeds
    await router.complete(pid, "audit", [LLMMessage(role="user", content="x" * 1000)])
    assert len(ant.requests) == 1

    # >100K Haiku blocked with flat-rate recommendations
    with pytest.raises(BudgetExceeded) as exc_h:
        await router.complete(pid, "audit", [LLMMessage(role="user", content="x" * 440_000)])
    msg_h = str(exc_h.value)
    assert "gemini-4-neon" in msg_h
    assert "gemini-4-hydrogen" in msg_h
    assert "claude-opus-5-5" in msg_h

    # Explicit override bypasses guard
    await router.complete(
        pid,
        "audit",
        [LLMMessage(role="user", content="x" * 440_000)],
        allow_price_cliff=True,
    )
    assert len(ant.requests) == 2

    # >272K Astra blocked
    router_oai = LLMRouter(
        providers={"openai": oai},
        registry=reg,
        session_factory=sf,
        routes_for=lambda _p: {"audit": Route(provider="openai", model="gpt-6.3-astra")},
        settings_for=lambda _p: RouterSettings(
            daily_budget_usd=None, local_only=False, worker_family=None
        ),
    )
    with pytest.raises(BudgetExceeded) as exc_a:
        await router_oai.complete(pid, "audit", [LLMMessage(role="user", content="x" * 1_120_000)])
    assert "272,000" in str(exc_a.value)


@pytest.mark.asyncio
async def test_codex_and_claude_readonly_cli_backends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.llm.cli_backends as cli_backends_mod
    import app.llm.providers.codex_cli as codex_mod

    out_file = tmp_path / "codex_out.json"
    schema_file = tmp_path / "schema.json"
    codex_argv = build_codex_exec_command(
        binary="codex",
        prompt="audit repo",
        output_file=out_file,
        schema_path=schema_file,
        model="gpt-6.3-astra",
    )
    for flag in ("--ephemeral", "--sandbox", "read-only", "--output-schema", "-o", "--json"):
        assert flag in codex_argv
    assert "--full-auto" not in codex_argv
    assert "workspace-write" not in codex_argv

    claude_argv = build_claude_print_command(
        binary="claude",
        prompt="audit repo",
        model="claude-opus-5-5",
        effort="high",
    )
    assert "-p" in claude_argv
    assert "--permission-mode" in claude_argv and "plan" in claude_argv
    assert "--disallowedTools" in claude_argv and CLAUDE_DISALLOWED_TOOLS in claude_argv
    assert "--output-format" in claude_argv and "json" in claude_argv

    # parse_claude_json_output checks is_error before result
    with pytest.raises(LLMProviderDown, match="boom"):
        parse_claude_json_output(json.dumps({"is_error": True, "result": "boom"}))
    assert parse_claude_json_output(json.dumps({"is_error": False, "result": "clean"})) == "clean"

    codex_calls: list[dict[str, Any]] = []

    def _codex_runner(
        argv: list[str],
        *,
        cwd: Path,
        timeout_s: float,
        stdin_text: str | None = None,
        extra_env: dict[str, str] | None = None,
        **_: Any,
    ) -> ExecResult:
        codex_calls.append({"argv": argv, "stdin_text": stdin_text, "extra_env": extra_env})
        out_idx = argv.index("-o") + 1
        Path(argv[out_idx]).write_text('{"verdict":"ok"}', encoding="utf-8")
        return ExecResult(
            args=tuple(argv),
            returncode=0,
            stdout='{"stdout":"ignored"}',
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        )

    monkeypatch.setattr(codex_mod, "resolve_codex_binary", lambda _b="codex": "codex")
    monkeypatch.setattr(codex_mod, "safe_run", _codex_runner)
    codex_prov = CodexCliProvider(binary="codex")
    c_resp = await codex_prov.complete(
        CompletionRequest(model="gpt-6.3-astra", messages=[LLMMessage(role="user", content="audit")])
    )
    assert c_resp.text == '{"verdict":"ok"}'
    assert codex_calls[0]["stdin_text"] is None
    assert codex_calls[0]["extra_env"] == INTERNAL_AUDIT_ENV

    claude_calls: list[dict[str, Any]] = []

    def _claude_runner(
        argv: list[str],
        *,
        cwd: Path,
        timeout_s: float,
        stdin_text: str | None = None,
        extra_env: dict[str, str] | None = None,
        **_: Any,
    ) -> ExecResult:
        claude_calls.append({"argv": argv, "stdin_text": stdin_text, "extra_env": extra_env})
        return ExecResult(
            args=tuple(argv),
            returncode=0,
            stdout=json.dumps({"is_error": False, "result": "audited"}),
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        )

    monkeypatch.setattr(cli_backends_mod, "resolve_claude_binary", lambda _b="claude": "claude")
    monkeypatch.setattr(cli_backends_mod, "safe_run", _claude_runner)
    claude_prov = ClaudeCliProvider(binary="claude")
    cl_resp = await claude_prov.complete(
        CompletionRequest(model="claude-opus-5-5", messages=[LLMMessage(role="user", content="audit")])
    )
    assert cl_resp.text == "audited"
    assert claude_calls[0]["stdin_text"] is None
    assert claude_calls[0]["extra_env"] == INTERNAL_AUDIT_ENV
