"""Tests for the project chat API, grounding budgets, fallback, and registration."""

from __future__ import annotations

import logging
from collections.abc import Coroutine, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.chats import build_chats_router
from app.bootstrap import RuntimeOverrides, build_runtime
from app.core.auth import TokenAuth
from app.core.config import Settings, ensure_data_dirs
from app.core.ids import new_id
from app.db import models_core
from app.db.base import Base
from app.db.models_chat import ChatMessage
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route, RouterSettings
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMAuthError,
    LLMQuotaExhausted,
    ModelInfo,
    Usage,
)
from app.main import create_app
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore

TOKEN = "c" * 32
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class FakeProvider:
    """Provider double returning a fixed answer or raising a configured error."""

    def __init__(
        self,
        name: str,
        *,
        text: str = "assistant answer",
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self.text = text
        self.error = error
        self.calls: list[CompletionRequest] = []

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id="model-a", provider=self.name)]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        return CompletionResponse(
            text=self.text,
            usage=Usage(tokens_in=11, tokens_out=7),
            model=request.model,
            provider=self.name,
            used_fallback=False,
        )


@pytest.fixture
def db_session_factory() -> sessionmaker[Session]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


@pytest.fixture
def token_auth() -> TokenAuth:
    return TokenAuth(TOKEN)


def _create_project(
    session_factory: sessionmaker[Session],
    *,
    repo: Path,
    project_id: str | None = None,
) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    pid = project_id or new_id()
    with session_scope(session_factory) as session:
        session.add(
            models_core.Project(
                id=pid,
                name=f"Project {pid[:4]}",
                target_repo_path=str(repo),
                base_branch="main",
            )
        )
    return pid


def _llm_router(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    providers: Mapping[str, FakeProvider],
    routes: Mapping[str, Route],
) -> LLMRouter:
    registry = ModelRegistry(
        cache_path=tmp_path / "models.json",
        providers=providers,
        overrides_path=tmp_path / "no-overrides.toml",
    )
    return LLMRouter(
        providers=providers,
        registry=registry,
        session_factory=session_factory,
        routes_for=lambda _pid: routes,
        settings_for=lambda _pid: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=0,
        ),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )


def _client(
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
    llm_router: LLMRouter,
    tmp_path: Path,
) -> TestClient:
    router = build_chats_router(
        token_auth=token_auth,
        session_factory=session_factory,
        router=llm_router,
        brain_for=lambda pid: BrainStore(tmp_path / "brains" / pid),
    )
    app = create_app(settings=Settings(), token_auth=token_auth, routers=[router])
    return TestClient(app, base_url="http://127.0.0.1:8420")


def _simple_client(
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    *,
    provider_error: Exception | None = None,
    routes: Mapping[str, Route] | None = None,
) -> tuple[TestClient, FakeProvider]:
    provider = FakeProvider("primary", error=provider_error)
    llm = _llm_router(
        session_factory,
        tmp_path,
        {"primary": provider},
        routes if routes is not None else {"chat": Route("primary", "model-a")},
    )
    return _client(token_auth, session_factory, llm, tmp_path), provider


