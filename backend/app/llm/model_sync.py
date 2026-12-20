"""Unified single-source model & CLI worker profile synchronization (V6-P5)."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import ConfigDict, Field

from app.core.config import DEFAULT_EXECUTION_MODE, ExecutionMode
from app.core.security import SecretVault
from app.core.types import FrozenModel
from app.llm.types import ModelInfo, ProviderClient, infer_model_family


def is_cli_provider_available(client: ProviderClient) -> bool:
    """Return True when a CLI subscription provider reports local readiness."""
    if not bool(getattr(client, "cli_provider", False)):
        return False
    check = getattr(client, "is_available", None)
    if callable(check):
        try:
            return bool(check())
        except Exception as exc:
            logger.debug("CLI availability probe failed: %s", exc.__class__.__name__)
            return False
    return False


def resolve_project_execution_mode(
    s_json: Mapping[str, object],
    *,
    global_mode: ExecutionMode = DEFAULT_EXECUTION_MODE,
) -> tuple[ExecutionMode, str, str]:
    """Resolve effective execution mode, source, and default CLI provider cleanly."""
    raw = s_json.get("execution_mode")
    if isinstance(raw, str) and raw in ("cli", "direct_api", "hybrid"):
        mode: ExecutionMode = raw  # type: ignore[assignment]  # validated against literal set
        return mode, "project", "codex_cli"
    return global_mode, "global", "codex_cli"

logger = logging.getLogger(__name__)

__all__ = [
    "GLOBAL_MODEL_TIERS_FILENAME",
    "PURPOSE_TO_TIER",
    "TIER_KEYS",
    "ModelTiersProfile",
    "PartialModelTiers",
    "ProjectModelTiersResponse",
    "TierKey",
    "TierModelSlot",
    "UnifiedModelProfile",
    "apply_project_model_tiers",
    "apply_unified_selection",
    "compute_optimal_4_tiers",
    "load_global_model_tiers",
    "provider_for_tool_id",
    "resolve_project_model_tiers",
    "resolve_unified_profile",
    "save_global_model_tiers",
    "tier_for_purpose",
    "tiers_to_legacy_routes",
    "tool_id_for_provider",
]

TierKey = Literal["tier1_architect", "tier2_coder", "tier3_reviewer", "tier4_fast"]

TIER_KEYS: Final[tuple[TierKey, ...]] = (
    "tier1_architect",
    "tier2_coder",
    "tier3_reviewer",
    "tier4_fast",
)

GLOBAL_MODEL_TIERS_FILENAME: Final[str] = "global_model_tiers.json"

PURPOSE_TO_TIER: Final[dict[str, TierKey]] = {
    "inception": "tier1_architect",
    "decompose": "tier1_architect",
    "diagnose": "tier1_architect",
    "default": "tier2_coder",
    "chat": "tier2_coder",
    "patch": "tier2_coder",
    "research": "tier2_coder",
    "audit": "tier3_reviewer",
    "red_team": "tier3_reviewer",
    "summarize": "tier4_fast",
    "preflight": "tier4_fast",
}


class TierModelSlot(FrozenModel):
    """Single canonical model slot bound to a provider and model ID (no silent fallback)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(min_length=1, max_length=120)
    model: str = Field(min_length=1, max_length=200)
    tool_id: str | None = None


class ModelTiersProfile(FrozenModel):
    """Canonical 4-tier model profile ordered from highest criticality (T1) to lightest (T4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tier1_architect: TierModelSlot
    tier2_coder: TierModelSlot
    tier3_reviewer: TierModelSlot
    tier4_fast: TierModelSlot

    def slot_for(self, tier: TierKey) -> TierModelSlot:
        """Return the resolved TierModelSlot for a given canonical TierKey."""
        if tier == "tier1_architect":
            return self.tier1_architect
        if tier == "tier2_coder":
            return self.tier2_coder
        if tier == "tier3_reviewer":
            return self.tier3_reviewer
        return self.tier4_fast


class PartialModelTiers(FrozenModel):
    """Optional per-tier project overrides; None inherits cleanly from the Global 4-Tier Profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tier1_architect: TierModelSlot | None = None
    tier2_coder: TierModelSlot | None = None
    tier3_reviewer: TierModelSlot | None = None
    tier4_fast: TierModelSlot | None = None

    def slot_for(self, tier: TierKey) -> TierModelSlot | None:
        if tier == "tier1_architect":
            return self.tier1_architect
        if tier == "tier2_coder":
            return self.tier2_coder
        if tier == "tier3_reviewer":
            return self.tier3_reviewer
        return self.tier4_fast


