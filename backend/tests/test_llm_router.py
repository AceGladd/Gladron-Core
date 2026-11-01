"""Unit and integration tests for LLMRouter, routing policies, retries, and structured extraction."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.errors import ConfigError, PolicyViolation, ValidationFailure
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route, RouterLLMClient, RouterSettings
from app.llm.types import (
    BudgetExceeded,
    CompletionRequest,
    CompletionResponse,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMRateLimited,
    ModelInfo,
    PrivacyBlocked,
    ProviderClient,
    Usage,
)


class MockProvider(ProviderClient):
    """Mock provider with call tracking, canned responses, and configurable error sequences."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[CompletionRequest] = []
        self.responses: list[CompletionResponse | Exception] = []
        self._resp_idx = 0

    def queue_response(self, resp_or_exc: CompletionResponse | Exception) -> None:
        self.responses.append(resp_or_exc)

    async def list_models(self) -> list[ModelInfo]:
        return []

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        if not self.responses:
            return CompletionResponse(
                text="default mock response",
                usage=Usage(tokens_in=100, tokens_out=50),
                model=request.model,
                provider=self.name,
            )

        resp = self.responses[self._resp_idx]
        if self._resp_idx < len(self.responses) - 1:
            self._resp_idx += 1

        if isinstance(resp, Exception):
            raise resp
        return resp


@pytest.fixture
def db_session_factory(tmp_path: Path) -> sessionmaker[Any]:
    """Provide a file-backed SQLite database fixture with initialized schema."""
    db_file = tmp_path / "test_router.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", echo=False)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture
def sample_registry(tmp_path: Path) -> ModelRegistry:
    """Provide a ModelRegistry pre-populated with test models and tags."""
    cache_file = tmp_path / "models_cache.json"
    registry = ModelRegistry(cache_path=cache_file, providers={})

    # Manually populate cache with test models
    models = [
        ModelInfo(
            id="model-local-1",
            provider="localprov",
            context_window=8192,
            tags=["local"],
        ),
        ModelInfo(
            id="model-cloud-1",
            provider="cloudprov",
            context_window=32000,
            input_price_per_mtok=2.0,
            output_price_per_mtok=10.0,
            tags=["coding"],
        ),
        ModelInfo(
            id="model-free-1",
            provider="freeprov",
            context_window=16000,
            tags=["free_tier_may_train"],
        ),
        ModelInfo(
            id="model-unknown-price",
            provider="cloudprov",
            context_window=4000,
            tags=[],
        ),
    ]
    registry._write_cache_atomic({"localprov": 1.0, "cloudprov": 1.0, "freeprov": 1.0}, models)
    return registry


