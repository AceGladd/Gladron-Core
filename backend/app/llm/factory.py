"""LLM provider and router factory wiring providers, registry, and routing engine."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import ValidationFailure
from app.core.ids import utcnow
from app.core.security import SecretVault
from app.db.models_core import Project
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.providers.gemini import GeminiProvider
from app.llm.providers.openai_compat import PRESETS, OpenAICompatProvider
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route, RouterSettings
from app.llm.types import ProviderClient

VAULT_KEY_NAMES: Final[Mapping[str, str]] = {
    "openai": "llm.openai",
    "groq": "llm.groq",
    "gemini": "llm.gemini",
    "anthropic": "llm.anthropic",
}

BUILTIN_PROVIDERS: Final[frozenset[str]] = frozenset(
    {"openai", "groq", "gemini", "anthropic", "ollama"}
)

CUSTOM_ENDPOINT_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z][a-z0-9_-]{1,30}$"
)


def _nil_key_getter() -> None:
    """Key getter for keyless providers always resolving to None."""
    return


@dataclass(frozen=True, slots=True)
class CustomEndpoint:
    """Configuration for a user-defined OpenAI-compatible LLM endpoint."""

    name: str
    base_url: str
    vault_key: str | None = None
    keyless: bool = False
    confirmed_remote: bool = False

    def __post_init__(self) -> None:
        if not CUSTOM_ENDPOINT_RE.match(self.name):
            raise ValidationFailure(
                f"Custom endpoint name {self.name!r} must match ^[a-z][a-z0-9_-]{{1,30}}$",
                details={"name": self.name},
            )
        if self.name in BUILTIN_PROVIDERS:
            raise ValidationFailure(
                f"Custom endpoint name {self.name!r} collides with built-in provider name",
                details={"name": self.name},
            )


def build_providers(
    vault: SecretVault,
    *,
    custom_endpoints: Sequence[CustomEndpoint] = (),
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, ProviderClient]:
    """Construct standard LLM providers and custom endpoints reading keys dynamically from vault."""
    providers: dict[str, ProviderClient] = {}

    def _make_key_getter(key_name: str) -> Callable[[], str | None]:
        return lambda: vault.get(key_name) if vault.has(key_name) else None

    # 1. OpenAI
    providers["openai"] = OpenAICompatProvider(
        name="openai",
        base_url=PRESETS["openai"],
        key_getter=_make_key_getter(VAULT_KEY_NAMES["openai"]),
        confirmed_remote=True,
        transport=transport,
    )

    # 2. Groq
    providers["groq"] = OpenAICompatProvider(
        name="groq",
        base_url=PRESETS["groq"],
        key_getter=_make_key_getter(VAULT_KEY_NAMES["groq"]),
        confirmed_remote=True,
        transport=transport,
    )

    # 3. Gemini
    providers["gemini"] = GeminiProvider(
        key_getter=_make_key_getter(VAULT_KEY_NAMES["gemini"]),
        transport=transport,
    )

    # 4. Anthropic
    providers["anthropic"] = AnthropicProvider(
        key_getter=_make_key_getter(VAULT_KEY_NAMES["anthropic"]),
        transport=transport,
    )

    # 5. Local Ollama (keyless preset)
    providers["ollama"] = OpenAICompatProvider(
        name="ollama",
        base_url=PRESETS["ollama"],
        key_getter=_nil_key_getter,
        keyless=True,
        confirmed_remote=False,
        transport=transport,
    )

    # Custom endpoints
    for ep in custom_endpoints:
        if ep.name in providers:
            raise ValidationFailure(
                f"Duplicate custom endpoint name {ep.name!r}",
                details={"name": ep.name},
            )
        kg: Callable[[], str | None]
        if ep.keyless or ep.vault_key is None:
            kg = _nil_key_getter
        else:
            vk = ep.vault_key
            kg = _make_key_getter(vk)

        providers[ep.name] = OpenAICompatProvider(
            name=ep.name,
            base_url=ep.base_url,
            key_getter=kg,
            keyless=ep.keyless,
            confirmed_remote=ep.confirmed_remote,
            transport=transport,
        )

    return providers


def load_routes_from_db(
    session_factory: sessionmaker[Session], project_id: str
) -> dict[str, Route]:
    """Load configured task routes from project settings in the database."""
    with session_factory() as session:
        proj = session.get(Project, project_id)
        if proj is None:
            return {}
        s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
        llm_cfg = s_json.get("llm", {}) if isinstance(s_json, dict) else {}
        routes_raw = llm_cfg.get("routes", {}) if isinstance(llm_cfg, dict) else {}
        result: dict[str, Route] = {}
        if isinstance(routes_raw, dict):
            for purpose, rinfo in routes_raw.items():
                if isinstance(rinfo, dict):
                    p = rinfo.get("provider")
                    m = rinfo.get("model")
                    if isinstance(p, str) and isinstance(m, str):
                        result[purpose] = Route(provider=p, model=m)
        return result


def load_settings_from_db(
    session_factory: sessionmaker[Session], project_id: str
) -> RouterSettings:
    """Load operational router settings from project settings in the database."""
    with session_factory() as session:
        proj = session.get(Project, project_id)
        if proj is None:
            return RouterSettings(
                daily_budget_usd=None, local_only=False, worker_family=None
            )
        s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
        llm_cfg = s_json.get("llm", {}) if isinstance(s_json, dict) else {}
        privacy_cfg = (
            llm_cfg.get("privacy", {}) if isinstance(llm_cfg, dict) else {}
        )
        local_only = bool(privacy_cfg.get("local_only", False))
        daily_budget = llm_cfg.get("daily_budget_usd")
        daily_budget_usd: float | None = (
            float(daily_budget) if daily_budget is not None else None
        )
        worker_family = llm_cfg.get("worker_family")
        worker_fam: str | None = (
            str(worker_family) if worker_family is not None else None
        )
        return RouterSettings(
            daily_budget_usd=daily_budget_usd,
            local_only=local_only,
            worker_family=worker_fam,
        )


def build_router(
    *,
    vault: SecretVault,
    session_factory: sessionmaker[Session],
    cache_path: Path,
    overrides_path: Path | None = None,
    custom_endpoints: Sequence[CustomEndpoint] = (),
    transport: httpx.AsyncBaseTransport | None = None,
    routes_for: Callable[[str], Mapping[str, Route]] | None = None,
    settings_for: Callable[[str], RouterSettings] | None = None,
    clock: Callable[[], datetime] = utcnow,
) -> LLMRouter:
    """Convenience factory wiring ModelRegistry and LLMRouter with standard and custom providers."""
    providers = build_providers(
        vault,
        custom_endpoints=custom_endpoints,
        transport=transport,
    )
    registry = ModelRegistry(
        cache_path=cache_path,
        providers=providers,
        overrides_path=overrides_path,
    )
    r_for = (
        routes_for
        if routes_for is not None
        else (lambda pid: load_routes_from_db(session_factory, pid))
    )
    s_for = (
        settings_for
        if settings_for is not None
        else (lambda pid: load_settings_from_db(session_factory, pid))
    )
    return LLMRouter(
        providers=providers,
        registry=registry,
        session_factory=session_factory,
        routes_for=r_for,
        settings_for=s_for,
        clock=clock,
    )
