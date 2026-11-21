"""Unified single-source model & CLI worker profile synchronization (V6-P5)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from pydantic import ConfigDict

from app.core.config import ExecutionMode
from app.core.security import SecretVault
from app.core.types import FrozenModel
from app.llm.execution_mode import (
    is_cli_provider_available,
    resolve_project_execution_mode,
)
from app.llm.types import ModelInfo, ProviderClient, infer_model_family

__all__ = [
    "UnifiedModelProfile",
    "apply_unified_selection",
    "provider_for_tool_id",
    "resolve_unified_profile",
    "tool_id_for_provider",
]

_TOOL_TO_PROVIDER: Final[dict[str, str]] = {
    "antigravity": "antigravity_cli",
    "agy_headless": "antigravity_cli",
    "antigravity_cli": "antigravity_cli",
    "claude_code": "anthropic",
    "gemini_cli": "gemini",
    "codex": "openai",
    "opencode": "antigravity_cli",
    "aider": "openai",
}

_PROVIDER_TO_TOOL: Final[dict[str, str]] = {
    "antigravity_cli": "antigravity",
    "anthropic": "claude_code",
    "gemini": "gemini_cli",
    "openai": "codex",
}

_STRONG_PURPOSES: Final[tuple[str, ...]] = (
    "default",
    "chat",
    "decompose",
    "inception",
    "diagnose",
)
_FAST_PURPOSES: Final[tuple[str, ...]] = ("preflight", "research", "summarize")
_REVIEW_PURPOSES: Final[tuple[str, ...]] = ("audit", "red_team")

_FAST_TOKENS: Final[tuple[str, ...]] = (
    "flash",
    "mini",
    "haiku",
    "nano",
    "lite",
    "argon",
    "low",
    "fast",
    "small",
)
_STRONG_TOKENS: Final[tuple[str, ...]] = (
    "opus",
    "sonnet",
    "pro",
    "high",
    "neon",
    "gpt-5",
    "o3",
    "o4",
    "codex",
    "reasoner",
)


class UnifiedModelProfile(FrozenModel):
    """Canonical single-source view of a project's CLI tool + 2-tier model profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    active_tool_id: str
    active_provider: str
    primary_model: str
    fast_provider: str
    fast_model: str
    reviewer_provider: str
    reviewer_model: str
    execution_mode: ExecutionMode
    ready: bool
    summary: str


def provider_for_tool_id(tool_id: str | None, fallback_provider: str = "antigravity_cli") -> str:
    """Resolve the canonical LLM provider ID for a coding CLI tool ID."""
    if not tool_id:
        return fallback_provider
    cleaned = tool_id.strip().lower()
    return _TOOL_TO_PROVIDER.get(cleaned, fallback_provider)


def tool_id_for_provider(provider_id: str | None, fallback_tool: str = "antigravity") -> str:
    """Resolve the default coding CLI tool ID for an LLM provider ID."""
    if not provider_id:
        return fallback_tool
    cleaned = provider_id.strip().lower()
    return _PROVIDER_TO_TOOL.get(cleaned, fallback_tool)


def _score_fast_candidate(model: ModelInfo, *, same_provider: bool) -> tuple[int, float, str]:
    mid = model.id.lower()
    fast_hit = 1 if any(tok in mid for tok in _FAST_TOKENS) else 0
    strong_pen = -1 if any(tok in mid for tok in ("opus", "high", "pro", "ultra")) else 0
    cost = (model.input_price_per_mtok or 0.0) + (model.output_price_per_mtok or 0.0)
    return (
        (10 if same_provider else 0) + (5 * fast_hit) + strong_pen,
        -cost,
        mid,
    )


def _score_reviewer_candidate(
    model: ModelInfo,
    *,
    primary_family: str,
    same_provider: bool,
) -> tuple[int, int, str]:
    mid = model.id.lower()
    fam = infer_model_family(model.provider, model.id)
    cross_fam = 1 if (fam and primary_family and fam != primary_family) else 0
    strong_hit = 1 if any(tok in mid for tok in _STRONG_TOKENS) else 0
    return (
        (20 * cross_fam) + (5 if same_provider else 0) + (3 * strong_hit),
        model.context_window or 0,
        mid,
    )


