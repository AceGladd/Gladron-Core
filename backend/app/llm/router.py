"""LLM routing, policy enforcement, retry handling, cost accounting, and structured extraction."""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, TypeVar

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
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
    PrivacyBlocked,
    ProviderClient,
    Purpose,
    infer_model_family,
)
from app.memory.llm_protocol import LLMClient

TModel = TypeVar("TModel", bound=BaseModel)

RETRIABLE_EXCEPTIONS: Final[tuple[type[Exception], ...]] = (
    LLMRateLimited,
    LLMTimeout,
    LLMProviderDown,
)

DEFAULT_QUOTA_COOLDOWN_S: Final[float] = 300.0

QUOTA_KEYWORDS: Final[tuple[str, ...]] = (
    "insufficient_quota",
    "quota",
    "resource_exhausted",
    "credit",
    "billing_hard_limit",
    "429",
)

NON_QUOTA_EXCEPTIONS: Final[tuple[type[Exception], ...]] = (
    LLMAuthError,
    LLMBadRequest,
    PrivacyBlocked,
    PolicyViolation,
    BudgetExceeded,
    LLMTimeout,
    LLMProviderDown,
)


def classify_quota(exc: Exception) -> bool:
    """Return True if exc represents a provider rate-limit or quota/credit exhaustion."""
    if isinstance(exc, LLMRateLimited):
        return True
    if isinstance(exc, NON_QUOTA_EXCEPTIONS):
        return False
    code_str = str(getattr(exc, "code", "")).lower()
    msg_str = str(exc).lower()
    combined = f"{code_str} {msg_str}"
    return any(kw in combined for kw in QUOTA_KEYWORDS)


@dataclass(frozen=True, slots=True)
class Route:
    """Designation of provider, model, and optional quota fallback assigned to a purpose."""

    provider: str
    model: str
    fallback_provider: str | None = None
    fallback_model: str | None = None


RoutingTier = Literal["fast_cheap", "frontier_strong"]

FAST_CHEAP_PURPOSES: Final[frozenset[str]] = frozenset(
    {"classify", "summarize", "compaction", "preflight", "triage"}
)
FRONTIER_STRONG_PURPOSES: Final[frozenset[str]] = frozenset(
    {"patch", "chat", "decompose", "inception", "diagnose", "audit", "red_team", "research"}
)
_ALT_FAMILY_PREFERENCE: Final[tuple[str, ...]] = (
    "gemini",
    "openai",
    "anthropic",
    "deepseek",
    "mistral",
    "qwen",
)


def resolve_tier(purpose: Purpose | str) -> RoutingTier:
    """Classify a routing purpose into the clean 2-tier model policy (fast_cheap vs frontier_strong)."""
    key = str(purpose).strip().lower()
    if key in FAST_CHEAP_PURPOSES:
        return "fast_cheap"
    return "frontier_strong"