def test_chat_crud_and_auto_creation(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    pid = _create_project(db_session_factory, repo=tmp_path / "repo")
    client, _provider = _simple_client(token_auth, db_session_factory, tmp_path)

    first = client.get(f"/api/projects/{pid}/chats", headers=HEADERS)
    assert first.status_code == 200
    chats = first.json()
    assert len(chats) == 1
    assert chats[0]["title"] == "Chat 1"

    created = client.post(
        f"/api/projects/{pid}/chats", headers=HEADERS, json={"title": "Planning"}
    )
    assert created.status_code == 200
    assert created.json()["title"] == "Planning"
    chat_id = created.json()["id"]

    renamed = client.patch(
        f"/api/projects/{pid}/chats/{chat_id}", headers=HEADERS, json={"title": "Renamed"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Renamed"

    deleted = client.delete(f"/api/projects/{pid}/chats/{chat_id}", headers=HEADERS)
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}
    remaining = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()
    assert len(remaining) == 1

    last_id = remaining[0]["id"]
    assert client.delete(f"/api/projects/{pid}/chats/{last_id}", headers=HEADERS).status_code == 200
    replaced = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()
    assert len(replaced) == 1
    assert replaced[0]["title"] == "Chat 1"
    assert replaced[0]["id"] != last_id


def test_chat_isolation_between_projects(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    pid_a = _create_project(db_session_factory, repo=tmp_path / "repo_a")
    pid_b = _create_project(db_session_factory, repo=tmp_path / "repo_b")
    client, _provider = _simple_client(token_auth, db_session_factory, tmp_path)

    chat_a = client.get(f"/api/projects/{pid_a}/chats", headers=HEADERS).json()[0]["id"]
    client.get(f"/api/projects/{pid_b}/chats", headers=HEADERS)

    assert (
        client.patch(
            f"/api/projects/{pid_b}/chats/{chat_a}", headers=HEADERS, json={"title": "x"}
        ).status_code
        == 404
    )
    assert (
        client.delete(f"/api/projects/{pid_b}/chats/{chat_a}", headers=HEADERS).status_code == 404
    )
    assert (
        client.get(
            f"/api/projects/{pid_b}/chats/{chat_a}/messages", headers=HEADERS
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/projects/{pid_b}/chats/{chat_a}/messages",
            headers=HEADERS,
            json={"content": "hello"},
        ).status_code
        == 404
    )
    assert client.get("/api/projects/unknown/chats", headers=HEADERS).status_code == 404

    unauthenticated = client.get(f"/api/projects/{pid_a}/chats")
    assert unauthenticated.status_code == 401


def test_message_pagination(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    pid = _create_project(db_session_factory, repo=tmp_path / "repo")
    client, _provider = _simple_client(token_auth, db_session_factory, tmp_path)
    chat_id = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()[0]["id"]

    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    message_ids: list[str] = []
    with session_scope(db_session_factory) as session:
        for index in range(5):
            message = ChatMessage(
                id=new_id(),
                session_id=chat_id,
                project_id=pid,
                role="user" if index % 2 == 0 else "assistant",
                content=f"message {index + 1}",
                created_at=base + timedelta(minutes=index),
                updated_at=base + timedelta(minutes=index),
            )
            session.add(message)
            session.flush()
            message_ids.append(message.id)

    newest = client.get(
        f"/api/projects/{pid}/chats/{chat_id}/messages?limit=2", headers=HEADERS
    ).json()
    assert [item["content"] for item in newest] == ["message 4", "message 5"]

    older = client.get(
        f"/api/projects/{pid}/chats/{chat_id}/messages?before={message_ids[3]}&limit=2",
        headers=HEADERS,
    ).json()
    assert [item["content"] for item in older] == ["message 2", "message 3"]

    clamped_zero = client.get(
        f"/api/projects/{pid}/chats/{chat_id}/messages?limit=0", headers=HEADERS
    ).json()
    assert [item["content"] for item in clamped_zero] == ["message 5"]

    clamped_high = client.get(
        f"/api/projects/{pid}/chats/{chat_id}/messages?limit=999", headers=HEADERS
    ).json()
    assert len(clamped_high) == 5
    assert [item["content"] for item in clamped_high] == [f"message {i}" for i in range(1, 6)]

    missing_cursor = client.get(
        f"/api/projects/{pid}/chats/{chat_id}/messages?before={new_id()}", headers=HEADERS
    )
    assert missing_cursor.status_code == 404


def test_post_message_success_grounds_and_auto_titles(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".gladron_brain").mkdir(parents=True)
    (repo / ".gladron_brain" / "PROJECT_ANALYSIS.md").write_text(
        "# Project Analysis\n\n## Languages\n\n- Python: 12\n", encoding="utf-8"
    )
    brain = BrainStore(tmp_path / "brains" / "seed")
    brain.write_protected(
        "Rules.md",
        "# Rules\n\n- keep it simple\n",
        actor=UserActor(name="test", channel="api"),
    )

    pid = _create_project(db_session_factory, repo=repo)
    provider = FakeProvider("primary", text="Here is the layout.")
    llm = _llm_router(
        db_session_factory,
        tmp_path,
        {"primary": provider},
        {"chat": Route("primary", "model-a")},
    )
    router = build_chats_router(
        token_auth=token_auth,
        session_factory=db_session_factory,
        router=llm,
        brain_for=lambda _pid: brain,
    )
    app = create_app(settings=Settings(), token_auth=token_auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    chat_id = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()[0]["id"]
    content = "Explain the repository layout\nand the main modules"
    response = client.post(
        f"/api/projects/{pid}/chats/{chat_id}/messages",
        headers=HEADERS,
        json={"content": content},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["user_message"]["role"] == "user"
    assert body["user_message"]["content"] == content
    assert body["assistant_message"]["role"] == "assistant"
    assert body["assistant_message"]["content"] == "Here is the layout."
    assert body["assistant_message"]["provider"] == "primary"
    assert body["assistant_message"]["model"] == "model-a"
    assert body["assistant_message"]["used_fallback"] is False
    assert body["assistant_message"]["tokens_in"] == 11
    assert body["assistant_message"]["tokens_out"] == 7
    assert body["system_message"] is None

    chats = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()
    assert chats[0]["title"] == "Explain the repository layout"
    assert chats[0]["provider"] == "primary"
    assert chats[0]["model"] == "model-a"

    messages = client.get(
        f"/api/projects/{pid}/chats/{chat_id}/messages", headers=HEADERS
    ).json()
    assert [item["role"] for item in messages] == ["user", "assistant"]

    # The prompt carried the project context system turn plus the user turn.
    assert len(provider.calls) == 1
    sent = provider.calls[0].messages
    assert sent[0].role == "system"
    assert "keep it simple" in sent[0].content
    assert "Python: 12" in sent[0].content
    assert sent[-1].role == "user"


def test_quota_failure_halts_without_silent_fallback(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    pid = _create_project(db_session_factory, repo=tmp_path / "repo")
    primary = FakeProvider("primary", error=LLMQuotaExhausted("insufficient_quota"))
    fallback = FakeProvider("fallback", text="fallback answer")
    llm = _llm_router(
        db_session_factory,
        tmp_path,
        {"primary": primary, "fallback": fallback},
        {
            "chat": Route(
                "primary",
                "model-a",
                fallback_provider="fallback",
                fallback_model="model-b",
            )
        },
    )
    client = _client(token_auth, db_session_factory, llm, tmp_path)
    chat_id = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()[0]["id"]

    response = client.post(
        f"/api/projects/{pid}/chats/{chat_id}/messages",
        headers=HEADERS,
        json={"content": "hello"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["assistant_message"] is None
    assert body["system_message"]["role"] == "system"
    assert "LLM_QUOTA_EXHAUSTED" in body["system_message"]["content"]
    assert fallback.calls == []


@pytest.mark.parametrize("failure", ["auth", "no_route", "privacy"])
def test_missing_route_or_key_returns_system_message(
    failure: str,
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    pid = _create_project(db_session_factory, repo=tmp_path / "repo")
    if failure == "auth":
        client, provider = _simple_client(
            token_auth,
            db_session_factory,
            tmp_path,
            provider_error=LLMAuthError("no api key"),
        )
    elif failure == "privacy":
        from app.llm.types import PrivacyBlocked

        client, provider = _simple_client(
            token_auth,
            db_session_factory,
            tmp_path,
            provider_error=PrivacyBlocked("local_only policy active"),
        )
    else:
        client, provider = _simple_client(
            token_auth,
            db_session_factory,
            tmp_path,
            routes={},
        )

    chat_id = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()[0]["id"]
    response = client.post(
        f"/api/projects/{pid}/chats/{chat_id}/messages",
        headers=HEADERS,
        json={"content": "is the model ready?"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["user_message"]["role"] == "user"
    assert body["assistant_message"] is None
    assert body["system_message"]["role"] == "system"
    assert "Settings" in body["system_message"]["content"]

    messages = client.get(
        f"/api/projects/{pid}/chats/{chat_id}/messages", headers=HEADERS
    ).json()
    assert [item["role"] for item in messages] == ["user", "system"]
    if failure == "no_route":
        assert provider.calls == []


def test_chat_content_never_appears_in_logs(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pid = _create_project(db_session_factory, repo=tmp_path / "repo")
    client, _provider = _simple_client(token_auth, db_session_factory, tmp_path)
    chat_id = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()[0]["id"]

    secret_content = "ultra-private-canary-4f8a2c-do-not-log"
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            f"/api/projects/{pid}/chats/{chat_id}/messages",
            headers=HEADERS,
            json={"content": secret_content},
        )
    assert response.status_code == 200
    assert secret_content not in caplog.text
    assert "assistant answer" not in caplog.text


def test_chat_routes_visible_in_bootstrap_app(tmp_path: Path) -> None:
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = RuntimeOverrides(
        provider_clients={"primary": FakeProvider("primary")},
        token=TOKEN,
    )
    runtime = build_runtime(Settings(), dirs, overrides=overrides)

    paths: set[str] = set()
    for route in runtime.app.routes:
        paths.add(getattr(route, "path", ""))
        original = getattr(route, "original_router", None)
        for sub_route in getattr(original, "routes", []):
            paths.add(getattr(sub_route, "path", ""))
    assert "/api/projects/{pid}/chats" in paths
    assert "/api/projects/{pid}/chats/{chat_id}" in paths
    assert "/api/projects/{pid}/chats/{chat_id}/messages" in paths
    assert "/api/projects/{pid}/analysis" in paths
    assert "/api/workspace/pick-folder" in paths


def test_chat_mode_forwards_cwd_and_execution_mode(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo_dir"
    repo.mkdir(parents=True)
    pid = _create_project(db_session_factory, repo=repo)
    client, provider = _simple_client(token_auth, db_session_factory, tmp_path)
    chat_id = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()[0]["id"]

    # Default mode is "agent" -> cwd=repo and execution_mode="accept-edits"
    res_agent = client.post(
        f"/api/projects/{pid}/chats/{chat_id}/messages",
        headers=HEADERS,
        json={"content": "inspect and update config"},
    )
    assert res_agent.status_code == 200
    assert len(provider.calls) == 1
    agent_call = provider.calls[0]
    assert agent_call.cwd == repo
    assert agent_call.execution_mode == "accept-edits"
    assert agent_call.timeout_s >= 240.0
    assert "Do not claim you cannot modify files" in agent_call.messages[0].content

    # Explicit "ask" mode -> cwd=repo and read-only execution_mode="plan"
    res_ask = client.post(
        f"/api/projects/{pid}/chats/{chat_id}/messages",
        headers=HEADERS,
        json={"content": "explain architecture", "mode": "ask"},
    )
    assert res_ask.status_code == 200
    assert len(provider.calls) == 2
    ask_call = provider.calls[1]
    assert ask_call.cwd == repo
    assert ask_call.execution_mode == "plan"
    assert "Ask mode" in ask_call.messages[0].content
    assert agent_call.timeout_s == 7200.0


def test_post_message_persists_all_error_codes_into_chat_history(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Every GladronError / unexpected exception is saved to SQLite with ERROR_CODE."""
    from app.core.errors import ExecError
    from app.llm.providers.antigravity_cli import TaskCancelledError
    from app.llm.types import (
        LLMBadRequest,
        LLMProviderDown,
        LLMRateLimited,
        LLMTimeout,
    )

    repo = tmp_path / "repo_errors"
    repo.mkdir(parents=True)
    pid = _create_project(db_session_factory, repo=repo)
    client, provider = _simple_client(token_auth, db_session_factory, tmp_path)
    chat_id = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()[0]["id"]

    cases: list[tuple[Exception, str]] = [
        (LLMTimeout("timed out at limit"), "LLM_TIMEOUT"),
        (LLMQuotaExhausted("daily quota depleted"), "LLM_QUOTA_EXHAUSTED"),
        (LLMRateLimited("429 too many requests"), "LLM_RATE_LIMITED"),
        (LLMProviderDown("cli crashed"), "LLM_PROVIDER_DOWN"),
        (LLMBadRequest("invalid model"), "LLM_BAD_REQUEST"),
        (ExecError("spawn denied"), "EXEC_ERROR"),
        (TaskCancelledError("stopped"), "TASK_CANCELLED"),
        (RuntimeError("boom"), "INTERNAL_ERROR"),
    ]
    for exc, expected_code in cases:
        provider.error = exc
        resp = client.post(
            f"/api/projects/{pid}/chats/{chat_id}/messages",
            headers=HEADERS,
            json={"content": f"trigger {expected_code}", "mode": "agent"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["assistant_message"] is None
        sys_msg = body["system_message"]
        assert sys_msg is not None
        assert f"ERROR_CODE: {expected_code}" in sys_msg["content"]
        assert "AUTOMATION HALTED" in sys_msg["content"]

    hist = client.get(f"/api/projects/{pid}/chats/{chat_id}/messages", headers=HEADERS)
    assert hist.status_code == 200
    system_entries = [m for m in hist.json() if m["role"] == "system"]
    assert len(system_entries) == len(cases)


@pytest.mark.asyncio
async def test_detached_chat_job_status_and_pause_cancellation(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """In-flight chat jobs expose active_job=True, survive disconnect, and halt on pause."""
    import asyncio as std_asyncio
    from collections.abc import Callable

    from app.api.chats import ChatExchangeResponse, ChatSummary, MessageView, PostMessageRequest
    from app.api.control import CommandResponse, build_control_router
    from app.api.health import build_health_router
    from app.core.auth import TicketStore
    from app.core.enums import RunState
    from app.core.errors import IllegalTransition

    started_evt = std_asyncio.Event()
    allow_finish_evt = std_asyncio.Event()

    class _SlowProvider(FakeProvider):
        async def complete(self, request: CompletionRequest) -> CompletionResponse:
            self.calls.append(request)
            started_evt.set()
            await allow_finish_evt.wait()
            return CompletionResponse(
                text="detached result saved",
                usage=Usage(tokens_in=5, tokens_out=5),
                model=request.model,
                provider=self.name,
                used_fallback=False,
            )

    class _DummyCommander:
        def pause(self, pid: str, *, actor: object) -> object:
            _ = (pid, actor)
            raise IllegalTransition("cannot pause from IDLE")

        def abort(self, pid: str, *, actor: object) -> object:
            _ = (pid, actor)
            raise IllegalTransition("cannot abort from IDLE")

    repo = tmp_path / "repo_detached"
    repo.mkdir(parents=True)
    pid = _create_project(db_session_factory, repo=repo)
    slow_provider = _SlowProvider("primary")
    llm_router = _llm_router(
        db_session_factory,
        tmp_path,
        {"primary": slow_provider},
        {"chat": Route("primary", "model-a")},
    )
    chats_router = build_chats_router(
        token_auth=token_auth,
        session_factory=db_session_factory,
        router=llm_router,
        brain_for=lambda proj_id: BrainStore(tmp_path / "brains" / proj_id),
    )
    control_router = build_control_router(
        token_auth=token_auth,
        commander=_DummyCommander(),  # type: ignore[arg-type]  # minimal fake commander test double
        session_factory=db_session_factory,
        allowed_project_roots=[tmp_path],
    )
    health_router = build_health_router(token_auth, TicketStore())

    def _find_endpoint(router: object, route_path: str, method: str) -> object:
        for route in getattr(router, "routes", []):
            if getattr(route, "path", None) == route_path and method in getattr(route, "methods", set()):
                return route.endpoint
        raise AssertionError(f"Route not found: {method} {route_path}")

    list_chats = _find_endpoint(chats_router, "/api/projects/{pid}/chats", "GET")
    post_message = _find_endpoint(chats_router, "/api/projects/{pid}/chats/{chat_id}/messages", "POST")
    get_messages = _find_endpoint(chats_router, "/api/projects/{pid}/chats/{chat_id}/messages", "GET")
    pause_ep = _find_endpoint(control_router, "/api/projects/{pid}/pause", "POST")
    health_ep = _find_endpoint(health_router, "/api/health", "GET")
    assert callable(list_chats)
    assert callable(post_message)
    assert callable(get_messages)
    assert callable(pause_ep)
    assert callable(health_ep)

    list_chats_fn = cast(Callable[[str], list[ChatSummary]], list_chats)
    post_message_fn = cast(
        Callable[[str, str, PostMessageRequest], Coroutine[Any, Any, ChatExchangeResponse]],
        post_message,
    )
    get_messages_fn = cast(
        Callable[[str, str, str | None, int], list[MessageView]],
        get_messages,
    )
    pause_fn = cast(
        Callable[[str], Coroutine[Any, Any, CommandResponse]],
        pause_ep,
    )
    health_fn = cast(
        Callable[..., Coroutine[Any, Any, dict[str, object]]],
        health_ep,
    )

    chat_list = list_chats_fn(pid)
    chat_id = chat_list[0].id

    # 1. Start a message request and cancel only the caller's wait (simulating closed window)
    req_task: std_asyncio.Task[ChatExchangeResponse] = std_asyncio.create_task(
        post_message_fn(pid, chat_id, PostMessageRequest(content="long job", mode="agent"))
    )
    await started_evt.wait()

    during = list_chats_fn(pid)
    assert during[0].active_job is True
    assert during[0].active_job_started_at is not None
    assert await health_fn(details=False) == {"status": "ok"}
    detailed = await health_fn(details=True)
    active_count = detailed["active_tasks"]
    assert isinstance(active_count, int) and active_count >= 1

    req_task.cancel()
    with pytest.raises(std_asyncio.CancelledError):
        await req_task

    # Give event loop a tick; detached turn still runs and finishes on allow_finish_evt
    await std_asyncio.sleep(0)
    still_during = list_chats_fn(pid)
    assert still_during[0].active_job is True

    allow_finish_evt.set()
    for _ in range(20):
        await std_asyncio.sleep(0.01)
        if not list_chats_fn(pid)[0].active_job:
            break
    assert list_chats_fn(pid)[0].active_job is False
    msgs = get_messages_fn(pid, chat_id, None, 50)
    assert any(m.content == "detached result saved" and m.role == "assistant" for m in msgs)

    # 2. Pause endpoint cancels active chat turn even when Commander run_state is IDLE
    started_evt.clear()
    allow_finish_evt.clear()
    cancel_req: std_asyncio.Task[ChatExchangeResponse] = std_asyncio.create_task(
        post_message_fn(pid, chat_id, PostMessageRequest(content="cancel me", mode="agent"))
    )
    await started_evt.wait()
    pause_res = await pause_fn(pid)
    assert pause_res.ok is True
    assert pause_res.state == RunState.IDLE.value
    exchange = await cancel_req
    assert exchange.system_message is not None
    assert "TASK_CANCELLED" in exchange.system_message.content


def test_create_chat_accepts_empty_and_omitted_body(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """POST /api/projects/{pid}/chats accepts an empty JSON body or no body without 422."""
    pid = _create_project(db_session_factory, repo=tmp_path / "repo_empty_chat")
    client, _ = _simple_client(token_auth, db_session_factory, tmp_path)

    res_no_body = client.post(f"/api/projects/{pid}/chats", headers=HEADERS)
    assert res_no_body.status_code == 200
    assert res_no_body.json()["title"] == "New chat"

    res_empty_json = client.post(
        f"/api/projects/{pid}/chats", headers=HEADERS, json={}
    )
    assert res_empty_json.status_code == 200
    assert res_empty_json.json()["title"] == "New chat"


def test_build_context_token_cap_map_summary_and_root_dedup(tmp_path: Path) -> None:
    """_build_context enforces <=3500 tokens, includes key files/symbol map, and deduplicates root guides."""
    from app.api.chats import _build_context
    from app.memory.actor import UserActor
    from app.memory.context_builder import estimate_tokens

    repo = tmp_path / "ctx_repo"
    (repo / ".gladron_brain").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("# AGENTS\n- Rule from agents\n", encoding="utf-8")
    huge_tree = "\n".join(f"dir_{i}/file_{i}.py" for i in range(600))
    (repo / ".gladron_brain" / "PROJECT_ANALYSIS.md").write_text(
        "# Project Analysis\n\n- files: 600\n\n## Entry points\n- backend/app/main.py\n\n"
        "## Key architectural modules\n- backend/app/bootstrap.py (10 symbols)\n\n"
        f"## Code map\n- status: ok\n- nodes: 42\n- edges: 18\n\n"
        f"## Top-level tree (depth 2)\n```text\n{huge_tree}\n```\n",
        encoding="utf-8",
    )
    brain = BrainStore(tmp_path / "brain_ctx")
    brain.scaffold()
    brain.write_protected(
        "Rules.md",
        "# Rules\n- [AGENTS.md] Rule already loaded from AGENTS.md\n- Keep Brain check active\n"
        + ("- filler rule line\n" * 400),
        actor=UserActor(name="test", channel="api"),
    )

    ctx = _build_context(repo, brain, mode="agent")
    assert estimate_tokens(ctx) <= 3_500
    assert "## Key files & symbol map" in ctx
    assert "backend/app/main.py" in ctx
    assert "backend/app/bootstrap.py (10 symbols)" in ctx
    assert "Keep Brain check active" in ctx
    assert "Rule already loaded from AGENTS.md" not in ctx
    assert "AGENTS.md" in ctx


def test_chat_failure_records_error_event_to_flight_recorder(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Chat execution errors record persistent entries in FlightRecorder error ledger."""
    from app.core.flight_log import FlightRecorder

    log_dir = tmp_path / "flight_logs"
    recorder = FlightRecorder(log_dir=log_dir, session_id="sess-chat-err")
    try:
        repo = tmp_path / "err_repo"
        repo.mkdir(parents=True)
        pid = _create_project(db_session_factory, repo=repo)
        failing_provider = FakeProvider(
            "primary",
            error=RuntimeError("simulated crash during execution"),
        )
        router = _llm_router(
            db_session_factory,
            tmp_path,
            {"primary": failing_provider},
            {"chat": Route("primary", "model-err")},
        )
        app = create_app(
            settings=Settings(),
            token_auth=token_auth,
            routers=[
                build_chats_router(
                    token_auth=token_auth,
                    session_factory=db_session_factory,
                    router=router,
                    brain_for=lambda proj_id: BrainStore(tmp_path / "brains" / proj_id),
                    flight_recorder=recorder,
                )
            ],
        )
        with TestClient(app, base_url="http://127.0.0.1") as client:
            chats = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()
            chat_id = chats[0]["id"]
            resp = client.post(
                f"/api/projects/{pid}/chats/{chat_id}/messages",
                headers=HEADERS,
                json={"content": "trigger error", "mode": "agent"},
            )
            assert resp.status_code == 200
            assert resp.json()["system_message"] is not None

        events, unresolved, _total = recorder.list_error_events()
        assert unresolved >= 1
        assert len(events) >= 1
        assert events[0].category == "chat.execution"
    finally:
        recorder.close()


@pytest.mark.asyncio
async def test_cancel_chat_jobs_cancels_asyncio_tasks_even_when_cli_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cancel_chat_jobs must cancel registered asyncio tasks even if CLI processes were also cancelled."""
    import asyncio as std_asyncio

    import app.api.chats as chats_api
    from app.api.chats import (
        ChatExchangeResponse,
        _register_chat_job,
        _unregister_chat_job,
        cancel_chat_jobs,
    )

    started = std_asyncio.Event()
    cancelled = std_asyncio.Event()

    async def _blocking_turn() -> ChatExchangeResponse:
        started.set()
        try:
            await std_asyncio.sleep(30.0)
        except std_asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    task = std_asyncio.create_task(_blocking_turn())
    _register_chat_job("proj-x", "chat-1", task)
    task.add_done_callback(lambda done: _unregister_chat_job("proj-x", "chat-1", done))
    await started.wait()

    monkeypatch.setattr(chats_api, "cancel_cli_processes", lambda **_kwargs: 1)
    count = cancel_chat_jobs("proj-x", "chat-1")
    assert count == 1

    with pytest.raises(std_asyncio.CancelledError):
        await task
    assert cancelled.is_set()


def test_task_cancelled_error_skips_flight_recorder_while_gladron_error_records(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Intentional TaskCancelledError must NOT write to error ledger; other GladronError must."""
    from app.core.flight_log import FlightRecorder
    from app.llm.providers.antigravity_cli import TaskCancelledError
    from app.llm.types import LLMProviderDown

    log_dir = tmp_path / "flight_logs_cancel"
    recorder = FlightRecorder(log_dir=log_dir, session_id="sess-cancel-check")
    try:
        repo = tmp_path / "cancel_repo"
        repo.mkdir(parents=True)
        pid = _create_project(db_session_factory, repo=repo)

        # 1. TaskCancelledError -> halted system reply, ZERO error events
        cancelled_provider = FakeProvider(
            "primary",
            error=TaskCancelledError("Execution cancelled by user"),
        )
        router_cancel = _llm_router(
            db_session_factory,
            tmp_path / "cancel_case",
            {"primary": cancelled_provider},
            {"chat": Route("primary", "model-cancel")},
        )
        app_cancel = create_app(
            settings=Settings(),
            token_auth=token_auth,
            routers=[
                build_chats_router(
                    token_auth=token_auth,
                    session_factory=db_session_factory,
                    router=router_cancel,
                    brain_for=lambda proj_id: BrainStore(tmp_path / "brains" / proj_id),
                    flight_recorder=recorder,
                )
            ],
        )
        with TestClient(app_cancel, base_url="http://127.0.0.1") as client:
            chats = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()
            chat_id = chats[0]["id"]
            resp = client.post(
                f"/api/projects/{pid}/chats/{chat_id}/messages",
                headers=HEADERS,
                json={"content": "pause me", "mode": "agent"},
            )
            assert resp.status_code == 200
            assert resp.json()["system_message"] is not None

        events_after_cancel, unresolved_after_cancel, _ = recorder.list_error_events()
        assert unresolved_after_cancel == 0
        assert events_after_cancel == []

        # 2. Non-cancellation GladronError -> STILL records an error event
        down_provider = FakeProvider(
            "primary",
            error=LLMProviderDown("upstream unavailable"),
        )
        router_down = _llm_router(
            db_session_factory,
            tmp_path / "down_case",
            {"primary": down_provider},
            {"chat": Route("primary", "model-down")},
        )
        app_down = create_app(
            settings=Settings(),
            token_auth=token_auth,
            routers=[
                build_chats_router(
                    token_auth=token_auth,
                    session_factory=db_session_factory,
                    router=router_down,
                    brain_for=lambda proj_id: BrainStore(tmp_path / "brains" / proj_id),
                    flight_recorder=recorder,
                )
            ],
        )
        with TestClient(app_down, base_url="http://127.0.0.1") as client:
            chats = client.get(f"/api/projects/{pid}/chats", headers=HEADERS).json()
            chat_id = chats[0]["id"]
            resp2 = client.post(
                f"/api/projects/{pid}/chats/{chat_id}/messages",
                headers=HEADERS,
                json={"content": "trigger provider down", "mode": "agent"},
            )
            assert resp2.status_code == 200
            assert resp2.json()["system_message"] is not None

        events_after_err, unresolved_after_err, _ = recorder.list_error_events()
        assert unresolved_after_err == 1
        assert len(events_after_err) == 1
        assert events_after_err[0].category == "chat.execution"
    finally:
        recorder.close()


def test_build_context_merges_repo_rules_and_conventions_when_internal_empty(
    tmp_path: Path,
) -> None:
    """Repo .gladron_brain/Rules.md & CONVENTIONS.md are injected even if internal brain is empty."""
    from app.api.chats import CONTEXT_TOKEN_CAP, _build_context
    from app.memory.context_builder import estimate_tokens

    repo = tmp_path / "repo"
    (repo / ".gladron_brain").mkdir(parents=True)
    (repo / ".gladron_brain" / "Rules.md").write_text(
        "# Rules\n\n"
        "- [output] Keep final responses under 200 characters.\n"
        "- [policy.toml] binary_only_python = true\n",
        encoding="utf-8",
    )
    (repo / ".gladron_brain" / "CONVENTIONS.md").write_text(
        "# Conventions\n\n- Languages: Python (42)\n- Verify gates: pytest, ruff check\n",
        encoding="utf-8",
    )

    brain = BrainStore(tmp_path / "internal_brain")
    brain.scaffold()
    assert brain.read_text("Rules.md").strip() == "# Rules"

    ctx = _build_context(repo, brain, mode="agent")
    assert estimate_tokens(ctx) <= CONTEXT_TOKEN_CAP
    assert "## Active rules" in ctx
    assert "Keep final responses under 200 characters." in ctx
    assert "binary_only_python = true" in ctx
    assert "## Project conventions" in ctx
    assert "Verify gates: pytest, ruff check" in ctx


def test_build_context_includes_live_graph_report_within_budget(tmp_path: Path) -> None:
    """Live GRAPH_REPORT.md and CodeMapState summary supersede stale PROJECT_ANALYSIS map stats."""
    from app.api.chats import CONTEXT_TOKEN_CAP, _build_context
    from app.memory.context_builder import estimate_tokens

    repo = tmp_path / "repo"
    (repo / ".gladron_brain").mkdir(parents=True)
    (repo / "graphify-out").mkdir(parents=True)
    (repo / ".gladron_brain" / "PROJECT_ANALYSIS.md").write_text(
        "# Project Analysis\n\n- files: 100\n\n"
        "## Entry points\n- backend/app/main.py\n\n"
        "## Code map\n- status: ok\n- provider: builtin\n- nodes: 5\n",
        encoding="utf-8",
    )
    (repo / "graphify-out" / "GRAPH_REPORT.md").write_text(
        "# Graph Report\n\nTop god nodes:\n- `bootstrap.build_runtime` (degree 48)\n"
        + ("- detail line about module topology\n" * 200),
        encoding="utf-8",
    )

    brain = BrainStore(tmp_path / "internal_brain")
    brain.scaffold()

    ctx = _build_context(
        repo,
        brain,
        mode="agent",
        live_codemap_summary="- provider: graphify\n- status: ok\n- nodes: 7000",
    )
    assert estimate_tokens(ctx) <= CONTEXT_TOKEN_CAP
    assert "## Live code map" in ctx
    assert "- provider: graphify" in ctx
    assert "bootstrap.build_runtime" in ctx
    assert "- provider: builtin" not in ctx
    assert "backend/app/main.py" in ctx


def test_build_context_deduplicates_conventions_compacts_tree_and_fits_compact_budget(
    tmp_path: Path,
) -> None:
    """_build_context omits redundant conventions, compacts depth-2 trees, and stays <=500 tokens."""
    from app.api.chats import _build_context
    from app.memory.context_builder import estimate_tokens

    repo = tmp_path / "compact_repo"
    (repo / ".gladron_brain").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    (repo / "CLAUDE.md").write_text("# CLAUDE\n", encoding="utf-8")
    (repo / ".gladron_brain" / "Rules.md").write_text(
        "# Rules\n\n"
        "- Repository rule authorities: AGENTS.md, CLAUDE.md, policy.toml\n"
        "- [AGENTS.md] F1 One micro-prompt\n"
        "- [policy.toml] binary_only_python = true\n"
        "- [output] Keep responses under 200 characters.\n\n"
        "## Verification commands\n"
        "- `pytest`\n"
        "- `ruff check`\n"
        "- `mypy --strict`\n",
        encoding="utf-8",
    )
    (repo / ".gladron_brain" / "CONVENTIONS.md").write_text(
        "# Conventions\n\n"
        "- Languages: Python (415), TypeScript (78)\n"
        "- Manifests: backend/pyproject.toml, frontend/package.json\n"
        "- Entry points: backend/app/main.py, frontend/src/App.tsx\n"
        "- Test frameworks: pytest, vitest\n"
        "- Verify gates: pytest, ruff check, mypy --strict\n",
        encoding="utf-8",
    )
    depth2_lines = [
        "backend/",
        "  app/",
        "  tests/",
        "frontend/",
        "  src/",
        "scripts/",
        *[f"  demo_script_{i}.py" for i in range(60)],
        "spikes/",
        *[f"  s{i:02d}_probe.py" for i in range(60)],
        "README.md",
        "AGENTS.md",
    ]
    (repo / ".gladron_brain" / "PROJECT_ANALYSIS.md").write_text(
        "# Project Analysis\n\n"
        f"- repository: {repo}\n"
        "- analyzed_at: 2026-11-20T00:00:00Z\n"
        "- files: 1100\n"
        "- size_bytes: 20000000\n"
        "- truncated: no\n"
        "- git: yes\n\n"
        "## Languages\n\n- Python: 415\n- TypeScript: 78\n\n"
        "## Manifests\n\n- backend/pyproject.toml\n- frontend/package.json\n\n"
        "## Top-level tree (depth 2)\n\n```text\n"
        + "\n".join(depth2_lines)
        + "\n```\n\n"
        "## Entry points\n\n- backend/app/main.py\n- frontend/src/App.tsx\n\n"
        "## Test frameworks\n\n- pytest\n- vitest\n\n"
        "## Key architectural modules\n\n"
        "- backend/app/main.py (3 symbols)\n"
        "- frontend/src/App.tsx (6 symbols)\n"
        "- backend/app/memory/brain_store.py (24 symbols)\n"
        "- backend/app/core/config.py (18 symbols)\n",
        encoding="utf-8",
    )

    brain = BrainStore(tmp_path / "internal_brain")
    brain.scaffold()

    ctx = _build_context(
        repo,
        brain,
        mode="agent",
        live_codemap_summary=(
            "- provider: builtin | status: ok | commit: abc123def456\n"
            "- nodes: 6778 | edges: 15569 | languages: python, typescript"
        ),
    )
    assert estimate_tokens(ctx) <= 500
    assert "## Project conventions" not in ctx
    assert "Keep responses under 200 characters." in ctx
    assert "binary_only_python = true" in ctx
    assert "Verification commands: pytest, ruff check, mypy --strict" in ctx
    assert "backend/app/main.py" in ctx
    assert "backend/app/memory/brain_store.py (24 symbols)" in ctx
    assert "- Top-level dirs: backend/, frontend/, scripts/, spikes/" in ctx
    assert "demo_script_0.py" not in ctx
    assert "s00_probe.py" not in ctx
    assert "provider: builtin" in ctx

    # Unique custom convention lines are still retained when present.
    (repo / ".gladron_brain" / "CONVENTIONS.md").write_text(
        "# Conventions\n\n"
        "- Languages: Python (415), TypeScript (78)\n"
        "- Verify gates: pytest, ruff check, mypy --strict\n"
        "- Always prefer pure helper functions in API routers.\n",
        encoding="utf-8",
    )
    ctx_with_custom = _build_context(repo, brain, mode="agent")
    assert "## Project conventions" in ctx_with_custom
    assert "Always prefer pure helper functions in API routers." in ctx_with_custom
    assert "- Languages: Python (415)" not in ctx_with_custom
    assert "- Verify gates:" not in ctx_with_custom


def test_history_messages_keeps_last_6_verbatim_and_compacts_older_turns(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """_history_messages preserves the last 6 turns verbatim and compacts older turns <=4000 tokens."""
    from app.api.chats import HISTORY_TOKEN_CAP, HISTORY_VERBATIM_TURNS, _history_messages
    from app.db.models_chat import ChatSession
    from app.memory.context_builder import estimate_tokens

    assert HISTORY_TOKEN_CAP == 4_000
    assert HISTORY_VERBATIM_TURNS == 6

    pid = _create_project(db_session_factory, repo=tmp_path / "repo_hist")
    base = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
    long_code = "\n".join(f"    value_{i} = {i} * 2" for i in range(40))
    recent_code = "\n".join(f"    recent_{i} = {i}" for i in range(12))

    with session_scope(db_session_factory) as session:
        chat = ChatSession(project_id=pid, title="Long chat")
        session.add(chat)
        session.flush()
        chat_id = chat.id

        # 4 older turns (indices 0..3) + 6 recent turns (indices 4..9) = 10 turns total
        for idx in range(10):
            role = "user" if idx % 2 == 0 else "assistant"
            if idx < 4:
                content = (
                    f"Decision {idx}: use SQLite WAL mode.\n\n"
                    f"```python\ndef older_fn_{idx}() -> None:\n{long_code}\n```\n\n"
                    f"Summary {idx}: verified."
                )
            else:
                content = (
                    f"Recent turn {idx} context.\n\n"
                    f"```python\ndef recent_fn_{idx}() -> None:\n{recent_code}\n```"
                )
            session.add(
                ChatMessage(
                    id=f"msg-{idx:02d}",
                    session_id=chat_id,
                    project_id=pid,
                    role=role,
                    content=content,
                    created_at=base + timedelta(minutes=idx),
                    updated_at=base + timedelta(minutes=idx),
                )
            )
        session.flush()

        history = _history_messages(session, chat_id)

    assert len(history) == 10
    total_tokens = sum(estimate_tokens(text) for _role, text in history)
    assert total_tokens <= HISTORY_TOKEN_CAP

    # Older 4 turns: core decisions kept, long fenced code blocks collapsed
    for idx in range(4):
        _role, text = history[idx]
        assert f"Decision {idx}: use SQLite WAL mode." in text
        assert "[observation masked — " in text
        assert f"def older_fn_{idx}" not in text

    # Most recent 6 turns: kept completely verbatim including full code blocks
    for idx in range(4, 10):
        _role, text = history[idx]
        assert f"Recent turn {idx} context." in text
        assert f"def recent_fn_{idx}() -> None:" in text
        assert "recent_11 = 11" in text
        assert "lines omitted" not in text
