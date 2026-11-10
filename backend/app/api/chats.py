"""Project-scoped chat API: session CRUD, message history, and grounded completions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, Protocol, cast

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.errors import ConfigError, GladronError, NotFoundError, ValidationFailure
from app.core.ids import to_iso_z
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel
from app.db import models_core
from app.db.models_chat import ChatMessage, ChatSession
from app.db.session import session_scope
from app.llm.types import (
    CompletionResponse,
    LLMAuthError,
    LLMMessage,
    PrivacyBlocked,
    Purpose,
    Role,
)
from app.memory.brain_store import BrainStore
from app.memory.context_builder import estimate_tokens

__all__ = [
    "ChatCompleter",
    "ChatExchangeResponse",
    "ChatSummary",
    "CreateChatRequest",
    "DeleteChatResponse",
    "MessageView",
    "PostMessageRequest",
    "RenameChatRequest",
    "build_chats_router",
]

DEFAULT_CHAT_TITLE: Final[str] = "New chat"
FIRST_CHAT_TITLE: Final[str] = "Chat 1"
MAX_CONTENT_CHARS: Final[int] = 32_000
MAX_CONTEXT_FILE_CHARS: Final[int] = 200_000
MAX_HISTORY_ROWS: Final[int] = 500
CONTEXT_TOKEN_CAP: Final[int] = 6_000
CONTEXT_SOURCE_TOKEN_CAP: Final[int] = 3_000
HISTORY_TOKEN_CAP: Final[int] = 12_000
DEFAULT_PAGE_LIMIT: Final[int] = 50
MAX_PAGE_LIMIT: Final[int] = 200
ANALYSIS_REL: Final[str] = "PROJECT_ANALYSIS.md"
ANALYSIS_DIR: Final[str] = ".gladron_brain"
TITLE_MAX_CHARS: Final[int] = 60

NO_ROUTE_INSTRUCTION: Final[str] = (
    "No model is configured for this project. "
    "Configure this project's model in Settings \u2192 Models, then send the message again."
)
AUTH_INSTRUCTION: Final[str] = (
    "The configured provider key is missing or invalid. "
    "Add a valid key in Settings \u2192 Models, then send the message again."
)
PRIVACY_INSTRUCTION: Final[str] = (
    "Privacy policy blocked this request. "
    "Choose a permitted or local model in Settings \u2192 Models, then send the message again."
)

_PREAMBLE: Final[str] = (
    "You are Gladron's project assistant. Answer using the project context below. "
    "If the context is insufficient, say so plainly."
)
_TRUNCATION_MARKER: Final[str] = "\n[... context truncated to fit the budget ...]"


class ChatCompleter(Protocol):
    """Structural subset of `LLMRouter` used for chat completions."""

    async def complete(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int = 1000,
    ) -> CompletionResponse: ...


class ChatSummary(FrozenModel):
    id: str
    title: str
    provider: str | None
    model: str | None
    created_at: str
    updated_at: str


class MessageView(FrozenModel):
    id: str
    role: str
    content: str
    provider: str | None
    model: str | None
    used_fallback: bool
    tokens_in: int
    tokens_out: int
    created_at: str


class CreateChatRequest(FrozenModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)


class RenameChatRequest(FrozenModel):
    title: str = Field(min_length=1, max_length=120)


class DeleteChatResponse(FrozenModel):
    deleted: bool


class PostMessageRequest(FrozenModel):
    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)


class ChatExchangeResponse(FrozenModel):
    user_message: MessageView
    assistant_message: MessageView | None = None
    system_message: MessageView | None = None


def _chat_summary(chat: ChatSession) -> ChatSummary:
    return ChatSummary(
        id=chat.id,
        title=chat.title,
        provider=chat.provider,
        model=chat.model,
        created_at=to_iso_z(chat.created_at),
        updated_at=to_iso_z(chat.updated_at),
    )


def _message_view(message: ChatMessage) -> MessageView:
    return MessageView(
        id=message.id,
        role=message.role,
        content=message.content,
        provider=message.provider,
        model=message.model,
        used_fallback=message.used_fallback,
        tokens_in=message.tokens_in,
        tokens_out=message.tokens_out,
        created_at=to_iso_z(message.created_at),
    )


def _cap_tokens(text: str, cap: int) -> str:
    """Trim text to at most `cap` estimated tokens, appending a visible marker."""
    if estimate_tokens(text) <= cap:
        return text
    max_chars = max(0, cap * 4 - len(_TRUNCATION_MARKER))
    return text[:max_chars] + _TRUNCATION_MARKER


def _read_optional_text(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(MAX_CONTEXT_FILE_CHARS)
    except OSError:
        return ""


def _build_context(repo_path: Path, brain: BrainStore) -> str:
    """Compose the compact Rules.md + PROJECT_ANALYSIS.md context within 6k tokens."""
    sections: list[str] = [_PREAMBLE]
    try:
        rules = brain.read_text("Rules.md")
    except GladronError:
        rules = ""
    if rules.strip():
        sections.append("## Project rules\n" + _cap_tokens(rules, CONTEXT_SOURCE_TOKEN_CAP))

    analysis = _read_optional_text(repo_path / ANALYSIS_DIR / ANALYSIS_REL)
    if analysis.strip():
        sections.append(
            "## Project analysis\n" + _cap_tokens(analysis, CONTEXT_SOURCE_TOKEN_CAP)
        )
    return _cap_tokens("\n\n".join(sections), CONTEXT_TOKEN_CAP)


def _auto_title(content: str) -> str:
    lines = content.splitlines()
    first_line = lines[0] if lines else content
    cleaned = " ".join(first_line.split())
    return cleaned[:TITLE_MAX_CHARS] or DEFAULT_CHAT_TITLE


def _history_messages(session: Session, chat_id: str) -> list[tuple[str, str]]:
    """Return the newest conversation turns (oldest first) within the token budget."""
    rows = session.scalars(
        select(ChatMessage)
        .where(
            ChatMessage.session_id == chat_id,
            ChatMessage.role.in_(("user", "assistant")),
        )
        .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .limit(MAX_HISTORY_ROWS)
    ).all()

    selected: list[ChatMessage] = []
    total = 0
    for row in rows:
        cost = estimate_tokens(row.content)
        if selected and total + cost > HISTORY_TOKEN_CAP:
            break
        selected.append(row)
        total += cost
    return [(row.role, row.content) for row in reversed(selected)]


def build_chats_router(
    *,
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
    router: ChatCompleter,
    brain_for: Callable[[str], BrainStore],
) -> APIRouter:
    """Build the authenticated project chat router."""
    brain_factory = brain_for

    api_router = APIRouter(
        prefix="/api/projects/{pid}/chats",
        tags=["chats"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    def _require_project(session: Session, pid: str) -> models_core.Project:
        project = session.get(models_core.Project, pid)
        if project is None:
            raise NotFoundError(f"project '{pid}' not found")
        return project

    def _require_chat(session: Session, pid: str, chat_id: str) -> ChatSession:
        chat = session.get(ChatSession, chat_id)
        if chat is None or chat.project_id != pid:
            raise NotFoundError(f"chat '{chat_id}' not found in project '{pid}'")
        return chat

    def _ensure_first_chat(session: Session, project: models_core.Project) -> ChatSession:
        existing = session.scalars(
            select(ChatSession)
            .where(ChatSession.project_id == project.id)
            .order_by(ChatSession.created_at.asc(), ChatSession.id.asc())
            .limit(1)
        ).first()
        if existing is not None:
            return existing
        chat = ChatSession(project_id=project.id, title=FIRST_CHAT_TITLE)
        session.add(chat)
        session.flush()
        return chat

    def _list_chats(session: Session, project: models_core.Project) -> list[ChatSession]:
        return list(
            session.scalars(
                select(ChatSession)
                .where(ChatSession.project_id == project.id)
                .order_by(ChatSession.created_at.asc(), ChatSession.id.asc())
            ).all()
        )

    @api_router.get("", response_model=list[ChatSummary])
    def list_chats(pid: str) -> list[ChatSummary]:
        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            _ensure_first_chat(session, project)
            return [_chat_summary(chat) for chat in _list_chats(session, project)]

    @api_router.post("", response_model=ChatSummary)
    def create_chat(pid: str, body: CreateChatRequest) -> ChatSummary:
        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            chat = ChatSession(
                project_id=project.id,
                title=body.title or DEFAULT_CHAT_TITLE,
            )
            session.add(chat)
            session.flush()
            return _chat_summary(chat)

    @api_router.patch("/{chat_id}", response_model=ChatSummary)
    def rename_chat(pid: str, chat_id: str, body: RenameChatRequest) -> ChatSummary:
        with session_scope(session_factory) as session:
            _require_project(session, pid)
            chat = _require_chat(session, pid, chat_id)
            chat.title = body.title
            session.flush()
            return _chat_summary(chat)

    @api_router.delete("/{chat_id}", response_model=DeleteChatResponse)
    def delete_chat(pid: str, chat_id: str) -> DeleteChatResponse:
        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            chat = _require_chat(session, pid, chat_id)
            session.delete(chat)
            session.flush()
            if not _list_chats(session, project):
                session.add(ChatSession(project_id=project.id, title=FIRST_CHAT_TITLE))
                session.flush()
            return DeleteChatResponse(deleted=True)

    @api_router.get("/{chat_id}/messages", response_model=list[MessageView])
    def list_messages(
        pid: str,
        chat_id: str,
        before: str | None = Query(default=None),
        limit: int = Query(default=DEFAULT_PAGE_LIMIT),
    ) -> list[MessageView]:
        clamped = min(max(limit, 1), MAX_PAGE_LIMIT)
        with session_scope(session_factory) as session:
            _require_project(session, pid)
            _require_chat(session, pid, chat_id)

            statement = select(ChatMessage).where(ChatMessage.session_id == chat_id)
            if before is not None:
                cursor = session.get(ChatMessage, before)
                if cursor is None or cursor.session_id != chat_id:
                    raise NotFoundError(f"message '{before}' not found in chat '{chat_id}'")
                statement = statement.where(
                    or_(
                        ChatMessage.created_at < cursor.created_at,
                        and_(
                            ChatMessage.created_at == cursor.created_at,
                            ChatMessage.id < cursor.id,
                        ),
                    )
                )
            rows = session.scalars(
                statement.order_by(
                    ChatMessage.created_at.desc(), ChatMessage.id.desc()
                ).limit(clamped)
            ).all()
            return [_message_view(row) for row in reversed(list(rows))]

    @api_router.post("/{chat_id}/messages", response_model=ChatExchangeResponse)
    async def post_message(
        pid: str,
        chat_id: str,
        body: PostMessageRequest,
    ) -> ChatExchangeResponse:
        content = body.content
        if not content.strip():
            raise ValidationFailure("message content must not be blank")

        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            chat = _require_chat(session, pid, chat_id)

            prior_user_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(ChatMessage)
                    .where(
                        ChatMessage.session_id == chat_id,
                        ChatMessage.role == "user",
                    )
                )
                or 0
            )

            user_message = ChatMessage(
                session_id=chat_id,
                project_id=pid,
                role="user",
                content=content,
            )
            session.add(user_message)

            if prior_user_count == 0 and chat.title in (DEFAULT_CHAT_TITLE, FIRST_CHAT_TITLE):
                chat.title = _auto_title(content)

            session.flush()
            history = _history_messages(session, chat_id)
            user_view = _message_view(user_message)
            repo_path = Path(project.target_repo_path)

        context = await asyncio.to_thread(_build_context, repo_path, brain_factory(pid))

        llm_messages: list[LLMMessage] = []
        if context.strip():
            llm_messages.append(LLMMessage(role="system", content=context))
        llm_messages.extend(
            LLMMessage(role=cast(Role, role), content=text) for role, text in history
        )

        try:
            response = await router.complete(pid, "chat", llm_messages, max_tokens=1000)
        except ConfigError:
            return _store_system_reply(pid, chat_id, user_view, NO_ROUTE_INSTRUCTION)
        except LLMAuthError:
            return _store_system_reply(pid, chat_id, user_view, AUTH_INSTRUCTION)
        except PrivacyBlocked:
            return _store_system_reply(pid, chat_id, user_view, PRIVACY_INSTRUCTION)

        with session_scope(session_factory) as session:
            chat = _require_chat(session, pid, chat_id)
            assistant = ChatMessage(
                session_id=chat_id,
                project_id=pid,
                role="assistant",
                content=response.text,
                provider=response.provider,
                model=response.model,
                used_fallback=response.used_fallback,
                tokens_in=response.usage.tokens_in,
                tokens_out=response.usage.tokens_out,
            )
            session.add(assistant)
            chat.provider = response.provider
            chat.model = response.model
            session.flush()
            return ChatExchangeResponse(
                user_message=user_view,
                assistant_message=_message_view(assistant),
            )

    def _store_system_reply(
        pid: str,
        chat_id: str,
        user_view: MessageView,
        instruction: str,
    ) -> ChatExchangeResponse:
        with session_scope(session_factory) as session:
            system_message = ChatMessage(
                session_id=chat_id,
                project_id=pid,
                role="system",
                content=instruction,
            )
            session.add(system_message)
            session.flush()
            return ChatExchangeResponse(
                user_message=user_view,
                assistant_message=None,
                system_message=_message_view(system_message),
            )

    return api_router
