"""Vendor-agnostic execution mode resolution and preflight readiness checks."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Literal, Protocol

from pydantic import ConfigDict, Field

from app.core.config import ExecutionMode
from app.core.security import SecretVault
from app.core.types import FrozenModel, ProbeResult
from app.llm.router import Route
from app.llm.types import PURPOSES, ModelInfo, ProviderClient, infer_model_family

VALID_EXECUTION_MODES: frozenset[str] = frozenset({"cli", "direct_api", "hybrid"})


class BrandLike(Protocol):
    """Minimal read-only provider brand attributes consumed by execution mode logic."""

    @property
    def id(self) -> str: ...

    @property
    def vault_key(self) -> str | None: ...

    @property
    def keyless(self) -> bool: ...

    @property
    def local(self) -> bool: ...


class ExecutionModePreflight(FrozenModel):
    """Structured readiness report for the active global/project execution mode."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: ExecutionMode
    global_mode: ExecutionMode
    source: Literal["project", "global"]
    ready: bool
    status: Literal["ready", "action_required"]
    summary: str
    missing_requirements: list[str] = Field(default_factory=list)
    configured_api_providers: list[str] = Field(default_factory=list)
    available_cli_providers: list[str] = Field(default_factory=list)
    available_worker_adapters: list[str] = Field(default_factory=list)
    active_cli_provider: str | None = None
    active_coder_tool: str | None = None
    active_reviewer_tool: str | None = None


def normalize_execution_mode(raw: object, default: ExecutionMode = "hybrid") -> ExecutionMode:
    """Normalize arbitrary raw input into a valid ExecutionMode literal."""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned == "cli":
            return "cli"
        if cleaned == "direct_api":
            return "direct_api"
        if cleaned == "hybrid":
            return "hybrid"
    return default


def configured_api_brands(
    vault: SecretVault | None,
    vault_key_names: Mapping[str, str],
) -> list[str]:
    """Return sorted brand IDs that currently have an API key stored in Vault."""
    if vault is None:
        return []
    configured: list[str] = []
    for brand_id, vault_key in vault_key_names.items():
        if vault.has(vault_key) or vault.has(brand_id):
            configured.append(brand_id)
    configured.sort()
    return configured


def has_any_configured_api_key(
    vault: SecretVault | None,
    vault_key_names: Mapping[str, str],
) -> bool:
    """Return True when at least one keyed LLM brand has a stored key in Vault."""
    if vault is None:
        return False
    return any(
        vault.has(vault_key) or vault.has(brand_id)
        for brand_id, vault_key in vault_key_names.items()
    )


def is_cli_provider_available(client: ProviderClient | None) -> bool:
    """Check whether a CLI/keyless ProviderClient is ready without hardcoding brand IDs."""
    if client is None:
        return False
    is_avail = getattr(client, "is_available", None)
    if callable(is_avail):
        try:
            return bool(is_avail())
        except Exception:
            return False
    return bool(getattr(client, "keyless", False))


def _cli_provider_ids(
    providers: Mapping[str, ProviderClient],
    brands: Sequence[BrandLike],
) -> list[str]:
    """Collect CLI LLM provider IDs from registered brands and keyless non-local clients."""
    ids: list[str] = []
    seen: set[str] = set()
    for brand in brands:
        if brand.keyless and not brand.local and brand.id in providers and brand.id not in seen:
            ids.append(brand.id)
            seen.add(brand.id)
    for pid, client in providers.items():
        if pid in seen:
            continue
        if bool(getattr(client, "cli_provider", False)) or (
            bool(getattr(client, "keyless", False)) and not bool(getattr(client, "local", False))
        ):
            ids.append(pid)
            seen.add(pid)
    return ids


def list_available_cli_providers(
    providers: Mapping[str, ProviderClient],
    *,
    brands: Sequence[BrandLike],
) -> list[str]:
    """List CLI LLM provider IDs whose binary/session is currently available."""
    return [
        pid
        for pid in _cli_provider_ids(providers, brands)
        if is_cli_provider_available(providers.get(pid))
    ]