class ProjectModelTiersResponse(FrozenModel):
    """Resolved per-project 4-tier configuration with global inheritance metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    use_global_models: bool = True
    overrides: PartialModelTiers = Field(default_factory=PartialModelTiers)
    effective: ModelTiersProfile
    global_profile: ModelTiersProfile
    inherited_tiers: list[TierKey] = Field(default_factory=list)


def tier_for_purpose(purpose: str) -> TierKey:
    """Map any legacy or canonical LLM purpose cleanly to one of the 4 canonical tiers."""
    cleaned = purpose.strip().lower()
    return PURPOSE_TO_TIER.get(cleaned, "tier2_coder")

_TOOL_TO_PROVIDER: Final[dict[str, str]] = {
    "claude_code": "claude_cli",
    "claude_cli": "claude_cli",
    "gemini_cli": "gemini",
    "codex": "codex_cli",
    "codex_cli": "codex_cli",
    "opencode": "codex_cli",
    "aider": "openai",
}

_PROVIDER_TO_TOOL: Final[dict[str, str]] = {
    "claude_cli": "claude_code",
    "anthropic": "claude_code",
    "gemini": "gemini_cli",
    "openai": "codex",
    "codex_cli": "codex",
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
    "astra",
    "sol",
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
    small_task_provider: str = ""
    small_task_model: str = ""
    reviewer_provider: str
    reviewer_model: str
    execution_mode: ExecutionMode
    ready: bool
    summary: str


def provider_for_tool_id(tool_id: str | None, fallback_provider: str = "codex_cli") -> str:
    """Resolve the canonical LLM provider ID for a coding CLI tool ID."""
    if not tool_id:
        return fallback_provider
    cleaned = tool_id.strip().lower()
    return _TOOL_TO_PROVIDER.get(cleaned, fallback_provider)


def tool_id_for_provider(provider_id: str | None, fallback_tool: str = "codex") -> str:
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
    small_task_provider: str | None = None,
    small_task_model: str | None = None,
) -> dict[str, Any]:
    """Atomically synchronize cli_worker, model_preference, small_task_model, and llm.routes (no fallback)."""
    out: dict[str, Any] = dict(s_json)
    eff_provider = provider_id.strip() or provider_for_tool_id(tool_id)
    eff_tool = (tool_id.strip() if tool_id and tool_id.strip() else tool_id_for_provider(eff_provider))
    eff_model = primary_model_id.strip()

    raw_pref = out.get("model_preference")
    prev_pref = raw_pref if isinstance(raw_pref, Mapping) else {}

    if small_task_model is not None:
        eff_small_model = small_task_model.strip()
        eff_small_provider = (
            (small_task_provider.strip() if small_task_provider else eff_provider)
            if eff_small_model
            else ""
        )
    else:
        eff_small_model = str(prev_pref.get("small_task_model") or "").strip()
        eff_small_provider = (
            str(prev_pref.get("small_task_provider") or "").strip() or eff_provider
            if eff_small_model
            else ""
        )

    if eff_small_model:
        fast_provider = eff_small_provider or eff_provider
        fast_model = eff_small_model
    else:
        fast_provider, fast_model = _pick_fast_model(eff_provider, eff_model, catalog_models)
    rev_provider, rev_model = _pick_reviewer_model(eff_provider, eff_model, catalog_models)

    raw_llm = out.get("llm")
    llm_cfg: dict[str, Any] = dict(raw_llm) if isinstance(raw_llm, Mapping) else {}
    raw_routes = llm_cfg.get("routes")
    existing_routes: dict[str, Any] = dict(raw_routes) if isinstance(raw_routes, Mapping) else {}

    new_routes: dict[str, Any] = {}

    def _route_dict(prov: str, mod: str) -> dict[str, Any]:
        return {"provider": prov, "model": mod, "custom": False}

    desired: dict[str, dict[str, Any]] = {}
    for p in _STRONG_PURPOSES:
        desired[p] = _route_dict(eff_provider, eff_model)
    for p in _FAST_PURPOSES:
        desired[p] = _route_dict(fast_provider, fast_model)
    for p in _REVIEW_PURPOSES:
        desired[p] = _route_dict(rev_provider, rev_model)

    for purpose_key, target_entry in desired.items():
        prev = existing_routes.get(purpose_key)
        if preserve_custom_overrides and isinstance(prev, Mapping) and bool(prev.get("custom", False)):
            cleaned_prev = dict(prev)
            cleaned_prev.pop("fallback_provider", None)
            cleaned_prev.pop("fallback_model", None)
            new_routes[purpose_key] = cleaned_prev
        else:
            new_routes[purpose_key] = target_entry

    llm_cfg["routes"] = new_routes
    out["llm"] = llm_cfg
    out["model_preference"] = {
        "provider": eff_provider,
        "model": eff_model,
        "fast_provider": fast_provider,
        "fast_model": fast_model,
        "small_task_provider": eff_small_provider,
        "small_task_model": eff_small_model,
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

    small_task_m = str(pref_cfg.get("small_task_model") or "").strip()
    small_task_p = (
        str(pref_cfg.get("small_task_provider") or "").strip() or active_provider
        if small_task_m
        else ""
    )
    fast_p, fast_m = _route_pair("preflight")
    if small_task_m:
        fast_p = small_task_p or active_provider
        fast_m = small_task_m
    elif not fast_p or not fast_m:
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
        f"(small/fast: {fast_model_label(small_task_m or fast_m)}, review: {rev_m})"
    )
    return UnifiedModelProfile(
        active_tool_id=active_tool,
        active_provider=active_provider,
        primary_model=primary_model,
        fast_provider=fast_p,
        fast_model=fast_m,
        small_task_provider=small_task_p,
        small_task_model=small_task_m,
        reviewer_provider=rev_p,
        reviewer_model=rev_m,
        execution_mode=mode,
        ready=ready,
        summary=summary,
    )


def fast_model_label(model_id: str) -> str:
    return model_id or "auto"


def _score_architect_candidate(model: ModelInfo, *, same_provider: bool) -> tuple[int, int, str]:
    mid = model.id.lower()
    is_fast = any(tok in mid for tok in _FAST_TOKENS)
    strong_rank = 0
    if "astra" in mid or "fable" in mid:
        strong_rank = 100
    elif "carbon" in mid or "opus" in mid:
        strong_rank = 94
    elif "neon" in mid or "sol" in mid:
        strong_rank = 90
    elif "sonnet" in mid or "hydrogen" in mid:
        strong_rank = 86
    elif "terra" in mid or "pro" in mid:
        strong_rank = 78
    elif not is_fast:
        strong_rank = 50
    if mid.endswith("-high"):
        effort_bonus = 20
    elif mid.endswith("-xhigh"):
        effort_bonus = 18
    elif mid.endswith("-medium"):
        effort_bonus = 10
    else:
        effort_bonus = 5
    return (
        (1000 if same_provider else 0) + strong_rank * 10 + effort_bonus - (500 if is_fast else 0),
        model.context_window or 0,
        mid,
    )


def _score_coder_candidate(model: ModelInfo, *, same_provider: bool) -> tuple[int, int, str]:
    mid = model.id.lower()
    is_fast = any(tok in mid for tok in _FAST_TOKENS)
    strong_rank = 0
    if "sol" in mid or "sonnet" in mid:
        strong_rank = 95
    elif "neon" in mid or "terra" in mid:
        strong_rank = 90
    elif "carbon" in mid or "opus" in mid:
        strong_rank = 86
    elif "hydrogen" in mid or "astra" in mid:
        strong_rank = 82
    elif "pro" in mid:
        strong_rank = 78
    elif not is_fast:
        strong_rank = 50
    if mid.endswith("-medium"):
        effort_bonus = 25
    elif mid.endswith("-high"):
        effort_bonus = 18
    elif not mid.endswith("-low"):
        effort_bonus = 10
    else:
        effort_bonus = 4
    return (
        (1000 if same_provider else 0) + strong_rank * 10 + effort_bonus - (400 if is_fast else 0),
        model.context_window or 0,
        mid,
    )


def compute_optimal_4_tiers(
    catalog_models: Sequence[ModelInfo],
    *,
    preferred_provider: str = "codex_cli",
) -> ModelTiersProfile:
    """Compute an optimal 4-tier profile (T1 Architect -> T4 Fast) from the model catalog."""
    prov = preferred_provider.strip() or "codex_cli"
    same_prov = [m for m in catalog_models if m.provider == prov]
    pool = same_prov if same_prov else list(catalog_models)

    if not pool:
        from app.llm.registry import seed_models_for_provider

        codex_seed = seed_models_for_provider("codex_cli")
        claude_seed = seed_models_for_provider("claude_cli")
        gemini_seed = seed_models_for_provider("gemini")
        coder_id = codex_seed[1].id if len(codex_seed) > 1 else (codex_seed[0].id if codex_seed else "")
        arch_id = codex_seed[0].id if codex_seed else coder_id
        rev_id = claude_seed[0].id if claude_seed else arch_id
        fast_id = (
            min(gemini_seed, key=lambda m: m.input_price_per_mtok or 999.0).id
            if gemini_seed
            else coder_id
        )
        default_slot = TierModelSlot(
            provider="codex_cli",
            model=coder_id,
            tool_id=tool_id_for_provider("codex_cli"),
        )
        return ModelTiersProfile(
            tier1_architect=TierModelSlot(
                provider="codex_cli",
                model=arch_id,
                tool_id=tool_id_for_provider("codex_cli"),
            ),
            tier2_coder=default_slot,
            tier3_reviewer=TierModelSlot(
                provider="claude_cli",
                model=rev_id,
                tool_id=tool_id_for_provider("claude_cli"),
            ),
            tier4_fast=TierModelSlot(
                provider="gemini",
                model=fast_id,
                tool_id=tool_id_for_provider("gemini"),
            ),
        )

    eff_prov = pool[0].provider
    t1 = max(pool, key=lambda m: _score_architect_candidate(m, same_provider=(m.provider == eff_prov)))
    t2 = max(pool, key=lambda m: _score_coder_candidate(m, same_provider=(m.provider == eff_prov)))
    rev_prov, rev_mod = _pick_reviewer_model(t2.provider, t2.id, catalog_models or pool)
    fast_prov, fast_mod = _pick_fast_model(t2.provider, t2.id, catalog_models or pool)

    return ModelTiersProfile(
        tier1_architect=TierModelSlot(
            provider=t1.provider,
            model=t1.id,
            tool_id=tool_id_for_provider(t1.provider),
        ),
        tier2_coder=TierModelSlot(
            provider=t2.provider,
            model=t2.id,
            tool_id=tool_id_for_provider(t2.provider),
        ),
        tier3_reviewer=TierModelSlot(
            provider=rev_prov,
            model=rev_mod,
            tool_id=tool_id_for_provider(rev_prov),
        ),
        tier4_fast=TierModelSlot(
            provider=fast_prov,
            model=fast_mod,
            tool_id=tool_id_for_provider(fast_prov),
        ),
    )


def global_model_tiers_path(data_root: Path) -> Path:
    """Return canonical path for the persisted Global 4-Tier Model Profile."""
    return data_root / GLOBAL_MODEL_TIERS_FILENAME


def load_global_model_tiers(
    data_root: Path | None,
    catalog_models: Sequence[ModelInfo] = (),
    *,
    preferred_provider: str = "codex_cli",
) -> ModelTiersProfile:
    """Load the persisted Global 4-Tier Profile or compute deterministic defaults."""
    if data_root is not None:
        path = global_model_tiers_path(data_root)
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, Mapping):
                    return ModelTiersProfile.model_validate(raw)
            except Exception as exc:
                logger.debug("Ignoring malformed global model tiers file %s: %s", path, exc)
    return compute_optimal_4_tiers(catalog_models, preferred_provider=preferred_provider)


def save_global_model_tiers(data_root: Path, profile: ModelTiersProfile) -> ModelTiersProfile:
    """Atomically persist the Global 4-Tier Model Profile to DataDirs.root."""
    data_root.mkdir(parents=True, exist_ok=True)
    path = global_model_tiers_path(data_root)
    tmp = path.parent / f"{path.name}.tmp.{uuid.uuid4().hex}"
    tmp.write_text(
        json.dumps(profile.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    tmp.replace(path)
    return profile


def _parse_optional_slot(raw: object) -> TierModelSlot | None:
    if not isinstance(raw, Mapping):
        return None
    prov = str(raw.get("provider") or "").strip()
    mod = str(raw.get("model") or "").strip()
    if not prov or not mod:
        return None
    tool_raw = raw.get("tool_id")
    tool_id = (
        str(tool_raw).strip()
        if isinstance(tool_raw, str) and tool_raw.strip()
        else tool_id_for_provider(prov)
    )
    return TierModelSlot(provider=prov, model=mod, tool_id=tool_id)


def resolve_project_model_tiers(
    s_json: Mapping[str, object],
    *,
    global_profile: ModelTiersProfile,
) -> tuple[bool, PartialModelTiers, ModelTiersProfile, list[TierKey]]:
    """Resolve (use_global_models, overrides, effective_profile, inherited_tiers) cleanly."""
    raw_flag = s_json.get("use_global_models")
    use_global = True if raw_flag is None else bool(raw_flag)

    raw_tiers = s_json.get("model_tiers")
    tiers_map = raw_tiers if isinstance(raw_tiers, Mapping) else {}
    overrides = PartialModelTiers(
        tier1_architect=_parse_optional_slot(tiers_map.get("tier1_architect")),
        tier2_coder=_parse_optional_slot(tiers_map.get("tier2_coder")),
        tier3_reviewer=_parse_optional_slot(tiers_map.get("tier3_reviewer")),
        tier4_fast=_parse_optional_slot(tiers_map.get("tier4_fast")),
    )

    if use_global:
        return True, overrides, global_profile, list(TIER_KEYS)

    inherited: list[TierKey] = []
    resolved: dict[TierKey, TierModelSlot] = {}
    for tk in TIER_KEYS:
        ov = overrides.slot_for(tk)
        if ov is not None:
            resolved[tk] = ov
        else:
            resolved[tk] = global_profile.slot_for(tk)
            inherited.append(tk)

    effective = ModelTiersProfile(
        tier1_architect=resolved["tier1_architect"],
        tier2_coder=resolved["tier2_coder"],
        tier3_reviewer=resolved["tier3_reviewer"],
        tier4_fast=resolved["tier4_fast"],
    )
    return False, overrides, effective, inherited


def tiers_to_legacy_routes(profile: ModelTiersProfile) -> dict[str, dict[str, Any]]:
    """Expand a 4-tier profile into legacy per-purpose route dicts (zero silent fallback)."""
    routes: dict[str, dict[str, Any]] = {}
    for purpose_key, tier_key in PURPOSE_TO_TIER.items():
        slot = profile.slot_for(tier_key)
        routes[purpose_key] = {
            "provider": slot.provider,
            "model": slot.model,
            "custom": False,
        }
    return routes


def apply_project_model_tiers(
    s_json: Mapping[str, object],
    *,
    use_global_models: bool,
    overrides: PartialModelTiers | None,
    global_profile: ModelTiersProfile,
) -> dict[str, Any]:
    """Persist project 4-tier inheritance settings and synchronize legacy route/worker fields."""
    out: dict[str, Any] = dict(s_json)
    out["use_global_models"] = bool(use_global_models)
    eff_overrides = overrides if overrides is not None else PartialModelTiers()
    stored_overrides: dict[str, Any] = {}
    for tk in TIER_KEYS:
        slot = eff_overrides.slot_for(tk)
        if slot is not None:
            stored_overrides[tk] = slot.model_dump(mode="json")
    out["model_tiers"] = stored_overrides

    _use_g, _ov, effective, _inh = resolve_project_model_tiers(out, global_profile=global_profile)

    raw_llm = out.get("llm")
    llm_cfg: dict[str, Any] = dict(raw_llm) if isinstance(raw_llm, Mapping) else {}
    llm_cfg["routes"] = tiers_to_legacy_routes(effective)
    out["llm"] = llm_cfg

    t2 = effective.tier2_coder
    t3 = effective.tier3_reviewer
    t4 = effective.tier4_fast
    out["model_preference"] = {
        "provider": t2.provider,
        "model": t2.model,
        "fast_provider": t4.provider,
        "fast_model": t4.model,
        "small_task_provider": t4.provider,
        "small_task_model": t4.model,
        "reviewer_provider": t3.provider,
        "reviewer_model": t3.model,
    }
    out["cli_worker"] = {
        "active_tool_id": t2.tool_id or tool_id_for_provider(t2.provider),
        "active_model_id": t2.model,
        "auto_sync_models": True,
    }
    out["reviewer_worker"] = {
        "active_tool_id": t3.tool_id or tool_id_for_provider(t3.provider),
        "active_model_id": t3.model,
    }
    return out
