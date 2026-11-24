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

from app.core.config import DEFAULT_EXECUTION_MODE, ExecutionMode
from app.core.errors import ValidationFailure
from app.core.ids import utcnow
from app.core.security import SecretVault
from app.db.models_core import Project
from app.llm.execution_mode import (
    build_cli_mode_routes,
    pick_cli_default_models,
    resolve_mode_default_routes,
)
from app.llm.execution_mode import (
    has_any_configured_api_key as _has_any_api_key,
)
from app.llm.model_sync import (
    global_model_tiers_path,
    load_global_model_tiers,
    resolve_project_model_tiers,
    tiers_to_legacy_routes,
)
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.providers.antigravity_cli import AntigravityCliProvider
from app.llm.providers.codex_cli import CodexCliProvider
from app.llm.providers.gemini import GeminiProvider
from app.llm.providers.openai_compat import PRESETS, OpenAICompatProvider
from app.llm.registry import DEFAULT_OVERRIDES_PATH, ModelRegistry, load_overrides
from app.llm.router import LLMRouter, Route, RouterSettings
from app.llm.types import PURPOSES, ProviderClient, infer_model_family

_SEED_MODELS, _ = load_overrides(DEFAULT_OVERRIDES_PATH)
_BUILTIN_CLI_PROVIDER_FACTORIES: Final[dict[str, Callable[[], ProviderClient]]] = {
    "antigravity_cli": AntigravityCliProvider,
    "codex_cli": CodexCliProvider,
}

(
    DEFAULT_ANTIGRAVITY_MODEL,
    DEFAULT_ANTIGRAVITY_REVIEWER_MODEL,
    DEFAULT_ANTIGRAVITY_ALT_REVIEWER_MODEL,
) = pick_cli_default_models("antigravity_cli", _SEED_MODELS)


@dataclass(frozen=True, slots=True)
class ProviderBrand:
    id: str
    label: str
    vault_key: str | None
    keyless: bool
    local: bool


PROVIDER_BRANDS: Final[tuple[ProviderBrand, ...]] = (
    ProviderBrand(
        id="anthropic",
        label="Anthropic · Claude",
        vault_key="llm.anthropic",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="openai",
        label="OpenAI",
        vault_key="llm.openai",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="gemini",
        label="Google · Gemini",
        vault_key="llm.gemini",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="deepseek",
        label="DeepSeek",
        vault_key="llm.deepseek",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="xai",
        label="xAI · Grok",
        vault_key="llm.xai",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="mistral",
        label="Mistral AI",
        vault_key="llm.mistral",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="qwen",
        label="Alibaba · Qwen",
        vault_key="llm.qwen",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="groq",
        label="Groq",
        vault_key="llm.groq",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="openrouter",
        label="OpenRouter",
        vault_key="llm.openrouter",
        keyless=False,
        local=False,
    ),
    ProviderBrand(
        id="ollama",
        label="Ollama · local",
        vault_key=None,
        keyless=True,
        local=True,
    ),
    ProviderBrand(
        id="antigravity_cli",
        label="Antigravity · Session Quota",
        vault_key=None,
        keyless=True,
        local=False,
    ),
    ProviderBrand(
        id="codex_cli",
        label="ChatGPT Pro · Codex CLI",
        vault_key=None,
        keyless=True,
        local=False,
    ),
)

VAULT_KEY_NAMES: Final[Mapping[str, str]] = {
    b.id: b.vault_key for b in PROVIDER_BRANDS if b.vault_key is not None
}