# ---------------------------------------------------------------------------
# Route resolution & Policy tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_route_resolution_and_missing_route(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify route resolution to provider/model and error on unconfigured purpose or provider."""
    p_cloud = MockProvider("cloudprov")
    router = LLMRouter(
        providers={"cloudprov": p_cloud},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )

    # 1. Configured route succeeds
    res = await router.complete("proj1", "chat", [LLMMessage(role="user", content="hello")])
    assert res.provider == "cloudprov"
    assert len(p_cloud.calls) == 1

    # 2. Missing purpose route raises ConfigError
    with pytest.raises(ConfigError, match="no model configured for purpose summarize"):
        await router.complete("proj1", "summarize", [LLMMessage(role="user", content="hello")])

    # 3. Purpose routes to missing provider raises ConfigError
    router_bad_prov = LLMRouter(
        providers={"cloudprov": p_cloud},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="missing_prov", model="model-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )
    with pytest.raises(ConfigError, match="provider 'missing_prov' not configured"):
        await router_bad_prov.complete("proj1", "chat", [LLMMessage(role="user", content="hello")])


@pytest.mark.anyio
async def test_privacy_local_only_and_free_tier(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify local_only checks and free_tier_may_train acknowledgement requirements."""
    p_cloud = MockProvider("cloudprov")
    p_local = MockProvider("localprov")
    p_free = MockProvider("freeprov")

    # Seed projects
    with db_session_factory() as session:
        session.add(Project(id="proj_unacked", name="Unacked", target_repo_path="/repo"))
        session.add(
            Project(
                id="proj_acked",
                name="Acked",
                target_repo_path="/repo",
                settings_json={"llm": {"privacy": {"acknowledged_providers": ["freeprov"]}}},
            )
        )
        session.add(
            Project(
                id="proj_fallback_acked",
                name="FallbackAcked",
                target_repo_path="/repo",
                settings_json={"privacy_ack": ["freeprov"]},
            )
        )
        session.commit()

    # 1. Local only block
    router_local = LLMRouter(
        providers={"cloudprov": p_cloud, "localprov": p_local},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {
            "chat": Route(provider="cloudprov", model="model-cloud-1"),
            "decompose": Route(provider="localprov", model="model-local-1"),
        },
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=True, worker_family=None),
    )
    with pytest.raises(PrivacyBlocked, match="local_only policy active"):
        await router_local.complete("proj_unacked", "chat", [LLMMessage(role="user", content="hi")])

    res_local = await router_local.complete(
        "proj_unacked", "decompose", [LLMMessage(role="user", content="hi")]
    )
    assert res_local.provider == "localprov"

    # 2. Free tier training acknowledgement
    router_free = LLMRouter(
        providers={"freeprov": p_free},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="freeprov", model="model-free-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )
    # Unacknowledged project raises PrivacyBlocked
    with pytest.raises(PrivacyBlocked, match="free-tier provider may train on data"):
        await router_free.complete("proj_unacked", "chat", [LLMMessage(role="user", content="hi")])

    # Acknowledged in llm.privacy.acknowledged_providers passes
    res_ack = await router_free.complete(
        "proj_acked", "chat", [LLMMessage(role="user", content="hi")]
    )
    assert res_ack.provider == "freeprov"

    # Acknowledged in privacy_ack fallback passes
    res_fallback = await router_free.complete(
        "proj_fallback_acked", "chat", [LLMMessage(role="user", content="hi")]
    )
    assert res_fallback.provider == "freeprov"


@pytest.mark.anyio
async def test_red_team_separation(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify red_team purpose forbids using the same provider as worker_family."""
    p_cloud = MockProvider("cloudprov")
    p_local = MockProvider("localprov")

    router = LLMRouter(
        providers={"cloudprov": p_cloud, "localprov": p_local},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {
            "red_team": Route(provider="cloudprov", model="model-cloud-1"),
            "audit": Route(provider="cloudprov", model="model-cloud-1"),
        },
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family="cloudprov",
        ),
    )

    # red_team with route equal to worker_family raises PolicyViolation
    with pytest.raises(PolicyViolation, match="red_team must use a different model family"):
        await router.complete("proj1", "red_team", [LLMMessage(role="user", content="adversarial probe")])

    # Non-red_team purpose allows worker_family provider
    res = await router.complete("proj1", "audit", [LLMMessage(role="user", content="audit prompt")])
    assert res.provider == "cloudprov"


# ---------------------------------------------------------------------------
# Budget enforcement tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_budget_exceeded_at_exact_limit(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify BudgetExceeded is raised when spent >= daily_budget_usd, ok below."""
    p = MockProvider("cloudprov")
    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=10.0,
            local_only=False,
            worker_family=None,
        ),
        clock=lambda: now,
    )

    # 1. Below budget ($9.99 spent)
    with db_session_factory() as session:
        session.add(
            CostLedger(
                project_id="proj_budget",
                provider="cloudprov",
                model="model-cloud-1",
                purpose="chat",
                tokens_in=100,
                tokens_out=100,
                estimated_cost_usd=9.99,
                created_at=now,
            )
        )
        session.commit()

    # Passes when spent < budget
    res = await router.complete("proj_budget", "chat", [LLMMessage(role="user", content="ok query")])
    assert res.provider == "cloudprov"

    # 2. Reaching exact limit ($10.0 spent)
    with db_session_factory() as session:
        # Clear and re-seed with exactly 10.0
        session.query(CostLedger).delete()
        session.add(
            CostLedger(
                project_id="proj_budget",
                provider="cloudprov",
                model="model-cloud-1",
                purpose="chat",
                tokens_in=100,
                tokens_out=100,
                estimated_cost_usd=10.00,
                created_at=now,
            )
        )
        session.commit()

    with pytest.raises(BudgetExceeded) as exc_limit:
        await router.complete("proj_budget", "chat", [LLMMessage(role="user", content="boundary query")])
    assert exc_limit.value.details["spent"] == 10.0
    assert exc_limit.value.details["budget"] == 10.0

    # 3. Over limit ($10.50 spent)
    with db_session_factory() as session:
        session.query(CostLedger).delete()
        session.add(
            CostLedger(
                project_id="proj_budget",
                provider="cloudprov",
                model="model-cloud-1",
                purpose="chat",
                tokens_in=100,
                tokens_out=100,
                estimated_cost_usd=10.50,
                created_at=now,
            )
        )
        session.commit()

    with pytest.raises(BudgetExceeded):
        await router.complete("proj_budget", "chat", [LLMMessage(role="user", content="over query")])


