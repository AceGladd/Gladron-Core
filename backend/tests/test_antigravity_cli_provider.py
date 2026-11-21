"""Tests for zero-API-key Antigravity CLI LLM provider, cross-family routing, and wiring."""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from keyring.backend import KeyringBackend
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.bootstrap import create_production_app
from app.core.config import Settings, ensure_data_dirs
from app.core.errors import PolicyViolation
from app.core.safe_exec import ExecResult
from app.core.security import SecretVault
from app.db.base import Base
from app.db.models_core import Project
from app.llm.factory import (
    DEFAULT_ANTIGRAVITY_ALT_REVIEWER_MODEL,
    DEFAULT_ANTIGRAVITY_MODEL,
    DEFAULT_ANTIGRAVITY_REVIEWER_MODEL,
    build_providers,
    build_zero_key_default_routes,
    load_routes_from_db,
    load_settings_from_db,
    make_antigravity_default_routes_fn,
    resolve_project_zero_key_routes,
)
from app.llm.providers.antigravity_cli import (
    AntigravityCliProvider,
    infer_model_family,
    parse_agy_models_output,
    resolve_agy_binary,
)
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter
from app.llm.types import (
    PURPOSES,
    CompletionRequest,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMQuotaExhausted,
    LLMTimeout,
)
from app.workers.base import extract_cli_worker_from_settings


class _MemKeyring(KeyringBackend):
    priority = 1

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._data.pop((service, username), None)


def _make_vault(tmp_path: Path) -> SecretVault:
    return SecretVault(
        index_path=tmp_path / "vault.json",
        backend=_MemKeyring(),
        trusted_backend_names=frozenset({"_MemKeyring"}),
    )


def _make_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, class_=Session, expire_on_commit=False)


def _ok_exec(args: Sequence[str], stdout: str, stderr: str = "") -> ExecResult:
    return ExecResult(
        args=tuple(args),
        returncode=0,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        truncated=False,
        duration_s=0.05,
    )


def test_resolve_agy_binary_uses_localappdata_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    assert resolve_agy_binary() is None

    bin_dir = tmp_path / "localappdata" / "agy" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe_path = bin_dir / "agy.exe"
    exe_path.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))

    assert resolve_agy_binary() == str(exe_path)


def test_parse_agy_models_output_and_infer_family() -> None:
    raw = (
        "WARNING: banner line\n"
        "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
        "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n"
        "gpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n"
        "gemini-3.8-flash-high\tDuplicate Should Skip\n"
    )
    models = parse_agy_models_output(raw)
    assert [m.id for m in models] == [
        "gemini-3.8-flash-high",
        "claude-sonnet-5-5-high",
        "gpt-oss-120b-medium",
    ]
    assert all(m.provider == "antigravity_cli" for m in models)
    assert all(m.input_price_per_mtok == 0.0 for m in models)
    assert all(m.output_price_per_mtok == 0.0 for m in models)

    assert infer_model_family("antigravity_cli", "claude-sonnet-5-5-high") == "anthropic"
    assert infer_model_family("antigravity_cli", "gemini-3.8-flash-high") == "gemini"
    assert infer_model_family("antigravity_cli", "gpt-oss-120b-medium") == "openai"
    assert infer_model_family("anthropic", "claude-opus-4-6") == "anthropic"