def _pick_fast_model(
    provider_id: str,
    primary_model_id: str,
    catalog_models: Sequence[ModelInfo],
) -> tuple[str, str]:
    same = [m for m in catalog_models if m.provider == provider_id and m.id != primary_model_id]
    if same:
        best = max(same, key=lambda m: _score_fast_candidate(m, same_provider=True))
        if any(tok in best.id.lower() for tok in _FAST_TOKENS):
            return best.provider, best.id
    return provider_id, primary_model_id


def _pick_reviewer_model(
    provider_id: str,
    primary_model_id: str,
    catalog_models: Sequence[ModelInfo],
) -> tuple[str, str]:
    primary_fam = infer_model_family(provider_id, primary_model_id)
    candidates = [m for m in catalog_models if not (m.provider == provider_id and m.id == primary_model_id)]
    if not candidates:
        return provider_id, primary_model_id
    # Prefer cross-family models on the same provider first (zero extra API key needed for CLI providers)
    same_prov_cross = [
        m
        for m in candidates
        if m.provider == provider_id and infer_model_family(m.provider, m.id) != primary_fam
    ]
    pool = same_prov_cross if same_prov_cross else candidates
    best = max(
        pool,
        key=lambda m: _score_reviewer_candidate(
            m,
            primary_family=primary_fam,
            same_provider=(m.provider == provider_id),
        ),
    )
    return best.provider, best.id