def find_available_cli_provider(
    providers: Mapping[str, ProviderClient],
    *,
    brands: Sequence[BrandLike],
    preferred: str | None = None,
) -> str | None:
    """Return preferred available CLI provider ID or the first available CLI provider."""
    available = list_available_cli_providers(providers, brands=brands)
    if not available:
        return None
    if preferred:
        pref_clean = preferred.strip()
        if pref_clean in available:
            return pref_clean
    return available[0]


def _extract_version_score(model_id: str) -> int:
    """Extract a comparable numeric version score (e.g. '5-5' -> 55, '4' -> 40, '3.8' -> 38)."""
    import re

    m = re.search(r"(\d+)[.-](\d+)", model_id)
    if m:
        return int(m.group(1)) * 10 + int(m.group(2))
    m_single = re.search(r"(\d+)", model_id)
    if m_single:
        return int(m_single.group(1)) * 10
    return 0


def _strip_effort_suffix(model_id: str) -> tuple[str, str]:
    """Split trailing effort tier (-xhigh/-high/-medium/-low) from a model ID."""
    lower = model_id.lower()
    for tier in ("xhigh", "high", "medium", "low"):
        suffix = f"-{tier}"
        if lower.endswith(suffix):
            return model_id[: -len(suffix)], tier
    return model_id, ""


def _base_capability_rank(model_id: str) -> int:
    """Dynamic capability tier score for coding/reasoning models (higher is stronger)."""
    lower = model_id.lower()
    if any(tok in lower for tok in ("flash", "mini", "haiku", "lite", "nano")):
        return 20
    if "neon" in lower:
        return 100
    if "hydrogen" in lower:
        return 92
    if "opus" in lower:
        return 88
    if "sonnet" in lower:
        return 84
    if "pro" in lower:
        return 78
    if "argon" in lower:
        return 74
    if any(tok in lower for tok in ("gpt-5", "o3", "o4")):
        return 72
    if "gpt-4" in lower:
        return 66
    if "gpt-oss" in lower:
        return 55
    return 45


def _score_coder_model(model_id: str) -> tuple[int, int, int, str]:
    """Score candidate model for heavy coding/reasoning (prefers Neon/strongest + high tier)."""
    _base, tier = _strip_effort_suffix(model_id)
    tier_score = {"high": 30, "xhigh": 25, "medium": 18, "": 14, "low": 6}.get(tier, 10)
    return (_base_capability_rank(model_id), tier_score, _extract_version_score(model_id), model_id)


def _score_chat_model(model_id: str, coder_base: str) -> tuple[int, int, int, int, str]:
    """Score candidate model for interactive chat (prefers same coder base at medium tier)."""
    base, tier = _strip_effort_suffix(model_id)
    same_base = 1 if base.lower() == coder_base.lower() else 0
    tier_score = {"medium": 30, "high": 24, "": 16, "low": 10, "xhigh": 8}.get(tier, 10)
    return (
        same_base,
        _base_capability_rank(model_id),
        tier_score,
        _extract_version_score(model_id),
        model_id,
    )


def _score_fast_model(model_id: str) -> tuple[int, int, int, str]:
    """Score candidate model for Tier-1 fast/low-quota tasks (preflight, summarize, research)."""
    lower = model_id.lower()
    _base, tier = _strip_effort_suffix(model_id)
    is_fast_family = 2 if any(tok in lower for tok in ("flash", "mini", "haiku", "lite", "nano")) else (
        1 if tier == "low" else 0
    )
    tier_score = {"medium": 24, "low": 20, "": 16, "high": 10, "xhigh": 4}.get(tier, 10)
    return (is_fast_family, tier_score, _extract_version_score(model_id), model_id)


def _score_reviewer_model(
    provider_id: str,
    model_id: str,
    excluded_families: set[str],
) -> tuple[int, int, int, int, str]:
    """Score cross-family reviewer model (strictly prefers alternate family + strong high tier)."""
    fam = infer_model_family(provider_id, model_id)
    cross_family = 1 if fam not in excluded_families else 0
    _base, tier = _strip_effort_suffix(model_id)
    tier_score = {"high": 30, "medium": 22, "xhigh": 20, "": 16, "low": 6}.get(tier, 10)
    return (
        cross_family,
        _base_capability_rank(model_id),
        tier_score,
        _extract_version_score(model_id),
        model_id,
    )


