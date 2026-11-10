"""LLM routing, policy enforcement, retry handling, cost accounting, and structured extraction."""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, TypeVar

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import ConfigError, PolicyViolation, ValidationFailure
from app.core.ids import utcnow
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.llm.registry import ModelRegistry
from app.llm.types import (
    PURPOSES,
    BudgetExceeded,
    CompletionRequest,
    CompletionResponse,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMRateLimited,
    LLMTimeout,
    PrivacyBlocked,
    ProviderClient,
    Purpose,
)
from app.memory.llm_protocol import LLMClient

TModel = TypeVar("TModel", bound=BaseModel)

RETRIABLE_EXCEPTIONS: Final[tuple[type[Exception], ...]] = (
    LLMRateLimited,
    LLMTimeout,
    LLMProviderDown,
)


@dataclass(frozen=True, slots=True)
class Route:
    """Designation of provider and model assigned to a specific LLM task purpose."""

    provider: str
    model: str


@dataclass(frozen=True, slots=True)
class RouterSettings:
    """Operational parameters governing model routing, budgets, privacy, and retries."""

    daily_budget_usd: float | None
    local_only: bool
    worker_family: str | None
    max_retries: int = 3
    base_delay_s: float = 1.0
    max_delay_s: float = 30.0


def _extract_json_block(text: str) -> str:
    """Strip markdown formatting or locate the first top-level JSON object or array."""
    s = text.strip()
    if "```" in s:
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", s)
        if match:
            s = match.group(1).strip()

    start_obj = s.find("{")
    start_arr = s.find("[")

    if start_obj != -1 and (start_arr == -1 or start_obj < start_arr):
        end = s.rfind("}")
        if end != -1 and end > start_obj:
            return s[start_obj : end + 1]
    elif start_arr != -1:
        end = s.rfind("]")
        if end != -1 and end > start_arr:
            return s[start_arr : end + 1]

    return s


