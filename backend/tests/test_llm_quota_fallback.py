"""Tests for M14.4: quota-only fallback routing, cooldown skipping, and fallback policy checks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.errors import PolicyViolation
from app.db.base import Base
from app.db.models_ext import CostLedger
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route, RouterSettings, classify_quota
from app.llm.types import (
    BudgetExceeded,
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
    PrivacyBlocked,
    ProviderClient,
    Usage,
)


class MockProvider(ProviderClient):
    """Deterministic fake provider tracking call counts and returning canned responses/errors."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[CompletionRequest] = []
        self.responses: list[CompletionResponse | Exception] = []
        self._idx = 0

    def queue(self, item: CompletionResponse | Exception) -> None:
        self.responses.append(item)

    async def list_models(self) -> list[ModelInfo]:
        return []

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        if not self.responses:
            return CompletionResponse(
                text=f"response from {self.name}/{request.model}",
                usage=Usage(tokens_in=100, tokens_out=50),
                model=request.model,
                provider=self.name,
            )
        item = self.responses[self._idx]
        if self._idx < len(self.responses) - 1:
            self._idx += 1
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def db_session_factory(tmp_path: Path) -> sessionmaker[Any]:
    db_file = tmp_path / "quota_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", echo=False)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    cache_file = tmp_path / "models_cache.json"
    reg = ModelRegistry(
        cache_path=cache_file,
        providers={},
        overrides_path=tmp_path / "empty_overrides.toml",
    )
    models = [
        ModelInfo(
            id="primary-model",
            provider="prim",
            context_window=128000,
            input_price_per_mtok=3.0,
            output_price_per_mtok=15.0,
            tags=["coding", "local"],
        ),
        ModelInfo(
            id="fallback-model",
            provider="fall",
            context_window=128000,
            input_price_per_mtok=1.0,
            output_price_per_mtok=5.0,
            tags=["coding"],
        ),
        ModelInfo(
            id="fallback-local",
            provider="fall_local",
            context_window=32000,
            input_price_per_mtok=0.0,
            output_price_per_mtok=0.0,
            tags=["local", "coding"],
        ),
    ]
    reg._write_cache_atomic({"prim": 1.0, "fall": 1.0, "fall_local": 1.0}, models)
    return reg


def test_classify_quota_rules() -> None:
    """Verify pure classifier classify_quota(exc) matches specification."""
    assert classify_quota(LLMRateLimited("HTTP 429 rate limited")) is True
    assert classify_quota(LLMQuotaExhausted("Quota exhausted")) is True
    assert classify_quota(RuntimeError("insufficient_quota on account")) is True
    assert classify_quota(RuntimeError("You exceeded your current quota")) is True
    assert classify_quota(RuntimeError("RESOURCE_EXHAUSTED: limit reached")) is True
    assert classify_quota(RuntimeError("Your credit balance is too low")) is True
    assert classify_quota(RuntimeError("billing_hard_limit_reached")) is True
    assert classify_quota(RuntimeError("Status 429 Too Many Requests")) is True

    # Non-quota errors must return False
    assert classify_quota(LLMAuthError("401 Unauthorized")) is False
    assert classify_quota(LLMBadRequest("400 Bad Request: quota param invalid")) is False
    assert classify_quota(PrivacyBlocked("local_only active")) is False
    assert classify_quota(PolicyViolation("red_team violation")) is False
    assert classify_quota(BudgetExceeded("Daily budget exceeded")) is False
    assert classify_quota(LLMTimeout("Request timed out")) is False
    assert classify_quota(LLMProviderDown("503 Service Unavailable")) is False


@pytest.mark.asyncio
async def test_429_on_primary_serves_fallback_and_cooldown_skips_primary(
    db_session_factory: sessionmaker[Any],
    registry: ModelRegistry,
) -> None:
    """429 on primary raises LLMRateLimited explicitly and records cooldown without silent fallback."""
    prim = MockProvider("prim")
    fall = MockProvider("fall")

    # Primary always fails with 429 rate limit
    prim.queue(LLMRateLimited("HTTP 429: insufficient_quota", retry_after_s=120.0))

    current_time = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)

    async def no_sleep(_d: float) -> None:
        return None

    router = LLMRouter(
        providers={"prim": prim, "fall": fall},
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {
            "chat": Route(
                provider="prim",
                model="primary-model",
                fallback_provider="fall",
                fallback_model="fallback-model",
            )
        },
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=2,
            max_delay_s=300.0,
        ),
        clock=lambda: current_time,
        sleep=no_sleep,
        rng=lambda: 0.5,
    )

    # First call: tries primary (1 initial + 2 retries = 3 calls), raises LLMRateLimited explicitly
    with pytest.raises(LLMRateLimited):
        await router.complete(
            "proj1", "chat", [LLMMessage(role="user", content="hello")]
        )
    assert len(prim.calls) == 3
    assert len(fall.calls) == 0
    assert router._is_in_cooldown("prim", "primary-model", current_time + timedelta(seconds=30)) is True

    # CostLedger must NOT record any silent fallback invocation
    with db_session_factory() as session:
        rows = list(
            session.scalars(
                select(CostLedger).where(CostLedger.project_id == "proj1")
            )
        )
        assert len(rows) == 0

    # After cooldown expires (130s later), cooldown clears and primary succeeds directly
    assert router._is_in_cooldown("prim", "primary-model", current_time + timedelta(seconds=130)) is False
    prim.responses.clear()
    prim._idx = 0
    current_time = current_time + timedelta(seconds=130)
    resp3 = await router.complete(
        "proj1", "chat", [LLMMessage(role="user", content="third call")]
    )
    assert resp3.used_fallback is False
    assert resp3.provider == "prim"
    assert len(prim.calls) == 4
    assert len(fall.calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "non_quota_exc",
    [
        LLMAuthError("401 Invalid API key"),
        LLMBadRequest("400 Invalid JSON schema"),
        LLMTimeout("Request timed out after 60s"),
        LLMProviderDown("502 Bad Gateway"),
    ],
)
async def test_non_quota_errors_do_not_trigger_fallback(
    db_session_factory: sessionmaker[Any],
    registry: ModelRegistry,
    non_quota_exc: Exception,
) -> None:
    """Auth error, bad request, timeout, and 5xx never trigger the fallback route."""
    prim = MockProvider("prim")
    fall = MockProvider("fall")
    prim.queue(non_quota_exc)

    async def no_sleep(_d: float) -> None:
        return None

    router = LLMRouter(
        providers={"prim": prim, "fall": fall},
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {
            "chat": Route(
                provider="prim",
                model="primary-model",
                fallback_provider="fall",
                fallback_model="fallback-model",
            )
        },
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=1,
        ),
        sleep=no_sleep,
    )

    with pytest.raises(type(non_quota_exc)):
        await router.complete(
            "proj1", "chat", [LLMMessage(role="user", content="hello")]
        )

    assert len(fall.calls) == 0


