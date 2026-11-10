"""Tests for the project chat API, grounding budgets, fallback, and registration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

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


def test_quota_fallback_marks_used_fallback(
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
    assistant = response.json()["assistant_message"]
    assert assistant["content"] == "fallback answer"
    assert assistant["used_fallback"] is True
    assert assistant["provider"] == "fallback"
    assert assistant["model"] == "model-b"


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