def resolve_alternate_family_route(
    author_route: Route,
    candidate_routes: Sequence[Route] = (),
) -> Route | None:
    """Pick the best configured Route from a different model family than author_route, or None."""
    author_family = infer_model_family(author_route.provider, author_route.model)
    alternatives: list[tuple[int, Route]] = []
    seen: set[tuple[str, str]] = set()

    expanded: list[Route] = list(candidate_routes)
    if (
        author_route.fallback_provider
        and author_route.fallback_provider.strip()
        and author_route.fallback_model
        and author_route.fallback_model.strip()
    ):
        expanded.append(
            Route(
                provider=author_route.fallback_provider.strip(),
                model=author_route.fallback_model.strip(),
            )
        )

    for route in expanded:
        for prov, mod in (
            (route.provider, route.model),
            (route.fallback_provider or "", route.fallback_model or ""),
        ):
            p_clean = prov.strip()
            m_clean = mod.strip()
            if not p_clean or not m_clean or (p_clean, m_clean) in seen:
                continue
            seen.add((p_clean, m_clean))
            fam = infer_model_family(p_clean, m_clean)
            if fam == author_family:
                continue
            pref = (
                _ALT_FAMILY_PREFERENCE.index(fam)
                if fam in _ALT_FAMILY_PREFERENCE
                else len(_ALT_FAMILY_PREFERENCE)
            )
            alternatives.append((pref, Route(provider=p_clean, model=m_clean)))

    if not alternatives:
        return None
    alternatives.sort(key=lambda item: (item[0], item[1].provider, item[1].model))
    return alternatives[0][1]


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
        self._cooldowns: dict[tuple[str, str], datetime] = {}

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

    def _check_route_policies(
        self,
        *,
        project_id: str,
        purpose: Purpose,
        provider_name: str,
        model_id: str,
        settings: RouterSettings,
        now: datetime,
    ) -> ProviderClient:
        """Validate provider availability, local_only, free_tier, red_team family, and daily budget."""
        provider_client = self.providers.get(provider_name)
        if provider_client is None:
            raise ConfigError(f"provider {provider_name!r} not configured")

        if settings.local_only and not self.registry.has_tag(provider_name, model_id, "local"):
            raise PrivacyBlocked(
                f"local_only policy active; model {provider_name}/{model_id} is not tagged 'local'"
            )

        if self.registry.has_tag(provider_name, model_id, "free_tier_may_train"):
            with self.session_factory() as session:
                proj = session.get(Project, project_id)
                s_json = proj.settings_json if proj and isinstance(proj.settings_json, dict) else {}
                llm_cfg = s_json.get("llm", {}) if isinstance(s_json, dict) else {}
                priv_cfg = llm_cfg.get("privacy", {}) if isinstance(llm_cfg, dict) else {}
                ack_list = priv_cfg.get("acknowledged_providers", [])
                if not ack_list or not isinstance(ack_list, (list, tuple)):
                    ack_list = s_json.get("privacy_ack", []) if isinstance(s_json, dict) else []

                if not isinstance(ack_list, (list, tuple)) or provider_name not in ack_list:
                    raise PrivacyBlocked(
                        "free-tier provider may train on data; acknowledge in settings"
                    )

        if purpose == "red_team" and settings.worker_family is not None:
            raw_worker_fam = settings.worker_family.strip().lower()
            route_fam = infer_model_family(provider_name, model_id)
            worker_fam = infer_model_family("", raw_worker_fam)
            if provider_name.strip().lower() == raw_worker_fam or route_fam in (
                raw_worker_fam,
                worker_fam,
            ):
                raise PolicyViolation(
                    "red_team must use a different model family than the worker"
                )

        with self.session_factory() as session:
            spent_today = self._get_spent_today(session, project_id, now)

        if settings.daily_budget_usd is not None and spent_today >= settings.daily_budget_usd:
            raise BudgetExceeded(
                f"Daily budget exceeded for project {project_id}: "
                f"spent ${spent_today:.4f} >= ${settings.daily_budget_usd:.4f}",
                details={"spent": spent_today, "budget": settings.daily_budget_usd},
            )

        return provider_client

    async def _invoke_with_retries(
        self,
        provider_client: ProviderClient,
        req: CompletionRequest,
        settings: RouterSettings,
    ) -> CompletionResponse:
        for attempt in range(settings.max_retries + 1):
            try:
                return await provider_client.complete(req)
            except (LLMAuthError, LLMBadRequest):
                raise
            except Exception as exc:
                if not isinstance(exc, RETRIABLE_EXCEPTIONS) and classify_quota(exc):
                    exc = LLMQuotaExhausted(str(exc))
                if not isinstance(exc, RETRIABLE_EXCEPTIONS) or attempt == settings.max_retries:
                    raise exc

                delay = min(settings.max_delay_s, settings.base_delay_s * (2**attempt)) * (
                    0.5 + self.rng() / 2
                )
                if isinstance(exc, LLMRateLimited) and exc.retry_after_s is not None:
                    delay = max(exc.retry_after_s, delay)

                delay = min(300.0, delay)
                if delay > settings.max_delay_s:
                    raise exc

                await self.sleep(delay)

        raise LLMProviderDown("Exhausted retries without completion response")

    def _compute_usage_cost(
        self,
        *,
        provider_name: str,
        model_id: str,
        resp: CompletionResponse,
    ) -> tuple[float, float]:
        """Compute (actual_usd, cache_savings_usd) pricing cached and uncached tokens separately."""
        in_p, out_p = self.registry.price_for(provider_name, model_id)
        explicit_read_p, explicit_write_p = self.registry.cache_prices_for(provider_name, model_id)

        family = infer_model_family(provider_name, model_id)
        if family == "anthropic":
            default_read_mult = 0.10
            default_write_mult = 1.25
        else:
            default_read_mult = 0.25
            default_write_mult = 1.0

        cache_read_p = (
            explicit_read_p
            if explicit_read_p is not None
            else (in_p * default_read_mult if in_p is not None else None)
        )
        cache_write_p = (
            explicit_write_p
            if explicit_write_p is not None
            else (in_p * default_write_mult if in_p is not None else None)
        )

        usage = resp.usage
        actual_usd = 0.0
        if in_p is not None:
            actual_usd += (usage.tokens_in / 1_000_000.0) * in_p
        if cache_read_p is not None:
            actual_usd += (usage.tokens_cache_read / 1_000_000.0) * cache_read_p
        if cache_write_p is not None:
            actual_usd += (usage.tokens_cache_write / 1_000_000.0) * cache_write_p
        if out_p is not None:
            actual_usd += (usage.tokens_out / 1_000_000.0) * out_p

        uncached_hypothetical_usd = 0.0
        if in_p is not None:
            uncached_hypothetical_usd += (usage.total_tokens_in / 1_000_000.0) * in_p
        if out_p is not None:
            uncached_hypothetical_usd += (usage.tokens_out / 1_000_000.0) * out_p

        savings_usd = round(uncached_hypothetical_usd - actual_usd, 10)
        return round(actual_usd, 10), savings_usd

    def _record_ledger(
        self,
        *,
        project_id: str,
        provider_name: str,
        model_id: str,
        purpose: Purpose,
        resp: CompletionResponse,
        mode: str = "update",
        task_id: str | None = None,
    ) -> float:
        cost, savings = self._compute_usage_cost(
            provider_name=provider_name,
            model_id=model_id,
            resp=resp,
        )

        with self.session_factory() as session:
            entry = CostLedger(
                project_id=project_id,
                provider=provider_name,
                model=model_id,
                purpose=str(purpose),
                tokens_in=resp.usage.tokens_in,
                tokens_cache_read=resp.usage.tokens_cache_read,
                tokens_cache_write=resp.usage.tokens_cache_write,
                tokens_out=resp.usage.tokens_out,
                estimated_cost_usd=cost,
                cache_savings_usd=savings,
                mode=mode,
                task_id=task_id,
            )
            session.add(entry)
            session.commit()
        return savings

    def _is_in_cooldown(self, provider_name: str, model_id: str, now: datetime) -> bool:
        key = (provider_name, model_id)
        until = self._cooldowns.get(key)
        if until is None:
            return False
        if now < until:
            return True
        self._cooldowns.pop(key, None)
        return False

    def _set_cooldown(
        self, provider_name: str, model_id: str, now: datetime, exc: Exception
    ) -> None:
        cooldown_s = DEFAULT_QUOTA_COOLDOWN_S
        if isinstance(exc, LLMRateLimited) and exc.retry_after_s is not None and exc.retry_after_s > 0:
            cooldown_s = float(exc.retry_after_s)
        self._cooldowns[(provider_name, model_id)] = now + timedelta(seconds=cooldown_s)

    async def _run_fallback(
        self,
        *,
        project_id: str,
        purpose: Purpose,
        fb_provider: str,
        fb_model: str,
        messages: Sequence[LLMMessage],
        max_tokens: int,
        temperature: float,
        json_schema: Mapping[str, object] | None,
        timeout_s: float,
        cwd: Path | None = None,
        execution_mode: Literal["plan", "accept-edits"] = "plan",
        cache_key: str | None = None,
        gemini_cached_content: str | None = None,
        mode: str = "update",
        task_id: str | None = None,
        settings: RouterSettings,
        now: datetime,
        original_exc: Exception,
    ) -> CompletionResponse:
        try:
            fb_client = self._check_route_policies(
                project_id=project_id,
                purpose=purpose,
                provider_name=fb_provider,
                model_id=fb_model,
                settings=settings,
                now=now,
            )
            fb_req = CompletionRequest(
                model=fb_model,
                messages=list(messages),
                temperature=temperature,
                max_tokens=max_tokens,
                json_schema=dict(json_schema) if json_schema is not None else None,
                timeout_s=timeout_s,
                cwd=cwd,
                execution_mode=execution_mode,
                cache_key=cache_key,
                gemini_cached_content=gemini_cached_content,
            )
            fb_resp = await self._invoke_with_retries(fb_client, fb_req, settings)
        except PolicyViolation:
            raise
        except Exception:
            raise original_exc from None

        final_resp = fb_resp.model_copy(
            update={
                "provider": fb_provider,
                "model": fb_model,
                "used_fallback": True,
            }
        )
        savings = self._record_ledger(
            project_id=project_id,
            provider_name=fb_provider,
            model_id=fb_model,
            purpose=purpose,
            resp=final_resp,
            mode=mode,
            task_id=task_id,
        )
        return final_resp.model_copy(update={"cache_savings_usd": savings})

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
        cwd: Path | None = None,
        execution_mode: Literal["plan", "accept-edits"] = "plan",
        cache_key: str | None = None,
        gemini_cached_content: str | None = None,
        mode: str = "update",
        task_id: str | None = None,
    ) -> CompletionResponse:
        """Route completion request with policies, retries, quota fallback, and cost logging."""
        routes = self.routes_for(project_id)
        route = routes.get(purpose)
        if route is None:
            raise ConfigError(f"no model configured for purpose {purpose}")

        settings = self.settings_for(project_id)
        now = self.clock()

        has_fallback = bool(
            route.fallback_provider is not None
            and route.fallback_provider.strip()
            and route.fallback_model is not None
            and route.fallback_model.strip()
        )

        # If primary is in quota cooldown and route has a fallback, skip primary
        if has_fallback and self._is_in_cooldown(route.provider, route.model, now):
            fb_prov = str(route.fallback_provider)
            fb_mod = str(route.fallback_model)
            cooldown_exc = LLMQuotaExhausted(
                f"Primary route {route.provider}/{route.model} is in quota cooldown"
            )
            return await self._run_fallback(
                project_id=project_id,
                purpose=purpose,
                fb_provider=fb_prov,
                fb_model=fb_mod,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                json_schema=json_schema,
                timeout_s=timeout_s,
                cwd=cwd,
                execution_mode=execution_mode,
                cache_key=cache_key,
                gemini_cached_content=gemini_cached_content,
                mode=mode,
                task_id=task_id,
                settings=settings,
                now=now,
                original_exc=cooldown_exc,
            )

        provider_client = self._check_route_policies(
            project_id=project_id,
            purpose=purpose,
            provider_name=route.provider,
            model_id=route.model,
            settings=settings,
            now=now,
        )

        req = CompletionRequest(
            model=route.model,
            messages=list(messages),
            temperature=temperature,
            max_tokens=max_tokens,
            json_schema=dict(json_schema) if json_schema is not None else None,
            timeout_s=timeout_s,
            cwd=cwd,
            execution_mode=execution_mode,
            cache_key=cache_key,
            gemini_cached_content=gemini_cached_content,
        )

        try:
            resp = await self._invoke_with_retries(provider_client, req, settings)
        except Exception as exc:
            if not classify_quota(exc):
                raise
            now_after = self.clock()
            self._set_cooldown(route.provider, route.model, now_after, exc)
            if not has_fallback:
                raise
            fb_prov = str(route.fallback_provider)
            fb_mod = str(route.fallback_model)
            return await self._run_fallback(
                project_id=project_id,
                purpose=purpose,
                fb_provider=fb_prov,
                fb_model=fb_mod,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                json_schema=json_schema,
                timeout_s=timeout_s,
                cwd=cwd,
                execution_mode=execution_mode,
                cache_key=cache_key,
                gemini_cached_content=gemini_cached_content,
                mode=mode,
                task_id=task_id,
                settings=settings,
                now=now_after,
                original_exc=exc,
            )

        savings = self._record_ledger(
            project_id=project_id,
            provider_name=route.provider,
            model_id=route.model,
            purpose=purpose,
            resp=resp,
            mode=mode,
            task_id=task_id,
        )
        return resp.model_copy(update={"cache_savings_usd": savings})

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

    def resolve_tier(self, purpose: Purpose | str) -> RoutingTier:
        """Resolve 2-tier routing class ('fast_cheap' or 'frontier_strong') for purpose."""
        return resolve_tier(purpose)

    def resolve_alternate_family_route(
        self,
        author_route: Route,
        *,
        project_id: str | None = None,
    ) -> Route | None:
        """Resolve an alternate-family reviewer Route from project routes and configured providers."""
        candidates: list[Route] = []
        if project_id is not None:
            candidates.extend(self.routes_for(project_id).values())
        for prov_name in sorted(self.providers.keys()):
            models = self.registry.list(provider=prov_name)
            if models:
                candidates.append(Route(provider=prov_name, model=models[0].id))
        return resolve_alternate_family_route(author_route, candidates)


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