def apply_unified_selection(
    s_json: Mapping[str, object],
    *,
    tool_id: str | None,
    provider_id: str,
    primary_model_id: str,
    catalog_models: Sequence[ModelInfo],
    preserve_custom_overrides: bool = False,
    execution_mode: ExecutionMode | None = None,
) -> dict[str, Any]:
    """Atomically synchronize cli_worker, model_preference, reviewer_worker, and llm.routes."""
    out: dict[str, Any] = dict(s_json)
    eff_provider = provider_id.strip() or provider_for_tool_id(tool_id)
    eff_tool = (tool_id.strip() if tool_id and tool_id.strip() else tool_id_for_provider(eff_provider))
    eff_model = primary_model_id.strip()

    fast_provider, fast_model = _pick_fast_model(eff_provider, eff_model, catalog_models)
    rev_provider, rev_model = _pick_reviewer_model(eff_provider, eff_model, catalog_models)

    fallback_provider = rev_provider if (rev_provider, rev_model) != (eff_provider, eff_model) else None
    fallback_model = rev_model if fallback_provider is not None else None

    raw_llm = out.get("llm")
    llm_cfg: dict[str, Any] = dict(raw_llm) if isinstance(raw_llm, Mapping) else {}
    raw_routes = llm_cfg.get("routes")
    existing_routes: dict[str, Any] = dict(raw_routes) if isinstance(raw_routes, Mapping) else {}

    new_routes: dict[str, Any] = {}

    def _route_dict(
        prov: str,
        mod: str,
        *,
        fb_prov: str | None = None,
        fb_mod: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {"provider": prov, "model": mod, "custom": False}
        if fb_prov and fb_mod:
            entry["fallback_provider"] = fb_prov
            entry["fallback_model"] = fb_mod
        return entry

    desired: dict[str, dict[str, Any]] = {}
    for p in _STRONG_PURPOSES:
        desired[p] = _route_dict(
            eff_provider, eff_model, fb_prov=fallback_provider, fb_mod=fallback_model
        )
    for p in _FAST_PURPOSES:
        desired[p] = _route_dict(
            fast_provider, fast_model, fb_prov=eff_provider, fb_mod=eff_model
        )
    for p in _REVIEW_PURPOSES:
        desired[p] = _route_dict(
            rev_provider, rev_model, fb_prov=eff_provider, fb_mod=eff_model
        )

    for purpose_key, target_entry in desired.items():
        prev = existing_routes.get(purpose_key)
        if preserve_custom_overrides and isinstance(prev, Mapping) and bool(prev.get("custom", False)):
            new_routes[purpose_key] = dict(prev)
        else:
            new_routes[purpose_key] = target_entry

    llm_cfg["routes"] = new_routes
    out["llm"] = llm_cfg
    out["model_preference"] = {
        "provider": eff_provider,
        "model": eff_model,
        "fast_provider": fast_provider,
        "fast_model": fast_model,
        "reviewer_provider": rev_provider,
        "reviewer_model": rev_model,
    }
    out["cli_worker"] = {
        "active_tool_id": eff_tool,
        "active_model_id": eff_model,
        "auto_sync_models": True,
    }
    out["reviewer_worker"] = {
        "active_tool_id": tool_id_for_provider(rev_provider, fallback_tool=eff_tool),
        "active_model_id": rev_model,
    }
    if execution_mode is not None:
        out["execution_mode"] = execution_mode
        raw_exec = out.get("execution")
        exec_cfg = dict(raw_exec) if isinstance(raw_exec, Mapping) else {}
        exec_cfg["mode"] = execution_mode
        out["execution"] = exec_cfg

    return out


def resolve_unified_profile(
    s_json: Mapping[str, object],
    *,
    global_mode: ExecutionMode,
    vault: SecretVault | None,
    providers: Mapping[str, ProviderClient],
    catalog_models: Sequence[ModelInfo],
) -> UnifiedModelProfile:
    """Compute a single coherent UnifiedModelProfile from project settings and available providers."""
    mode, _source, _cli_prov = resolve_project_execution_mode(s_json, global_mode=global_mode)
    raw_cli = s_json.get("cli_worker")
    cli_cfg = raw_cli if isinstance(raw_cli, Mapping) else {}
    raw_pref = s_json.get("model_preference")
    pref_cfg = raw_pref if isinstance(raw_pref, Mapping) else {}
    raw_llm = s_json.get("llm")
    llm_cfg = raw_llm if isinstance(raw_llm, Mapping) else {}
    raw_routes = llm_cfg.get("routes")
    routes = raw_routes if isinstance(raw_routes, Mapping) else {}

    def _route_pair(key: str) -> tuple[str | None, str | None]:
        entry = routes.get(key)
        if isinstance(entry, Mapping):
            p = str(entry.get("provider", "")).strip() or None
            m = str(entry.get("model", "")).strip() or None
            return p, m
        return None, None

    chat_p, chat_m = _route_pair("chat")
    def_p, def_m = _route_pair("default")

    active_tool = str(cli_cfg.get("active_tool_id") or "").strip()
    active_provider = (
        str(pref_cfg.get("provider") or "").strip()
        or chat_p
        or def_p
        or provider_for_tool_id(active_tool or None)
    )
    if not active_tool:
        active_tool = tool_id_for_provider(active_provider)

    primary_model = (
        str(cli_cfg.get("active_model_id") or "").strip()
        or str(pref_cfg.get("model") or "").strip()
        or chat_m
        or def_m
        or ""
    )
    if not primary_model and catalog_models:
        same = [m for m in catalog_models if m.provider == active_provider]
        primary_model = same[0].id if same else catalog_models[0].id

    fast_p, fast_m = _route_pair("preflight")
    if not fast_p or not fast_m:
        fast_p, fast_m = _pick_fast_model(active_provider, primary_model, catalog_models)

    rev_p, rev_m = _route_pair("audit")
    if not rev_p or not rev_m:
        rev_p, rev_m = _pick_reviewer_model(active_provider, primary_model, catalog_models)

    client = providers.get(active_provider)
    ready = False
    if client is not None and (
        is_cli_provider_available(client)
        or bool(getattr(client, "local", False))
        or (
            vault is not None
            and (vault.has(active_provider) or vault.has(f"{active_provider}_api_key"))
        )
    ):
        ready = True

    summary = (
        f"{active_tool} -> {active_provider}/{primary_model or 'unconfigured'} "
        f"(fast: {fast_model_label(fast_m)}, review: {rev_m})"
    )
    return UnifiedModelProfile(
        active_tool_id=active_tool,
        active_provider=active_provider,
        primary_model=primary_model,
        fast_provider=fast_p,
        fast_model=fast_m,
        reviewer_provider=rev_p,
        reviewer_model=rev_m,
        execution_mode=mode,
        ready=ready,
        summary=summary,
    )


def fast_model_label(model_id: str) -> str:
    return model_id or "auto"