def test_budget_status_math_and_warn(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify budget_status calculation and warn flag threshold at >= 80%."""
    now = datetime(2026, 11, 1, 14, 0, 0, tzinfo=UTC)

    with db_session_factory() as session:
        session.add(
            CostLedger(
                project_id="proj_warn",
                provider="cloudprov",
                model="model-cloud-1",
                purpose="chat",
                tokens_in=100,
                tokens_out=100,
                estimated_cost_usd=8.0,
                created_at=now,
            )
        )
        session.commit()

    router = LLMRouter(
        providers={},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {},
        settings_for=lambda _: RouterSettings(daily_budget_usd=10.0, local_only=False, worker_family=None),
        clock=lambda: now,
    )

    st = router.budget_status("proj_warn")
    assert st["spent_today"] == 8.0
    assert st["budget"] == 10.0
    assert st["remaining"] == 2.0
    assert st["share_used"] == 0.8
    assert st["warn"] is True

    # 50% spent -> warn is False
    with db_session_factory() as session:
        session.query(CostLedger).delete()
        session.add(
            CostLedger(
                project_id="proj_warn",
                provider="cloudprov",
                model="model-cloud-1",
                purpose="chat",
                tokens_in=100,
                tokens_out=100,
                estimated_cost_usd=5.0,
                created_at=now,
            )
        )
        session.commit()

    st2 = router.budget_status("proj_warn")
    assert st2["spent_today"] == 5.0
    assert st2["share_used"] == 0.5
    assert st2["warn"] is False


# ---------------------------------------------------------------------------
# Retry backoff & Error mapping tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_retry_sequence_with_exact_delays(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify retries for 5xx/429/timeout with exact backoff delays (fixed rng 0.5)."""
    p = MockProvider("cloudprov")
    delays: list[float] = []

    async def fake_sleep(d: float) -> None:
        delays.append(d)

    # Fail twice with LLMProviderDown then succeed
    p.queue_response(LLMProviderDown("503 Down 1"))
    p.queue_response(LLMProviderDown("503 Down 2"))
    p.queue_response(
        CompletionResponse(
            text="Success after retry",
            usage=Usage(tokens_in=10, tokens_out=10),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=3,
            base_delay_s=1.0,
            max_delay_s=30.0,
        ),
        sleep=fake_sleep,
        rng=lambda: 0.5,  # (0.5 + 0.5/2) = 0.75 multiplier
    )

    res = await router.complete("proj1", "chat", [LLMMessage(role="user", content="hi")])
    assert res.text == "Success after retry"
    assert len(p.calls) == 3

    # Attempt 0: min(30, 1.0 * 2^0) * 0.75 = 0.75
    # Attempt 1: min(30, 1.0 * 2^1) * 0.75 = 1.50
    assert delays == [0.75, 1.5]


@pytest.mark.anyio
async def test_retry_after_larger_than_max_delay_raises_immediately(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """When LLMRateLimited retry_after_s exceeds max_delay_s, raise immediately without sleeping."""
    p = MockProvider("cloudprov")
    delays: list[float] = []

    async def fake_sleep(d: float) -> None:
        delays.append(d)

    # Rate limited for 45s, but max_delay_s is 30s
    p.queue_response(LLMRateLimited("Rate limited", retry_after_s=45.0))

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_delay_s=30.0,
        ),
        sleep=fake_sleep,
    )

    with pytest.raises(LLMRateLimited) as exc_info:
        await router.complete("proj1", "chat", [LLMMessage(role="user", content="hi")])

    assert exc_info.value.retry_after_s == 45.0
    # No sleep calls were executed
    assert delays == []
    assert len(p.calls) == 1