def pick_cli_default_models(
    provider_id: str,
    models: Sequence[ModelInfo],
    *,
    coder_model: str | None = None,
    reviewer_model: str | None = None,
) -> tuple[str, str, str]:
    """Dynamically select coder, cross-family reviewer, and alternate reviewer IDs from catalog."""
    provider_ids = [m.id for m in models if m.provider == provider_id]
    if coder_model and coder_model.strip():
        coder = coder_model.strip()
    elif provider_ids:
        coder = max(provider_ids, key=_score_coder_model)
    else:
        coder = f"{provider_id}-coder"

    coder_fam = infer_model_family(provider_id, coder)

    if reviewer_model and reviewer_model.strip():
        reviewer = reviewer_model.strip()
    elif provider_ids:
        candidates = [mid for mid in provider_ids if mid != coder] or provider_ids
        reviewer = max(
            candidates,
            key=lambda mid: _score_reviewer_model(provider_id, mid, {coder_fam}),
        )
    else:
        reviewer = coder

    rev_fam = infer_model_family(provider_id, reviewer)

    if provider_ids:
        alt_candidates = [mid for mid in provider_ids if mid not in {coder, reviewer}] or [reviewer]
        alt_reviewer = max(
            alt_candidates,
            key=lambda mid: _score_reviewer_model(provider_id, mid, {coder_fam, rev_fam}),
        )
    else:
        alt_reviewer = reviewer

    return coder, reviewer, alt_reviewer


def build_cli_mode_routes(
    provider_id: str,
    models: Sequence[ModelInfo],
    *,
    coder_model: str | None = None,
    reviewer_model: str | None = None,
) -> dict[str, Route]:
    """Construct complete tier-aware all-purpose routes backed by a synced provider catalog."""
    provider_ids = [m.id for m in models if m.provider == provider_id]
    coder, reviewer, alt_reviewer = pick_cli_default_models(
        provider_id,
        models,
        coder_model=coder_model,
        reviewer_model=reviewer_model,
    )
    coder_base, _coder_tier = _strip_effort_suffix(coder)

    chat_model = (
        max(provider_ids, key=lambda mid: _score_chat_model(mid, coder_base))
        if provider_ids
        else coder
    )
    fast_model = (
        max(provider_ids, key=_score_fast_model)
        if provider_ids
        else chat_model
    )

    coder_route = Route(
        provider=provider_id,
        model=coder,
        fallback_provider=provider_id,
        fallback_model=reviewer,
    )
    chat_route = Route(
        provider=provider_id,
        model=chat_model,
        fallback_provider=provider_id,
        fallback_model=reviewer,
    )
    fast_route = Route(
        provider=provider_id,
        model=fast_model,
        fallback_provider=provider_id,
        fallback_model=reviewer,
    )
    reviewer_route = Route(
        provider=provider_id,
        model=reviewer,
        fallback_provider=provider_id,
        fallback_model=alt_reviewer,
    )

    routes: dict[str, Route] = {"default": coder_route}
    for purpose in PURPOSES:
        if purpose in ("audit", "red_team"):
            routes[purpose] = reviewer_route
        elif purpose == "chat":
            routes[purpose] = chat_route
        elif purpose in ("research", "preflight", "summarize"):
            routes[purpose] = fast_route
        else:
            routes[purpose] = coder_route
    return routes


def resolve_project_execution_mode(
    s_json: Mapping[str, object],
    *,
    global_mode: ExecutionMode = "hybrid",
) -> tuple[ExecutionMode, Literal["project", "global"], str | None]:
    """Extract effective execution mode, override source, and preferred CLI LLM provider."""
    exec_raw = s_json.get("execution")
    exec_cfg = exec_raw if isinstance(exec_raw, Mapping) else {}
    llm_raw = s_json.get("llm")
    llm_cfg = llm_raw if isinstance(llm_raw, Mapping) else {}

    raw_mode = (
        s_json.get("execution_mode")
        or exec_cfg.get("mode")
        or llm_cfg.get("execution_mode")
    )
    if isinstance(raw_mode, str) and raw_mode.strip().lower() in VALID_EXECUTION_MODES:
        mode = normalize_execution_mode(raw_mode, global_mode)
        source: Literal["project", "global"] = "project"
    else:
        mode = normalize_execution_mode(global_mode, "hybrid")
        source = "global"

    pref_raw = exec_cfg.get("cli_provider") or llm_cfg.get("cli_provider")
    preferred_cli = pref_raw.strip() if isinstance(pref_raw, str) and pref_raw.strip() else None
    return mode, source, preferred_cli