BUILTIN_PROVIDERS: Final[frozenset[str]] = frozenset(
    b.id for b in PROVIDER_BRANDS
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

    def _make_key_getter(key_name: str, legacy_name: str | None = None) -> Callable[[], str | None]:
        def _get() -> str | None:
            if vault.has(key_name):
                return vault.get(key_name)
            if legacy_name is not None and vault.has(legacy_name):
                val = vault.get(legacy_name)
                vault.set(key_name, val)
                vault.delete(legacy_name)
                return val
            return None

        return _get

    for brand in PROVIDER_BRANDS:
        if brand.id == "anthropic":
            providers[brand.id] = AnthropicProvider(
                key_getter=_make_key_getter(brand.vault_key or "llm.anthropic", brand.id),
                transport=transport,
            )
        elif brand.id == "gemini":
            providers[brand.id] = GeminiProvider(
                key_getter=_make_key_getter(brand.vault_key or "llm.gemini", brand.id),
                transport=transport,
            )
        elif brand.id in _BUILTIN_CLI_PROVIDER_FACTORIES:
            providers[brand.id] = _BUILTIN_CLI_PROVIDER_FACTORIES[brand.id]()
        elif brand.keyless or brand.vault_key is None:
            providers[brand.id] = OpenAICompatProvider(
                name=brand.id,
                base_url=PRESETS[brand.id],
                key_getter=_nil_key_getter,
                keyless=True,
                confirmed_remote=not brand.local,
                transport=transport,
            )
        else:
            providers[brand.id] = OpenAICompatProvider(
                name=brand.id,
                base_url=PRESETS[brand.id],
                key_getter=_make_key_getter(brand.vault_key, brand.id),
                keyless=False,
                confirmed_remote=True,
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
            legacy = vk[4:] if vk.startswith("llm.") and len(vk) > 4 else None
            kg = _make_key_getter(vk, legacy)

        providers[ep.name] = OpenAICompatProvider(
            name=ep.name,
            base_url=ep.base_url,
            key_getter=kg,
            keyless=ep.keyless,
            confirmed_remote=ep.confirmed_remote,
            transport=transport,
        )

    return providers


def has_any_configured_api_key(vault: SecretVault) -> bool:
    """Return True when at least one keyed LLM brand has a stored key in the vault."""
    return _has_any_api_key(vault, VAULT_KEY_NAMES)


def pick_cross_family_antigravity_model(coder_model: str) -> str:
    """Select an Antigravity session model from a distinct family for independent review."""
    _coder, reviewer, _alt = pick_cli_default_models(
        "antigravity_cli",
        _SEED_MODELS,
        coder_model=coder_model,
    )
    return reviewer


def build_zero_key_default_routes(
    *,
    coder_model: str | None = None,
    reviewer_model: str | None = None,
) -> dict[str, Route]:
    """Build default all-purpose routes backed by CLI session quota."""
    return build_cli_mode_routes(
        "antigravity_cli",
        _SEED_MODELS,
        coder_model=coder_model,
        reviewer_model=reviewer_model,
    )


def resolve_project_zero_key_routes(
    *,
    s_json: Mapping[str, object],
    vault: SecretVault,
    providers: Mapping[str, ProviderClient],
    global_mode: ExecutionMode = DEFAULT_EXECUTION_MODE,
    registry: ModelRegistry | None = None,
) -> dict[str, Route]:
    """Resolve CLI default routes according to execution mode and Vault keys."""
    models = registry.list() if registry is not None else _SEED_MODELS
    routes, _source = resolve_mode_default_routes(
        s_json=s_json,
        vault=vault,
        providers=providers,
        brands=PROVIDER_BRANDS,
        vault_key_names=VAULT_KEY_NAMES,
        models=models,
        global_mode=global_mode,
    )
    return routes


def make_execution_mode_default_routes_fn(
    *,
    session_factory: sessionmaker[Session],
    vault: SecretVault,
    providers: Mapping[str, ProviderClient],
    registry: ModelRegistry | None = None,
    global_mode_getter: Callable[[], ExecutionMode] = lambda: DEFAULT_EXECUTION_MODE,
) -> Callable[[str], Mapping[str, Route]]:
    """Create a dynamic per-project fallback route resolver driven by active execution mode."""

    def _resolve(project_id: str) -> dict[str, Route]:
        with session_factory() as session:
            proj = session.get(Project, project_id)
            if proj is None:
                return {}
            s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
            models = registry.list() if registry is not None else _SEED_MODELS
            routes, _source = resolve_mode_default_routes(
                s_json=s_json,
                vault=vault,
                providers=providers,
                brands=PROVIDER_BRANDS,
                vault_key_names=VAULT_KEY_NAMES,
                models=models,
                global_mode=global_mode_getter(),
            )
            return routes

    return _resolve


def make_antigravity_default_routes_fn(
    *,
    session_factory: sessionmaker[Session],
    vault: SecretVault,
    providers: Mapping[str, ProviderClient],
) -> Callable[[str], Mapping[str, Route]]:
    """Backwards-compatible alias for make_execution_mode_default_routes_fn."""
    return make_execution_mode_default_routes_fn(
        session_factory=session_factory,
        vault=vault,
        providers=providers,
    )


def load_routes_from_db(
    session_factory: sessionmaker[Session],
    project_id: str,
    *,
    default_routes_for: Callable[[str], Mapping[str, Route]] | None = None,
    data_root: Path | None = None,
) -> dict[str, Route]:
    """Load configured task routes from 4-tier global/project inheritance or legacy settings."""
    with session_factory() as session:
        proj = session.get(Project, project_id)
        if proj is None:
            return {}
        s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
        has_tier_cfg = "use_global_models" in s_json or "model_tiers" in s_json
        has_global_file = data_root is not None and global_model_tiers_path(data_root).is_file()

        llm_cfg = s_json.get("llm", {}) if isinstance(s_json, dict) else {}
        routes_raw = llm_cfg.get("routes", {}) if isinstance(llm_cfg, dict) else {}

        if has_tier_cfg or has_global_file:
            global_prof = load_global_model_tiers(data_root, _SEED_MODELS)
            _use_g, _ov, effective, _inh = resolve_project_model_tiers(
                s_json,
                global_profile=global_prof,
            )
            legacy_map = tiers_to_legacy_routes(effective)
            return {
                purpose: Route(
                    provider=str(entry["provider"]),
                    model=str(entry["model"]),
                )
                for purpose, entry in legacy_map.items()
                if purpose != "default"
            }

        explicit: dict[str, Route] = {}
        if isinstance(routes_raw, dict):
            for purpose, rinfo in routes_raw.items():
                if isinstance(rinfo, dict):
                    p = rinfo.get("provider")
                    m = rinfo.get("model")
                    if isinstance(p, str) and isinstance(m, str):
                        fb_p_raw = rinfo.get("fallback_provider")
                        fb_m_raw = rinfo.get("fallback_model")
                        fb_p = (
                            fb_p_raw.strip()
                            if isinstance(fb_p_raw, str) and fb_p_raw.strip()
                            else None
                        )
                        fb_m = (
                            fb_m_raw.strip()
                            if isinstance(fb_m_raw, str) and fb_m_raw.strip()
                            else None
                        )
                        explicit[purpose] = Route(
                            provider=p,
                            model=m,
                            fallback_provider=fb_p,
                            fallback_model=fb_m,
                        )
        default_route = explicit.get("default")
        result: dict[str, Route] = {}
        for purpose in PURPOSES:
            if purpose in explicit:
                result[purpose] = explicit[purpose]
            elif default_route is not None:
                result[purpose] = default_route
        for key, route in explicit.items():
            if key not in result and key != "default":
                result[key] = route
        if result or explicit:
            return result
    if default_routes_for is not None:
        return dict(default_routes_for(project_id))
    return {}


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
        if worker_fam is None:
            cli_raw = s_json.get("cli_worker")
            cli_cfg = cli_raw if isinstance(cli_raw, dict) else {}
            cli_tool = cli_cfg.get("active_tool_id")
            cli_model = cli_cfg.get("active_model_id")
            if isinstance(cli_model, str) and cli_model.strip():
                worker_fam = infer_model_family("antigravity_cli", cli_model.strip())
            elif cli_tool == "antigravity":
                worker_fam = infer_model_family("antigravity_cli", DEFAULT_ANTIGRAVITY_MODEL)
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
    default_routes_for: Callable[[str], Mapping[str, Route]] | None = None,
    auto_zero_key_defaults: bool = False,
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
    fallback_routes = default_routes_for
    if fallback_routes is None and auto_zero_key_defaults:
        fallback_routes = make_antigravity_default_routes_fn(
            session_factory=session_factory,
            vault=vault,
            providers=providers,
        )
    r_for = (
        routes_for
        if routes_for is not None
        else (lambda pid: load_routes_from_db(session_factory, pid, default_routes_for=fallback_routes))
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