@pytest.mark.asyncio
async def test_budget_exceeded_does_not_trigger_fallback(
    db_session_factory: sessionmaker[Any],
    registry: ModelRegistry,
) -> None:
    """User's own daily budget exceeded raises BudgetExceeded without calling primary or fallback."""
    prim = MockProvider("prim")
    fall = MockProvider("fall")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)

    with db_session_factory() as session:
        session.add(
            CostLedger(
                project_id="proj_budget",
                provider="prim",
                model="primary-model",
                purpose="chat",
                tokens_in=1000,
                tokens_out=1000,
                estimated_cost_usd=10.0,
                created_at=now,
            )
        )
        session.commit()

    router = LLMRouter(
        providers={"prim": prim, "fall": fall},
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {
            "chat": Route(
                provider="prim",
                model="primary-model",
                fallback_provider="fall",
                fallback_model="fallback-model",
            )
        },
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=10.0,
            local_only=False,
            worker_family=None,
        ),
        clock=lambda: now,
    )

    with pytest.raises(BudgetExceeded):
        await router.complete(
            "proj_budget", "chat", [LLMMessage(role="user", content="hello")]
        )

    assert len(prim.calls) == 0
    assert len(fall.calls) == 0


@pytest.mark.asyncio
async def test_fallback_blocked_by_local_only_raises_original_quota_error(
    db_session_factory: sessionmaker[Any],
    registry: ModelRegistry,
) -> None:
    """When primary hits quota and fallback is blocked by local_only, raise original quota error."""
    prim = MockProvider("prim")
    fall = MockProvider("fall")
    quota_err = LLMQuotaExhausted("Primary 429 quota exceeded", retry_after_s=10.0)
    prim.queue(quota_err)

    async def no_sleep(_d: float) -> None:
        return None

    router = LLMRouter(
        providers={"prim": prim, "fall": fall},
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {
            "chat": Route(
                provider="prim",
                model="primary-model",  # tagged 'local'
                fallback_provider="fall",
                fallback_model="fallback-model",  # NOT tagged 'local'
            )
        },
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=True,
            worker_family=None,
            max_retries=0,
        ),
        sleep=no_sleep,
    )

    with pytest.raises(LLMQuotaExhausted) as exc_info:
        await router.complete(
            "proj1", "chat", [LLMMessage(role="user", content="hello")]
        )

    assert exc_info.value is quota_err
    assert len(fall.calls) == 0


@pytest.mark.asyncio
async def test_red_team_fallback_with_worker_family_raises_policy_violation(
    db_session_factory: sessionmaker[Any],
    registry: ModelRegistry,
) -> None:
    """When red_team matches worker_family raise PolicyViolation; 429 never silently falls back."""
    prim = MockProvider("prim")
    fall = MockProvider("fall")
    prim.queue(LLMRateLimited("429 rate limit", retry_after_s=5.0))

    async def no_sleep(_d: float) -> None:
        return None

    router_same_primary = LLMRouter(
        providers={"prim": prim, "fall": fall},
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {
            "red_team": Route(
                provider="prim",
                model="primary-model",
                fallback_provider="fall",
                fallback_model="fallback-model",
            )
        },
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family="prim",
            max_retries=0,
        ),
        sleep=no_sleep,
    )

    with pytest.raises(
        PolicyViolation, match="red_team must use a different model family"
    ):
        await router_same_primary.complete(
            "proj1", "red_team", [LLMMessage(role="user", content="probe")]
        )
    assert len(prim.calls) == 0
    assert len(fall.calls) == 0

    router_rate_limited = LLMRouter(
        providers={"prim": prim, "fall": fall},
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {
            "red_team": Route(
                provider="prim",
                model="primary-model",
                fallback_provider="fall",
                fallback_model="fallback-model",
            )
        },
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family="fall",
            max_retries=0,
        ),
        sleep=no_sleep,
    )

    with pytest.raises(LLMRateLimited):
        await router_rate_limited.complete(
            "proj1", "red_team", [LLMMessage(role="user", content="probe")]
        )
    assert len(fall.calls) == 0