def resolve_mode_default_routes(
    *,
    s_json: Mapping[str, object],
    vault: SecretVault | None,
    providers: Mapping[str, ProviderClient],
    brands: Sequence[BrandLike],
    vault_key_names: Mapping[str, str],
    models: Sequence[ModelInfo],
    global_mode: ExecutionMode = "hybrid",
) -> tuple[dict[str, Route], str]:
    """Resolve implicit fallback routes according to active execution mode and privacy rules."""
    llm_raw = s_json.get("llm")
    llm_cfg = llm_raw if isinstance(llm_raw, Mapping) else {}
    priv_raw = llm_cfg.get("privacy")
    priv_cfg = priv_raw if isinstance(priv_raw, Mapping) else {}
    if bool(priv_cfg.get("local_only", False)):
        return {}, "local_only"

    mode, _source, preferred_cli = resolve_project_execution_mode(s_json, global_mode=global_mode)
    if mode == "direct_api":
        return {}, "direct_api"
    if mode == "hybrid" and has_any_configured_api_key(vault, vault_key_names):
        return {}, "direct_api"

    cli_provider = find_available_cli_provider(
        providers,
        brands=brands,
        preferred=preferred_cli,
    )
    if cli_provider is None:
        return {}, mode

    cli_raw = s_json.get("cli_worker")
    cli_cfg = cli_raw if isinstance(cli_raw, Mapping) else {}
    coder_model_raw = cli_cfg.get("active_model_id")
    coder_model = (
        coder_model_raw.strip()
        if isinstance(coder_model_raw, str) and coder_model_raw.strip()
        else None
    )

    rev_raw = s_json.get("reviewer_worker")
    rev_cfg = rev_raw if isinstance(rev_raw, Mapping) else {}
    rev_model_raw = rev_cfg.get("model_id")
    rev_model = (
        rev_model_raw.strip()
        if isinstance(rev_model_raw, str) and rev_model_raw.strip()
        else None
    )
    return (
        build_cli_mode_routes(
            cli_provider,
            models,
            coder_model=coder_model,
            reviewer_model=rev_model,
        ),
        cli_provider,
    )


def _route_providers_from_settings(s_json: Mapping[str, object]) -> list[str]:
    llm_raw = s_json.get("llm")
    llm_cfg = llm_raw if isinstance(llm_raw, Mapping) else {}
    routes_raw = llm_cfg.get("routes")
    if not isinstance(routes_raw, Mapping):
        return []
    provs: list[str] = []
    seen: set[str] = set()
    for info in routes_raw.values():
        if isinstance(info, Mapping):
            prov = info.get("provider")
            if isinstance(prov, str) and prov.strip() and prov.strip() not in seen:
                clean = prov.strip()
                provs.append(clean)
                seen.add(clean)
    return provs