class LLMRouter:
    """Central router enforcing privacy tags, model separation, spending budgets, and retries."""

    def __init__(
        self,
        *,
        providers: Mapping[str, ProviderClient],
        registry: ModelRegistry,
        session_factory: sessionmaker[Session],
        routes_for: Callable[[str], Mapping[str, Route]],
        settings_for: Callable[[str], RouterSettings],
        clock: Callable[[], datetime] = utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self.providers = dict(providers)
        self.registry = registry
        self.session_factory = session_factory
        self.routes_for = routes_for
        self.settings_for = settings_for
        self.clock = clock
        self.sleep = sleep
        self.rng = rng

    def _get_spent_today(self, session: Session, project_id: str, now: datetime) -> float:
        """Sum cost ledger rows for the specified project occurring today in UTC."""
        start_of_today = datetime(now.year, now.month, now.day, tzinfo=UTC)
        query = select(
            func.coalesce(func.sum(CostLedger.estimated_cost_usd), 0.0)
        ).where(
            CostLedger.project_id == project_id,
            CostLedger.created_at >= start_of_today,
        )
        return float(session.scalar(query) or 0.0)

    async def complete(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int = 1000,
        temperature: float = 0.2,
        json_schema: Mapping[str, object] | None = None,
        timeout_s: float = 60.0,
    ) -> CompletionResponse:
        """Route completion request with policy enforcement, retry backoff, and cost logging."""
        # 1. Resolve route
        routes = self.routes_for(project_id)
        route = routes.get(purpose)
        if route is None:
            raise ConfigError(f"no model configured for purpose {purpose}")

        provider_client = self.providers.get(route.provider)
        if provider_client is None:
            raise ConfigError(f"provider {route.provider!r} not configured")

        settings = self.settings_for(project_id)

        # 2. Privacy enforcement
        if settings.local_only and not self.registry.has_tag(route.provider, route.model, "local"):
            raise PrivacyBlocked(
                f"local_only policy active; model {route.provider}/{route.model} is not tagged 'local'"
            )

        if self.registry.has_tag(route.provider, route.model, "free_tier_may_train"):
            with self.session_factory() as session:
                proj = session.get(Project, project_id)
                s_json = proj.settings_json if proj and isinstance(proj.settings_json, dict) else {}
                llm_cfg = s_json.get("llm", {}) if isinstance(s_json, dict) else {}
                priv_cfg = llm_cfg.get("privacy", {}) if isinstance(llm_cfg, dict) else {}
                ack_list = priv_cfg.get("acknowledged_providers", [])
                if not ack_list or not isinstance(ack_list, (list, tuple)):
                    ack_list = s_json.get("privacy_ack", []) if isinstance(s_json, dict) else []

                if not isinstance(ack_list, (list, tuple)) or route.provider not in ack_list:
                    raise PrivacyBlocked(
                        "free-tier provider may train on data; acknowledge in settings"
                    )

        # 3. Model family separation for red teaming
        if (
            purpose == "red_team"
            and settings.worker_family is not None
            and route.provider == settings.worker_family
        ):
            raise PolicyViolation("red_team must use a different model family than the worker")

        # 4. Budget check
        now = self.clock()
        with self.session_factory() as session:
            spent_today = self._get_spent_today(session, project_id, now)

        if settings.daily_budget_usd is not None and spent_today >= settings.daily_budget_usd:
            raise BudgetExceeded(
                f"Daily budget exceeded for project {project_id}: "
                f"spent ${spent_today:.4f} >= ${settings.daily_budget_usd:.4f}",
                details={"spent": spent_today, "budget": settings.daily_budget_usd},
            )

        # 5. Call provider with retries
        req = CompletionRequest(
            model=route.model,
            messages=list(messages),
            temperature=temperature,
            max_tokens=max_tokens,
            json_schema=dict(json_schema) if json_schema is not None else None,
            timeout_s=timeout_s,
        )

        resp: CompletionResponse | None = None
        for attempt in range(settings.max_retries + 1):
            try:
                resp = await provider_client.complete(req)
                break
            except (LLMAuthError, LLMBadRequest):
                raise
            except Exception as exc:
                if not isinstance(exc, RETRIABLE_EXCEPTIONS) or attempt == settings.max_retries:
                    raise

                delay = min(settings.max_delay_s, settings.base_delay_s * (2**attempt)) * (
                    0.5 + self.rng() / 2
                )
                if isinstance(exc, LLMRateLimited) and exc.retry_after_s is not None:
                    delay = max(exc.retry_after_s, delay)

                delay = min(300.0, delay)
                if delay > settings.max_delay_s:
                    raise

                await self.sleep(delay)

        if resp is None:
            raise LLMProviderDown("Exhausted retries without completion response")

        # 6. Record CostLedger row
        in_p, out_p = self.registry.price_for(route.provider, route.model)
        cost = 0.0
        if in_p is not None:
            cost += (resp.usage.tokens_in / 1_000_000.0) * in_p
        if out_p is not None:
            cost += (resp.usage.tokens_out / 1_000_000.0) * out_p

        with self.session_factory() as session:
            entry = CostLedger(
                project_id=project_id,
                provider=route.provider,
                model=route.model,
                purpose=str(purpose),
                tokens_in=resp.usage.tokens_in,
                tokens_out=resp.usage.tokens_out,
                estimated_cost_usd=cost,
            )
            session.add(entry)
            session.commit()

        return resp

    async def complete_structured(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        schema_model: type[TModel],
        **kwargs: Any,
    ) -> TModel:
        """Execute request requesting structured output, retrying once on validation error."""
        json_schema = schema_model.model_json_schema()
        resp = await self.complete(
            project_id,
            purpose,
            messages,
            json_schema=json_schema,
            **kwargs,
        )

        try:
            raw_json = _extract_json_block(resp.text)
            parsed = json.loads(raw_json)
            return schema_model.model_validate(parsed)
        except Exception as exc:
            err_summary = str(exc)[:500]

        # Retry once with explicit feedback
        retry_messages = [
            *list(messages),
            LLMMessage(role="assistant", content=resp.text),
            LLMMessage(
                role="user",
                content=(
                    f"Your previous output was invalid: {err_summary}. "
                    "Return only corrected JSON."
                ),
            ),
        ]

        second_resp = await self.complete(
            project_id,
            purpose,
            retry_messages,
            json_schema=json_schema,
            **kwargs,
        )

        try:
            raw_second = _extract_json_block(second_resp.text)
            parsed_second = json.loads(raw_second)
            return schema_model.model_validate(parsed_second)
        except Exception as exc:
            raise ValidationFailure(f"structured output invalid: {exc}") from exc

    def budget_status(self, project_id: str) -> dict[str, object]:
        """Return daily token spending statistics, remaining funds, and warning thresholds."""
        settings = self.settings_for(project_id)
        now = self.clock()

        with self.session_factory() as session:
            spent_today = self._get_spent_today(session, project_id, now)

        budget = settings.daily_budget_usd
        remaining = max(0.0, budget - spent_today) if budget is not None else None
        share_used = (spent_today / budget) if budget is not None and budget > 0.0 else 0.0
        warn = share_used >= 0.8 if budget is not None and budget > 0.0 else False

        return {
            "spent_today": spent_today,
            "budget": budget,
            "remaining": remaining,
            "share_used": share_used,
            "warn": warn,
        }


class RouterLLMClient(LLMClient):
    """Adapter bridging the generic LLMClient protocol to LLMRouter for a specific project."""

    def __init__(self, router: LLMRouter, project_id: str) -> None:
        self.router = router
        self.project_id = project_id

    async def complete(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        max_tokens: int = 1000,
    ) -> str:
        """Translate arguments to LLMRouter.complete and return generated text."""
        p: Purpose = purpose if purpose in PURPOSES else "chat"  # type: ignore[assignment]  # type check workaround
        msgs: list[LLMMessage] = []
        if system and system.strip():
            msgs.append(LLMMessage(role="system", content=system.strip()))
        if user and user.strip():
            msgs.append(LLMMessage(role="user", content=user.strip()))
        if not msgs:
            msgs.append(LLMMessage(role="user", content="empty"))

        resp = await self.router.complete(
            self.project_id,
            p,
            msgs,
            max_tokens=max_tokens,
        )
        return resp.text