@pytest.mark.asyncio
async def test_antigravity_provider_complete_schema_large_prompt_and_errors(
    tmp_path: Path,
) -> None:
    captured_argvs: list[list[str]] = []
    seen_schema: list[dict[str, object]] = []
    seen_prompt_md: list[str] = []

    def fake_runner(args: Sequence[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        argv = [str(a) for a in args]
        captured_argvs.append(argv)
        assert timeout_s > 0
        if "--json-schema" in argv:
            schema_file = Path(argv[argv.index("--json-schema") + 1])
            seen_schema.append(json.loads(schema_file.read_text(encoding="utf-8")))
        prompt_file = cwd / "prompt.md"
        if prompt_file.is_file():
            seen_prompt_md.append(prompt_file.read_text(encoding="utf-8"))

        if argv[1] == "models":
            return _ok_exec(
                argv,
                "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
                "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n",
            )
        if "--json-schema" in argv:
            return _ok_exec(
                argv,
                json.dumps(
                    {
                        "status": "SUCCESS",
                        "structured_output": {"answer": 42},
                        "usage": {"input_tokens": 11, "output_tokens": 7},
                        "conversation_id": "conv-schema",
                    }
                ),
            )
        return _ok_exec(
            argv,
            json.dumps(
                {
                    "status": "SUCCESS",
                    "response": "  Plan complete  ",
                    "usage": {"input_tokens": 25, "output_tokens": 13},
                    "conversation_id": "conv-1",
                }
            ),
        )

    prov = AntigravityCliProvider(
        binary_path="C:/tools/agy.exe",
        runner=fake_runner,
        max_inline_prompt_chars=100,
    )
    assert prov.is_available() is True

    models = await prov.list_models()
    assert [m.id for m in models] == ["gemini-3.8-flash-high", "claude-sonnet-5-5-high"]

    # 1. Plain completion with long prompt written to prompt.md + --mode plan + --output-format json
    long_prompt = "Requirement line.\n" * 20
    resp = await prov.complete(
        CompletionRequest(
            messages=[
                LLMMessage(role="system", content="You are careful."),
                LLMMessage(role="user", content=long_prompt),
            ],
            model="gemini-3.8-flash-high",
        )
    )
    assert resp.text == "Plan complete"
    assert resp.usage.tokens_in == 25
    assert resp.usage.tokens_out == 13
    assert resp.provider == "antigravity_cli"
    assert resp.raw_id == "conv-1"
    argv1 = captured_argvs[-1]
    assert argv1[0] == "C:/tools/agy.exe"
    assert "--output-format" in argv1 and argv1[argv1.index("--output-format") + 1] == "json"
    assert "--mode" in argv1 and argv1[argv1.index("--mode") + 1] == "plan"
    assert "--model" in argv1 and argv1[argv1.index("--model") + 1] == "gemini-3.8-flash-high"
    assert seen_prompt_md and "Requirement line." in seen_prompt_md[0]

    # 2. Structured completion writes schema.json and returns structured_output
    schema_resp = await prov.complete(
        CompletionRequest(
            messages=[LLMMessage(role="user", content="Return JSON")],
            model="claude-sonnet-5-5-high",
            json_schema={"type": "object", "properties": {"answer": {"type": "integer"}}},
        )
    )
    assert json.loads(schema_resp.text) == {"answer": 42}
    assert seen_schema == [{"type": "object", "properties": {"answer": {"type": "integer"}}}]

    # 3. Error mapping: quota exhaustion at status FAILED
    quota_prov = AntigravityCliProvider(
        binary_path="agy.exe",
        runner=lambda args, **_kw: _ok_exec(
            args,
            json.dumps({"status": "FAILED", "error": "429 quota exceeded"}),
        ),
    )
    with pytest.raises(LLMQuotaExhausted):
        await quota_prov.complete(
            CompletionRequest(messages=[LLMMessage(role="user", content="hi")], model="m1")
        )

    # 4. Timeout mapping
    timeout_prov = AntigravityCliProvider(
        binary_path="agy.exe",
        runner=lambda args, **_kw: ExecResult(
            args=tuple(args),
            returncode=-1,
            stdout="",
            stderr="",
            timed_out=True,
            truncated=False,
            duration_s=1.0,
        ),
    )
    with pytest.raises(LLMTimeout):
        await timeout_prov.complete(
            CompletionRequest(messages=[LLMMessage(role="user", content="hi")], model="m1")
        )

    # 5. Missing binary raises LLMAuthError; empty model completion raises LLMBadRequest
    missing_prov = AntigravityCliProvider(binary_resolver=lambda: None)
    assert missing_prov.is_available() is False
    assert await missing_prov.list_models() == []
    with pytest.raises(LLMAuthError):
        await missing_prov.complete(
            CompletionRequest(messages=[LLMMessage(role="user", content="hi")], model="m1")
        )
    empty_resp_prov = AntigravityCliProvider(
        binary_path="agy.exe",
        runner=lambda args, **_kw: _ok_exec(
            args,
            json.dumps({"status": "SUCCESS", "response": "   "}),
        ),
    )
    with pytest.raises(LLMBadRequest):
        await empty_resp_prov.complete(
            CompletionRequest(messages=[LLMMessage(role="user", content="hi")], model="m1")
        )


@pytest.mark.asyncio
async def test_model_registry_uses_provider_availability_for_antigravity_cli(
    tmp_path: Path,
) -> None:
    unavail = AntigravityCliProvider(binary_resolver=lambda: None)
    reg_unavail = ModelRegistry(
        cache_path=tmp_path / "cache1.json",
        providers={"antigravity_cli": unavail},
    )
    st_unavail = await reg_unavail.refresh(force=True)
    assert st_unavail["antigravity_cli"] == "no_key"

    avail = AntigravityCliProvider(
        binary_path="agy.exe",
        runner=lambda args, **_kw: _ok_exec(
            args,
            "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n",
        ),
    )
    reg_avail = ModelRegistry(
        cache_path=tmp_path / "cache2.json",
        providers={"antigravity_cli": avail},
    )
    st_avail = await reg_avail.refresh(force=True)
    assert st_avail["antigravity_cli"] == "ok"


@pytest.mark.asyncio
async def test_zero_key_routes_and_cross_family_red_team_enforcement(
    tmp_path: Path,
) -> None:
    session_factory = _make_session_factory(tmp_path)
    vault = _make_vault(tmp_path)
    pid = "a" * 32
    with session_factory() as session:
        session.add(
            Project(
                id=pid,
                name="Zero Key Project",
                target_repo_path=str(tmp_path),
                base_branch="main",
                spec_markdown="# Spec",
                settings_json={
                    "cli_worker": {
                        "active_tool_id": "antigravity",
                        "active_model_id": DEFAULT_ANTIGRAVITY_MODEL,
                    }
                },
            )
        )
        session.commit()

    agy_prov = AntigravityCliProvider(
        binary_path="agy.exe",
        runner=lambda args, **_kw: _ok_exec(
            args,
            json.dumps(
                {
                    "status": "SUCCESS",
                    "response": "Cross-family red team clear.",
                    "usage": {"input_tokens": 5, "output_tokens": 4},
                }
            ),
        ),
    )
    providers = {"antigravity_cli": agy_prov}
    default_fn = make_antigravity_default_routes_fn(
        session_factory=session_factory,
        vault=vault,
        providers=providers,
    )

    # Zero keys -> resolves default routes using Antigravity session quota
    routes = load_routes_from_db(session_factory, pid, default_routes_for=default_fn)
    assert set(routes.keys()) == set(PURPOSES)
    assert routes["inception"].provider == "antigravity_cli"
    assert routes["inception"].model == DEFAULT_ANTIGRAVITY_MODEL
    assert routes["decompose"].model == DEFAULT_ANTIGRAVITY_MODEL
    assert routes["red_team"].provider == "antigravity_cli"
    assert routes["red_team"].model == DEFAULT_ANTIGRAVITY_REVIEWER_MODEL
    assert routes["audit"].model == DEFAULT_ANTIGRAVITY_REVIEWER_MODEL
    assert routes["red_team"].fallback_model == DEFAULT_ANTIGRAVITY_ALT_REVIEWER_MODEL

    # Inferred worker_family flows from settings cli_worker
    r_settings = load_settings_from_db(session_factory, pid)
    assert r_settings.worker_family == "gemini"

    # Cross-family red_team (claude-* reviewer vs gemini-* worker) succeeds
    reg = ModelRegistry(cache_path=tmp_path / "reg.json", providers=providers)
    router = LLMRouter(
        providers=providers,
        registry=reg,
        session_factory=session_factory,
        routes_for=lambda project_id: load_routes_from_db(
            session_factory, project_id, default_routes_for=default_fn
        ),
        settings_for=lambda project_id: load_settings_from_db(session_factory, project_id),
    )
    ok_res = await router.complete(
        pid,
        "red_team",
        [LLMMessage(role="user", content="Audit diff")],
    )
    assert ok_res.text == "Cross-family red team clear."

    # Same-family red_team (gemini-* reviewer vs gemini-* worker) raises PolicyViolation
    with session_factory() as session:
        proj = session.get(Project, pid)
        assert proj is not None
        proj.settings_json = {
            "cli_worker": {
                "active_tool_id": "antigravity",
                "active_model_id": "gemini-3.8-flash-high",
            },
            "llm": {
                "routes": {
                    "red_team": {
                        "provider": "antigravity_cli",
                        "model": "gemini-3.8-pro-high",
                    }
                }
            },
        }
        session.commit()

    with pytest.raises(PolicyViolation):
        await router.complete(
            pid,
            "red_team",
            [LLMMessage(role="user", content="Audit diff")],
        )

    # Paid key present or local_only=True suppresses zero-key Antigravity fallback
    vault.set("llm.openai", "sk-test-paid-key")
    assert resolve_project_zero_key_routes(s_json={}, vault=vault, providers=providers) == {}
    vault.delete("llm.openai")
    assert (
        resolve_project_zero_key_routes(
            s_json={"llm": {"privacy": {"local_only": True}}},
            vault=vault,
            providers=providers,
        )
        == {}
    )
    z_routes = build_zero_key_default_routes(
        coder_model="claude-sonnet-5-5-high",
    )
    assert infer_model_family("antigravity_cli", z_routes["red_team"].model) != "anthropic"


def test_extract_cli_worker_and_bootstrap_zero_key_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert extract_cli_worker_from_settings(
        {"cli_worker": {"active_tool_id": "antigravity", "active_model_id": "gemini-3.8-flash-high"}}
    ) == ("antigravity", "gemini-3.8-flash-high")
    assert extract_cli_worker_from_settings({}) == (None, None)

    # Stage fake agy.exe in isolated LOCALAPPDATA and build full production app with zero keys
    fake_bin_dir = tmp_path / "localappdata" / "agy" / "bin"
    fake_bin_dir.mkdir(parents=True, exist_ok=True)
    (fake_bin_dir / "agy.exe").write_bytes(b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)

    dirs = ensure_data_dirs(tmp_path / "data")
    runtime, app = create_production_app(Settings(), dirs)

    # Create a project via API and verify routes & brands reflect Antigravity Session Quota
    token = runtime.token_auth.token
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app, base_url="http://127.0.0.1:8420") as client:
        prio_res = client.get("/api/workers/priority", headers=headers)
        assert prio_res.status_code == 200
        prio_list = prio_res.json()["priority"]
        assert "agy_headless" in prio_list
        assert "mcp_file" in prio_list

        brands_res = client.get("/api/llm/brands", headers=headers)
        assert brands_res.status_code == 200
        by_id = {b["id"]: b for b in brands_res.json()}
        assert by_id["antigravity_cli"]["keyless"] is True
        assert by_id["antigravity_cli"]["key_set"] is True
        built = build_providers(
            SecretVault(
                index_path=tmp_path / "v2.json",
                backend=_MemKeyring(),
                trusted_backend_names=frozenset({"_MemKeyring"}),
            )
        )["antigravity_cli"]
        assert isinstance(built, AntigravityCliProvider)
        assert built.keyless is True


@pytest.mark.asyncio
async def test_antigravity_provider_accept_edits_and_repo_cwd(tmp_path: Path) -> None:
    repo = tmp_path / "user_repo"
    repo.mkdir(parents=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")

    recorded: list[tuple[list[str], Path]] = []

    def fake_runner(args: Sequence[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        argv = [str(a) for a in args]
        recorded.append((argv, cwd))
        assert timeout_s > 0
        # Temp prompt/schema helpers must never pollute the user's repo directory.
        assert not (repo / "prompt.md").exists()
        assert not (repo / "schema.json").exists()
        return _ok_exec(
            argv,
            json.dumps(
                {
                    "status": "SUCCESS",
                    "response": "Edited file cleanly",
                    "structured_output": {"ok": True},
                    "usage": {"input_tokens": 5, "output_tokens": 3},
                }
            ),
        )

    prov = AntigravityCliProvider(
        binary_path="C:/tools/agy.exe",
        runner=fake_runner,
        max_inline_prompt_chars=20,
    )

    # 1. Agent accept-edits mode runs directly in repo cwd without --disable-slash-commands.
    resp = await prov.complete(
        CompletionRequest(
            messages=[LLMMessage(role="user", content="Edit README.md in this repo please.")],
            model="gemini-3.8-flash-high",
            cwd=repo,
            execution_mode="accept-edits",
        )
    )
    assert resp.text == "Edited file cleanly"
    argv_agent, cwd_agent = recorded[-1]
    assert cwd_agent == repo
    assert "--disable-slash-commands" not in argv_agent
    assert argv_agent[argv_agent.index("--mode") + 1] == "accept-edits"
    assert "--dangerously-skip-permissions" in argv_agent
    arg_p = argv_agent[argv_agent.index("-p") + 1]
    assert "without modifying any files" not in arg_p

    # 2. Structured json_schema calls stay read-only in plan mode even if accept-edits is passed.
    await prov.complete(
        CompletionRequest(
            messages=[LLMMessage(role="user", content="Classify repo")],
            model="gemini-3.8-flash-high",
            cwd=repo,
            execution_mode="accept-edits",
            json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        )
    )
    argv_schema, cwd_schema = recorded[-1]
    assert cwd_schema == repo
    assert "--disable-slash-commands" in argv_schema
    assert argv_schema[argv_schema.index("--mode") + 1] == "plan"
    assert "--dangerously-skip-permissions" not in argv_schema


@pytest.mark.asyncio
async def test_antigravity_provider_agent_ceiling_transient_retry_and_cancellation(
    tmp_path: Path,
) -> None:
    """accept-edits uses 7200s ceiling, probes/retries transient glitches, and cancels fast."""
    import asyncio as std_asyncio
    import json as std_json

    from app.llm.providers.antigravity_cli import (
        DEFAULT_AGY_AGENT_TIMEOUT_S,
        TaskCancelledError,
        cancel_cli_processes,
        reset_cli_execution_scope,
        set_cli_execution_scope,
    )
    from app.llm.types import LLMRateLimited

    repo = tmp_path / "repo_retry"
    repo.mkdir()
    recorded_invocations: list[list[str]] = []
    sleeps: list[float] = []
    attempt_counter = 0

    def flaky_runner(
        argv: list[str], *, cwd: Path, timeout_s: float
    ) -> ExecResult:
        nonlocal attempt_counter
        _ = (cwd, timeout_s)
        recorded_invocations.append(list(argv))
        if "--version" in argv:
            return ExecResult(
                args=tuple(argv),
                returncode=0,
                stdout="1.5.9\n",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.01,
            )
        attempt_counter += 1
        if attempt_counter < 3:
            return ExecResult(
                args=tuple(argv),
                returncode=1,
                stdout="",
                stderr="429 rate limit exceeded, try again soon",
                timed_out=False,
                truncated=False,
                duration_s=0.01,
            )
        return ExecResult(
            args=tuple(argv),
            returncode=0,
            stdout=std_json.dumps({"status": "SUCCESS", "response": "recovered after retries"}),
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.02,
        )

    async def fake_sleep(delay_s: float) -> None:
        sleeps.append(delay_s)

    prov = AntigravityCliProvider(
        binary_path="C:/fake/agy.exe",
        runner=flaky_runner,
        max_transient_retries=3,
        retry_base_delay_s=10.0,
        max_total_backoff_s=150.0,
        sleep_fn=fake_sleep,
    )

    resp = await prov.complete(
        CompletionRequest(
            messages=[LLMMessage(role="user", content="Work on repo")],
            model="gemini-3.8-flash-high",
            cwd=repo,
            execution_mode="accept-edits",
        )
    )
    assert resp.text == "recovered after retries"
    assert attempt_counter == 3
    assert len(sleeps) == 2
    assert sleeps[0] == 10.0
    assert sleeps[1] == 30.0
    first_agent_argv = recorded_invocations[0]
    assert first_agent_argv[first_agent_argv.index("--print-timeout") + 1] == (
        f"{int(DEFAULT_AGY_AGENT_TIMEOUT_S)}s"
    )
    assert any("--version" in inv for inv in recorded_invocations)

    # Permanent errors do NOT probe health or retry
    perm_calls = 0

    def permanent_fail_runner(
        argv: list[str], *, cwd: Path, timeout_s: float
    ) -> ExecResult:
        nonlocal perm_calls
        _ = (cwd, timeout_s)
        perm_calls += 1
        return ExecResult(
            args=tuple(argv),
            returncode=1,
            stdout="",
            stderr="authentication failed: please login",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    prov_perm = AntigravityCliProvider(
        binary_path="C:/fake/agy.exe",
        runner=permanent_fail_runner,
        max_transient_retries=3,
        retry_base_delay_s=10.0,
        sleep_fn=fake_sleep,
    )
    with pytest.raises(LLMAuthError):
        await prov_perm.complete(
            CompletionRequest(
                messages=[LLMMessage(role="user", content="hello")],
                model="gemini-3.8-flash-high",
            )
        )
    assert perm_calls == 1

    # Cancellation during transient backoff immediately aborts with TaskCancelledError
    started = std_asyncio.Event()

    def rate_limit_runner(
        argv: list[str], *, cwd: Path, timeout_s: float
    ) -> ExecResult:
        _ = (cwd, timeout_s)
        if "--version" in argv:
            return ExecResult(
                args=tuple(argv),
                returncode=0,
                stdout="1.5.9\n",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.01,
            )
        return ExecResult(
            args=tuple(argv),
            returncode=1,
            stdout="",
            stderr="rate limited",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    async def slow_sleep(delay_s: float) -> None:
        _ = delay_s
        started.set()
        await std_asyncio.sleep(0.05)

    prov_cancel = AntigravityCliProvider(
        binary_path="C:/fake/agy.exe",
        runner=rate_limit_runner,
        max_transient_retries=3,
        retry_base_delay_s=10.0,
        sleep_fn=slow_sleep,
    )
    tok = set_cli_execution_scope("proj_cancel", "chat_1")
    try:
        async def _trigger_cancel() -> None:
            await started.wait()
            cancelled = cancel_cli_processes(project_id="proj_cancel", chat_id="chat_1")
            assert cancelled == 1

        canceller = std_asyncio.create_task(_trigger_cancel())
        with pytest.raises(TaskCancelledError) as exc_info:
            await prov_cancel.complete(
                CompletionRequest(
                    messages=[LLMMessage(role="user", content="work")],
                    model="gemini-3.8-flash-high",
                )
            )
        await canceller
        assert exc_info.value.code == "TASK_CANCELLED"
    finally:
        reset_cli_execution_scope(tok)

    # Exhausting transient retries raises LLMRateLimited cleanly
    def always_limited_runner(
        argv: list[str], *, cwd: Path, timeout_s: float
    ) -> ExecResult:
        _ = (cwd, timeout_s)
        if "--version" in argv:
            return ExecResult(
                args=tuple(argv),
                returncode=0,
                stdout="1.5.9\n",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.01,
            )
        return ExecResult(
            args=tuple(argv),
            returncode=1,
            stdout="",
            stderr="rate limited",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    prov_exhaust = AntigravityCliProvider(
        binary_path="C:/fake/agy.exe",
        runner=always_limited_runner,
        max_transient_retries=2,
        retry_base_delay_s=0.0,
        sleep_fn=fake_sleep,
    )
    with pytest.raises(LLMRateLimited):
        await prov_exhaust.complete(
            CompletionRequest(
                messages=[LLMMessage(role="user", content="work")],
                model="gemini-3.8-flash-high",
            )
        )


@pytest.mark.asyncio
async def test_antigravity_cli_temporary_directory_ignores_cleanup_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Both list_models() and complete() pass ignore_cleanup_errors=True to TemporaryDirectory."""
    import json as std_json
    import tempfile as std_tempfile

    observed_kwargs: list[dict[str, object]] = []
    real_tempdir = std_tempfile.TemporaryDirectory

    def _tracking_tempdir(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | None = None,
        ignore_cleanup_errors: bool = False,
    ) -> std_tempfile.TemporaryDirectory[str]:
        observed_kwargs.append(
            {
                "prefix": prefix,
                "ignore_cleanup_errors": ignore_cleanup_errors,
            }
        )
        return real_tempdir(
            suffix=suffix,
            prefix=prefix,
            dir=dir,
            ignore_cleanup_errors=ignore_cleanup_errors,
        )

    monkeypatch.setattr(std_tempfile, "TemporaryDirectory", _tracking_tempdir)

    def ok_runner(argv: list[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        _ = (cwd, timeout_s)
        if "models" in argv:
            return ExecResult(
                args=tuple(argv),
                returncode=0,
                stdout="gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.01,
            )
        return ExecResult(
            args=tuple(argv),
            returncode=0,
            stdout=std_json.dumps({"status": "SUCCESS", "response": "ok"}),
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    prov = AntigravityCliProvider(binary_path="C:/fake/agy.exe", runner=ok_runner)
    models = await prov.list_models()
    assert len(models) >= 1

    resp = await prov.complete(
        CompletionRequest(
            messages=[LLMMessage(role="user", content="hello")],
            model="gemini-3.8-flash-high",
            cwd=tmp_path,
        )
    )
    assert resp.text == "ok"

    assert len(observed_kwargs) == 2
    assert all(call["ignore_cleanup_errors"] is True for call in observed_kwargs)


@pytest.mark.asyncio
async def test_antigravity_ask_mode_recovers_from_denied_bash_and_parses_cache_read_tokens(
    tmp_path: Path,
) -> None:
    """Ask/plan mode omits --disable-slash-commands, recovers denied Bash, parses cache_read_tokens."""
    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[tuple[list[str], Path]] = []

    def fake_runner(argv: Sequence[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        _ = timeout_s
        calls.append((list(argv), cwd))
        if len(calls) == 1:
            return _ok_exec(
                argv,
                json.dumps(
                    {
                        "status": "SUCCESS",
                        "response": "",
                        "denied_actions": [{"action": "command", "display_name": "Bash"}],
                        "usage": {"input_tokens": 500, "output_tokens": 20},
                    }
                ),
                stderr="jetski: no output produced — tool auto-denied",
            )
        return _ok_exec(
            argv,
            json.dumps(
                {
                    "status": "SUCCESS",
                    "response": "Clicking Create Maintenance Module creates a new MAINT module.",
                    "usage": {
                        "input_tokens": 800,
                        "output_tokens": 120,
                        "cache_read_tokens": 1500,
                    },
                }
            ),
        )

    prov = AntigravityCliProvider(binary_path="C:/fake/agy.exe", runner=fake_runner)
    resp = await prov.complete(
        CompletionRequest(
            messages=[LLMMessage(role="user", content="What does Create Maintenance Module do?")],
            model="gemini-4-hydrogen-low",
            cwd=repo,
            execution_mode="plan",
        )
    )

    assert "MAINT module" in resp.text
    assert resp.usage.tokens_cache_read == 1500
    assert len(calls) == 2
    first_argv, first_cwd = calls[0]
    second_argv, second_cwd = calls[1]
    assert "--disable-slash-commands" not in first_argv
    assert first_argv[first_argv.index("--mode") + 1] == "plan"
    assert first_cwd == repo
    assert second_cwd != repo  # recovery pass runs in isolated cwd without shell access
    assert "HEADLESS RECOVERY" in second_argv[second_argv.index("-p") + 1]