def evaluate_execution_mode_preflight(
    *,
    s_json: Mapping[str, object],
    global_mode: ExecutionMode,
    vault: SecretVault | None,
    providers: Mapping[str, ProviderClient],
    brands: Sequence[BrandLike],
    vault_key_names: Mapping[str, str],
    worker_probes: Mapping[str, ProbeResult] | None = None,
    installed_cli_tools: Iterable[str] = (),
    tool_aliases: Mapping[str, str] | None = None,
) -> ExecutionModePreflight:
    """Evaluate readiness and exact missing requirements for the project's execution mode."""
    mode, source, preferred_cli = resolve_project_execution_mode(s_json, global_mode=global_mode)
    api_providers = configured_api_brands(vault, vault_key_names)
    cli_providers = list_available_cli_providers(providers, brands=brands)
    active_cli = find_available_cli_provider(providers, brands=brands, preferred=preferred_cli)

    local_brands = {b.id for b in brands if b.local}

    cli_raw = s_json.get("cli_worker")
    cli_cfg = cli_raw if isinstance(cli_raw, Mapping) else {}
    coder_raw = cli_cfg.get("active_tool_id")
    active_coder = coder_raw.strip() if isinstance(coder_raw, str) and coder_raw.strip() else None

    rev_raw = s_json.get("reviewer_worker")
    rev_cfg = rev_raw if isinstance(rev_raw, Mapping) else {}
    rev_raw_tool = rev_cfg.get("tool_id") or cli_cfg.get("reviewer_tool_id")
    active_reviewer = (
        rev_raw_tool.strip() if isinstance(rev_raw_tool, str) and rev_raw_tool.strip() else None
    )

    available_workers = sorted(
        name for name, probe in (worker_probes or {}).items() if probe.ok
    )
    installed_tools_set = {t.strip() for t in installed_cli_tools if t.strip()}

    explicit_providers = _route_providers_from_settings(s_json)
    missing: list[str] = []

    if mode == "direct_api":
        if explicit_providers:
            for prov in explicit_providers:
                if prov in local_brands or prov in api_providers:
                    continue
                if prov in cli_providers:
                    missing.append(
                        f"Route provider '{prov}' is a CLI provider, but mode is Direct API."
                    )
                else:
                    missing.append(f"Missing API key in Vault for configured provider '{prov}'.")
        elif not api_providers:
            missing.append(
                "No Direct API key configured in Vault. Add an Anthropic, OpenAI, Gemini, or "
                "DeepSeek key in Settings -> Providers & Keys."
            )
    elif mode == "cli":
        has_valid_explicit = any(
            (p in local_brands or p in api_providers or p in cli_providers)
            for p in explicit_providers
        )
        if not cli_providers and not has_valid_explicit:
            missing.append(
                "No CLI subscription LLM provider is ready. Authenticate a CLI provider or switch "
                "to Hybrid / Direct API mode."
            )
        aliased_coder = (tool_aliases or {}).get(active_coder, active_coder) if active_coder else ""
        if (
            active_coder
            and (worker_probes is not None or installed_cli_tools)
            and active_coder not in installed_tools_set
            and active_coder not in available_workers
            and aliased_coder not in available_workers
        ):
            missing.append(
                f"Selected coding CLI tool '{active_coder}' executable was not detected."
            )
        elif (
            worker_probes is not None
            and not available_workers
            and not installed_tools_set
        ):
            missing.append(
                "No coding CLI worker binary is installed or ready. Verify a built-in CLI or "
                "add a Custom CLI manifest in Settings -> Workers."
            )
    else:  # hybrid
        has_valid_explicit = any(
            (p in local_brands or p in api_providers or p in cli_providers)
            for p in explicit_providers
        )
        if not api_providers and not cli_providers and not has_valid_explicit:
            missing.append(
                "No Direct API key or CLI subscription provider is available. Add an API key or "
                "authenticate a CLI provider."
            )

    ready = len(missing) == 0
    if ready:
        if mode == "cli":
            provider_note = active_cli or (explicit_providers[0] if explicit_providers else "local")
            summary = f"CLI mode ready via {provider_note} (zero paid API keys required)."
        elif mode == "direct_api":
            target = ", ".join(explicit_providers or api_providers)
            summary = f"Direct API mode ready ({target})."
        else:
            if api_providers:
                summary = f"Hybrid mode ready (API keys: {', '.join(api_providers)})."
            elif active_cli:
                summary = f"Hybrid mode ready (zero-key CLI fallback: {active_cli})."
            else:
                summary = "Hybrid mode ready."
    else:
        summary = missing[0]

    return ExecutionModePreflight(
        mode=mode,
        global_mode=normalize_execution_mode(global_mode, "hybrid"),
        source=source,
        ready=ready,
        status="ready" if ready else "action_required",
        summary=summary,
        missing_requirements=missing,
        configured_api_providers=api_providers,
        available_cli_providers=cli_providers,
        available_worker_adapters=available_workers,
        active_cli_provider=active_cli,
        active_coder_tool=active_coder,
        active_reviewer_tool=active_reviewer,
    )