@pytest.mark.anyio
async def test_auth_and_bad_request_never_retried(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify LLMAuthError and LLMBadRequest immediately abort without retrying."""
    p = MockProvider("cloudprov")

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=3,
        ),
    )

    # 1. LLMAuthError
    p.queue_response(LLMAuthError("Invalid API key"))
    with pytest.raises(LLMAuthError):
        await router.complete("proj1", "chat", [LLMMessage(role="user", content="hi")])
    assert len(p.calls) == 1

    # 2. LLMBadRequest
    p.calls.clear()
    p.responses.clear()
    p.queue_response(LLMBadRequest("Invalid parameter"))
    with pytest.raises(LLMBadRequest):
        await router.complete("proj1", "chat", [LLMMessage(role="user", content="hi")])
    assert len(p.calls) == 1


# ---------------------------------------------------------------------------
# Cost accounting & Privacy in DB
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cost_row_written_with_right_estimate(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify CostLedger entry records token counts and computed dollar estimates from registry."""
    p = MockProvider("cloudprov")
    p.queue_response(
        CompletionResponse(
            text="Priced answer",
            usage=Usage(tokens_in=100_000, tokens_out=50_000),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )

    await router.complete("proj_cost", "chat", [LLMMessage(role="user", content="hi")])

    with db_session_factory() as session:
        entries = list(session.scalars(select(CostLedger).where(CostLedger.project_id == "proj_cost")))
        assert len(entries) == 1
        e = entries[0]
        assert e.provider == "cloudprov"
        assert e.model == "model-cloud-1"
        assert e.tokens_in == 100_000
        assert e.tokens_out == 50_000
        # (100k / 1M * $2.0) + (50k / 1M * $10.0) = 0.20 + 0.50 = 0.70
        assert pytest.approx(e.estimated_cost_usd, 0.001) == 0.70


@pytest.mark.anyio
async def test_no_prompt_or_response_stored_in_ledger_db(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Assert no prompt text or completion text is ever stored in any string column of CostLedger."""
    secret_prompt = "confidential-user-prompt-999-never-store-me"
    secret_response = "confidential-assistant-response-888-never-store-me"

    p = MockProvider("cloudprov")
    p.queue_response(
        CompletionResponse(
            text=secret_response,
            usage=Usage(tokens_in=10, tokens_out=10),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )

    await router.complete("proj_leak_test", "chat", [LLMMessage(role="user", content=secret_prompt)])

    with db_session_factory() as session:
        row = session.scalar(select(CostLedger).where(CostLedger.project_id == "proj_leak_test"))
        assert row is not None

        # Inspect every string attribute of the row
        string_attrs = [
            row.id,
            row.project_id,
            row.provider,
            row.model,
            row.purpose,
        ]
        for attr in string_attrs:
            if isinstance(attr, str):
                assert secret_prompt not in attr
                assert secret_response not in attr


# ---------------------------------------------------------------------------
# Structured completion tests
# ---------------------------------------------------------------------------


class TargetSchema(BaseModel):
    title: str
    items_count: int = Field(ge=1)


@pytest.mark.anyio
async def test_structured_output_fences_and_trailing_prose(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify complete_structured strips markdown code fences and ignores surrounding prose."""
    p = MockProvider("cloudprov")
    p.queue_response(
        CompletionResponse(
            text=(
                "Here is the output:\n"
                "```json\n"
                '{"title": "demo", "items_count": 5}\n'
                "```\n"
                "Hope it helps!"
            ),
            usage=Usage(tokens_in=10, tokens_out=10),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )

    result = await router.complete_structured(
        "proj1",
        "chat",
        [LLMMessage(role="user", content="give json")],
        schema_model=TargetSchema,
    )
    assert isinstance(result, TargetSchema)
    assert result.title == "demo"
    assert result.items_count == 5


@pytest.mark.anyio
async def test_structured_output_retry_success(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify invalid first output triggers a correction turn with validation summary and succeeds."""
    p = MockProvider("cloudprov")
    # Turn 1: Invalid (items_count is 0, failing ge=1)
    p.queue_response(
        CompletionResponse(
            text='{"title": "test", "items_count": 0}',
            usage=Usage(tokens_in=10, tokens_out=10),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )
    # Turn 2: Valid
    p.queue_response(
        CompletionResponse(
            text='{"title": "fixed", "items_count": 2}',
            usage=Usage(tokens_in=10, tokens_out=10),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )

    result = await router.complete_structured(
        "proj1",
        "chat",
        [LLMMessage(role="user", content="give data")],
        schema_model=TargetSchema,
    )

    assert result.title == "fixed"
    assert result.items_count == 2
    assert len(p.calls) == 2

    # Check that retry turn appends the error feedback
    retry_call_msgs = p.calls[1].messages
    assert len(retry_call_msgs) == 3
    assert retry_call_msgs[1].role == "assistant"
    assert retry_call_msgs[2].role == "user"
    assert "Your previous output was invalid" in retry_call_msgs[2].content


@pytest.mark.anyio
async def test_structured_output_double_failure_raises_validation_failure(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify two consecutive schema validation failures raise ValidationFailure."""
    p = MockProvider("cloudprov")
    p.queue_response(
        CompletionResponse(
            text='{"title": "bad1", "items_count": "not-an-int"}',
            usage=Usage(tokens_in=10, tokens_out=10),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )
    p.queue_response(
        CompletionResponse(
            text='{"title": "bad2", "items_count": "still-not-an-int"}',
            usage=Usage(tokens_in=10, tokens_out=10),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )

    with pytest.raises(ValidationFailure, match="structured output invalid"):
        await router.complete_structured(
            "proj1",
            "chat",
            [LLMMessage(role="user", content="give data")],
            schema_model=TargetSchema,
        )


# ---------------------------------------------------------------------------
# RouterLLMClient Adapter & Concurrency
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_router_llm_client_adapter(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify RouterLLMClient translates LLMClient.complete arguments and maps unknown purposes."""
    p = MockProvider("cloudprov")
    p.queue_response(
        CompletionResponse(
            text="Adapter output",
            usage=Usage(tokens_in=10, tokens_out=10),
            model="model-cloud-1",
            provider="cloudprov",
        )
    )

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )

    client = RouterLLMClient(router, project_id="proj_adapter")
    res_text = await client.complete(
        purpose="completely_unknown_purpose",  # mapped to "chat"
        system="System directive",
        user="User query",
        max_tokens=500,
    )
    assert res_text == "Adapter output"
    assert len(p.calls) == 1
    assert p.calls[0].max_tokens == 500
    assert len(p.calls[0].messages) == 2


@pytest.mark.anyio
async def test_concurrency_smoke_20_parallel_calls(
    db_session_factory: sessionmaker[Any],
    sample_registry: ModelRegistry,
) -> None:
    """Verify 20 parallel requests record 20 distinct CostLedger rows without loss."""
    p = MockProvider("cloudprov")

    router = LLMRouter(
        providers={"cloudprov": p},
        registry=sample_registry,
        session_factory=db_session_factory,
        routes_for=lambda _: {"chat": Route(provider="cloudprov", model="model-cloud-1")},
        settings_for=lambda _: RouterSettings(daily_budget_usd=None, local_only=False, worker_family=None),
    )

    tasks = [
        router.complete("proj_concurrent", "chat", [LLMMessage(role="user", content=f"call {i}")])
        for i in range(20)
    ]
    results = await asyncio.gather(*tasks)
    assert len(results) == 20

    with db_session_factory() as session:
        count = session.scalar(
            select(func.count(CostLedger.id)).where(CostLedger.project_id == "proj_concurrent")
        )
        assert count == 20
