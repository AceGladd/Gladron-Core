/**
 * Global 4-Tier Model Configuration Panel:
 * - Clean catalog browser & live sync status
 * - Canonical 4-tier global profile (T1 Architect -> T4 Fast) with zero silent fallback
 */

import { useEffect, useState, type ReactElement } from "react";

import type {
  CatalogModel,
  ModelTiersProfile,
  ProviderBrand,
  TierKey,
  TierModelSlot,
} from "../../api/types";
import { logUiEvent } from "../../api/uiLogger";
import { useSettingsStore } from "../../store/settings";
import { filterVisibleBrands, filterVisibleModels } from "../../utils/providerVisibility";
import { BrandIcon } from "../ui/BrandIcon";
import { Badge, Button, Card } from "../ui/primitives";

export interface TierMeta {
  key: TierKey;
  shortLabel: string;
  title: string;
  badgeText: string;
  badgeTone: "info" | "success" | "warning" | "neutral";
  description: string;
}

export interface SimpleModelSlotMeta {
  id: "prompt" | "coder";
  shortLabel: string;
  title: string;
  badgeText: string;
  badgeTone: "info" | "success";
  primaryKey: TierKey;
  linkedKeys: readonly [TierKey, TierKey];
  description: string;
}

export const SIMPLE_MODEL_SLOTS: readonly SimpleModelSlotMeta[] = [
  {
    id: "prompt",
    shortLabel: "Prompt",
    title: "Prompt / Architect Model",
    badgeText: "PROMPT & PLAN",
    badgeTone: "info",
    primaryKey: "tier1_architect",
    linkedKeys: ["tier1_architect", "tier3_reviewer"],
    description:
      "Turns your Turkish or English request into an optimized surgical English prompt (used in Chat Stage 1 and Prompt Studio).",
  },
  {
    id: "coder",
    shortLabel: "Code",
    title: "Coding Model",
    badgeText: "CODING",
    badgeTone: "success",
    primaryKey: "tier2_coder",
    linkedKeys: ["tier2_coder", "tier4_fast"],
    description:
      "Executes the optimized prompt and edits your codebase directly (no automatic T4 downgrade).",
  },
];

export const TIER_METADATA: readonly TierMeta[] = [
  {
    key: "tier1_architect",
    shortLabel: "T1 Architect",
    title: "T1 · Architect & Complex",
    badgeText: "MAX QUALITY",
    badgeTone: "info",
    description:
      "Inception, decompose, diagnose, and high-complexity coding (entropy >= 0.65, >= 4 files, or architecture/schema/auth).",
  },
  {
    key: "tier2_coder",
    shortLabel: "T2 Coder",
    title: "T2 · Standard Coder",
    badgeText: "BALANCED",
    badgeTone: "success",
    description:
      "Standard chat/agent coding tasks (0.35 <= entropy < 0.65 or 2-3 files), patch, and research.",
  },
  {
    key: "tier3_reviewer",
    shortLabel: "T3 Reviewer",
    title: "T3 · Reviewer & Audit",
    badgeText: "QUALITY GATE",
    badgeTone: "warning",
    description:
      "Independent audit, red_team, and Stage-3 cross-model diff review when security/core gating triggers.",
  },
  {
    key: "tier4_fast",
    shortLabel: "T4 Fast-Fix",
    title: "T4 · Fast / Trivial & Fixes",
    badgeText: "MAX SAVINGS",
    badgeTone: "neutral",
    description:
      "Low-entropy trivial tasks (entropy < 0.35, <= 2 files), localized Attempt 2+ retries, summarize, preflight, rule formatting, and lightweight ask.",
  },
];

function stripEffortSuffix(modelId: string): { base: string; tier: string } {
  const lower = modelId.toLowerCase();
  for (const tier of ["xhigh", "high", "medium", "low"]) {
    const suffix = `-${tier}`;
    if (lower.endsWith(suffix)) {
      return { base: modelId.slice(0, -suffix.length), tier };
    }
  }
  return { base: modelId, tier: "" };
}

function inferFamily(provider: string, modelId: string): string {
  const lower = modelId.toLowerCase();
  if (lower.includes("claude")) return "anthropic";
  if (lower.includes("gemini")) return "google";
  if (
    lower.includes("gpt") ||
    lower.startsWith("o1") ||
    lower.startsWith("o3") ||
    lower.startsWith("o4")
  ) {
    return "openai";
  }
  return provider.toLowerCase();
}

function capabilityRank(modelId: string): number {
  const lower = modelId.toLowerCase();
  if (/(flash|mini|haiku|lite|nano)/.test(lower)) return 20;
  if (lower.includes("neon")) return 100;
  if (lower.includes("hydrogen")) return 92;
  if (lower.includes("opus")) return 88;
  if (lower.includes("sonnet")) return 84;
  if (lower.includes("pro")) return 78;
  if (lower.includes("argon")) return 74;
  if (/(gpt-5|o3|o4)/.test(lower)) return 72;
  if (lower.includes("gpt-4")) return 66;
  if (lower.includes("gpt-oss")) return 55;
  return 45;
}

function versionRank(modelId: string): number {
  const pair = /(\d+)[.-](\d+)/.exec(modelId);
  if (pair) return Number(pair[1]) * 10 + Number(pair[2]);
  const single = /(\d+)/.exec(modelId);
  return single ? Number(single[1]) * 10 : 0;
}

function pickBestModel(
  candidates: readonly string[],
  scorer: (id: string) => number,
): string {
  let best = candidates[0] ?? "";
  let bestScore = Number.NEGATIVE_INFINITY;
  for (const id of candidates) {
    const score = scorer(id);
    if (score > bestScore) {
      bestScore = score;
      best = id;
    }
  }
  return best;
}

export function computeOptimal4Tiers(
  models: readonly CatalogModel[],
  preferredProvider: string,
): ModelTiersProfile | null {
  const providerModels = models.filter((m) => m.provider === preferredProvider);
  const pool = providerModels.length > 0 ? providerModels : models;
  if (pool.length === 0) return null;

  const prov = pool[0]!.provider;
  const providerIds = pool.filter((m) => m.provider === prov).map((m) => m.id);
  if (providerIds.length === 0) return null;

  const archEffort: Record<string, number> = {
    high: 30,
    xhigh: 26,
    medium: 18,
    "": 14,
    low: 4,
  };
  const architect = pickBestModel(providerIds, (id) => {
    const { tier } = stripEffortSuffix(id);
    return capabilityRank(id) * 1000 + (archEffort[tier] ?? 10) * 10 + versionRank(id);
  });

  const coderEffort: Record<string, number> = {
    medium: 30,
    high: 22,
    "": 16,
    low: 8,
    xhigh: 6,
  };
  const coder = pickBestModel(providerIds, (id) => {
    const { tier } = stripEffortSuffix(id);
    return capabilityRank(id) * 1000 + (coderEffort[tier] ?? 10) * 10 + versionRank(id);
  });

  const coderFamily = inferFamily(prov, coder);
  const reviewerCandidates = providerIds.filter((id) => id !== coder);
  const reviewer = pickBestModel(
    reviewerCandidates.length > 0 ? reviewerCandidates : providerIds,
    (id) => {
      const famBonus = inferFamily(prov, id) !== coderFamily ? 100_000 : 0;
      const { tier } = stripEffortSuffix(id);
      return famBonus + capabilityRank(id) * 1000 + (coderEffort[tier] ?? 10) * 10 + versionRank(id);
    },
  );

  const fastEffort: Record<string, number> = {
    medium: 24,
    low: 20,
    "": 16,
    high: 10,
    xhigh: 4,
  };
  const fast = pickBestModel(providerIds, (id) => {
    const lower = id.toLowerCase();
    const { tier } = stripEffortSuffix(id);
    const fastBonus = /(flash|mini|haiku|lite|nano)/.test(lower)
      ? 200_000
      : tier === "low"
        ? 100_000
        : 0;
    return fastBonus + (fastEffort[tier] ?? 10) * 100 + versionRank(id);
  });

  return {
    tier1_architect: { provider: prov, model: architect },
    tier2_coder: { provider: prov, model: coder },
    tier3_reviewer: { provider: prov, model: reviewer },
    tier4_fast: { provider: prov, model: fast },
  };
}

export interface ModelsPanelProps {
  projectId: string;
  className?: string;
}

function lastSyncLabel(brands: ProviderBrand[]): string {
  const timestamps = brands
    .map((brand) => (brand.fetched_at ? Date.parse(brand.fetched_at) : Number.NaN))
    .filter((value) => Number.isFinite(value));
  if (timestamps.length === 0) {
    return "Never synced";
  }
  return new Date(Math.max(...timestamps)).toLocaleString();
}

const DEFAULT_FALLBACK_TIERS: ModelTiersProfile = {
  tier1_architect: { provider: "antigravity_cli", model: "gemini-4-neon-xhigh" },
  tier2_coder: { provider: "antigravity_cli", model: "gemini-4-neon-high" },
  tier3_reviewer: { provider: "antigravity_cli", model: "gemini-4-neon-xhigh" },
  tier4_fast: { provider: "antigravity_cli", model: "gemini-4-neon-high" },
};

export function ModelsPanel({ projectId, className }: ModelsPanelProps): ReactElement {
  const catalog = useSettingsStore((s) => s.catalog);
  const globalModelTiers = useSettingsStore((s) => s.globalModelTiers);
  const showExtraProviders = useSettingsStore((s) => s.showExtraProviders);
  const enabledProviders = useSettingsStore((s) => s.enabledProviders);
  const geminiQuotaOnlyModels = useSettingsStore((s) => s.geminiQuotaOnlyModels);
  const advancedWorkspaceEnabled = useSettingsStore((s) => s.advancedWorkspaceEnabled);
  const routeError = useSettingsStore((s) => s.error.routes);
  const loadCatalog = useSettingsStore((s) => s.loadCatalog);
  const syncModels = useSettingsStore((s) => s.syncModels);
  const loadGlobalModelTiers = useSettingsStore((s) => s.loadGlobalModelTiers);
  const saveGlobalModelTiers = useSettingsStore((s) => s.saveGlobalModelTiers);

  const [draftTiers, setDraftTiers] = useState<ModelTiersProfile | null>(null);
  const [selectedBrand, setSelectedBrand] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [syncing, setSyncing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);

  const rawBrands = Array.isArray(catalog?.brands) ? catalog.brands : [];
  const rawModels = Array.isArray(catalog?.models) ? catalog.models : [];
  const brands = filterVisibleBrands(rawBrands, showExtraProviders, enabledProviders);
  const models = filterVisibleModels(
    rawModels,
    showExtraProviders,
    geminiQuotaOnlyModels,
    enabledProviders,
  );
  const activeBrandId =
    selectedBrand && brands.some((b) => b.id === selectedBrand)
      ? selectedBrand
      : (brands[0]?.id ?? "");
  const activeBrand = brands.find((brand) => brand.id === activeBrandId) ?? null;
  const brandModels = models.filter((model) => model.provider === activeBrandId);
  const visibleModels = brandModels.filter(
    (model) =>
      search.trim() === "" ||
      model.id.toLowerCase().includes(search.trim().toLowerCase()),
  );

  const effectiveTiers: ModelTiersProfile =
    draftTiers ??
    globalModelTiers ??
    computeOptimal4Tiers(models, activeBrandId || "antigravity_cli") ??
    DEFAULT_FALLBACK_TIERS;

  useEffect(() => {
    void loadCatalog().catch(() => undefined);
    void loadGlobalModelTiers().catch(() => undefined);
  }, [projectId, loadCatalog, loadGlobalModelTiers]);

  const modelsForProvider = (provider: string): CatalogModel[] =>
    models.filter((model) => model.provider === provider);

  const persistTiers = (next: ModelTiersProfile): void => {
    setDraftTiers(next);
    setSaving(true);
    setSaveNotice(null);
    void saveGlobalModelTiers(next)
      .then(() => {
        setSaveNotice("Model profile saved");
      })
      .catch(() => undefined)
      .finally(() => setSaving(false));
  };

  const updateTierSlot = (tierKey: TierKey, slot: TierModelSlot): void => {
    persistTiers({
      ...effectiveTiers,
      [tierKey]: slot,
    });
  };

  const updateSimpleSlot = (kind: "prompt" | "coder", slot: TierModelSlot): void => {
    if (kind === "prompt") {
      persistTiers({
        ...effectiveTiers,
        tier1_architect: slot,
        tier3_reviewer: slot,
      });
      return;
    }
    persistTiers({
      ...effectiveTiers,
      tier2_coder: slot,
      tier4_fast: slot,
    });
  };

  const handleAutoSelectOptimal = (): void => {
    const preferredProvider =
      effectiveTiers.tier2_coder.provider ||
      (brands.some((b) => b.id === "antigravity_cli" && b.key_set)
        ? "antigravity_cli"
        : activeBrandId || "antigravity_cli");
    const optimal = computeOptimal4Tiers(models, preferredProvider);
    if (!optimal) return;
    const nextProfile: ModelTiersProfile = advancedWorkspaceEnabled
      ? optimal
      : {
          tier1_architect: optimal.tier1_architect,
          tier2_coder: optimal.tier1_architect,
          tier3_reviewer: optimal.tier1_architect,
          tier4_fast: optimal.tier1_architect,
        };
    persistTiers(nextProfile);
    logUiEvent({
      category: "settings.models",
      level: "INFO",
      component: "ModelsPanel",
      message: advancedWorkspaceEnabled
        ? "Applied Auto-Select Optimal 4 Tiers"
        : "Applied Auto-Select Optimal 2 Models",
      detail: { provider: preferredProvider },
    });
  };

  const brandOptions = brands.map((brand) => (
    <option key={brand.id} value={brand.id}>
      {brand.label}
    </option>
  ));

  return (
    <div className={`space-y-4 text-xs ${className ?? ""}`.trim()} data-testid="models-panel">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded border border-border bg-raised p-3">
        <div className="space-y-0.5">
          <div className="text-sm font-semibold text-foreground">
            {models.length} model(s) · last sync: {lastSyncLabel(brands)}
          </div>
          <div className="text-[0.6875rem] text-muted">
            {advancedWorkspaceEnabled
              ? "Configure the canonical Global 4-Tier Model Profile (T1 Architect → T4 Fast). Zero silent fallback."
              : "Select 2 models: Prompt / Architect and Coding. Zero silent fallback or T4 downgrade."}
          </div>
        </div>
        <div className="flex items-center gap-2">
          <span data-testid="models-hourly-sync-badge">
            <Badge tone="info">Live · Hourly Auto-Sync</Badge>
          </span>
          <Button
            size="sm"
            variant="secondary"
            loading={syncing}
            disabled={syncing}
            onClick={() => {
              setSyncing(true);
              logUiEvent({
                category: "settings.models",
                level: "INFO",
                component: "ModelsPanel",
                message: "Triggered live model catalog sync",
                detail: { project_id: projectId, active_brand: activeBrandId },
              });
              void syncModels()
                .catch((err: unknown) => {
                  const msg = err instanceof Error ? err.message : String(err);
                  logUiEvent({
                    category: "settings.models",
                    level: "ERROR",
                    component: "ModelsPanel",
                    message: `Model catalog sync failed: ${msg}`,
                    detail: { project_id: projectId, error: msg },
                  });
                })
                .finally(() => setSyncing(false));
            }}
          >
            Sync models
          </Button>
        </div>
      </div>

      <Card
        title={
          advancedWorkspaceEnabled
            ? "Global 4-Tier Model Configuration"
            : "Model Configuration (Prompt & Coding)"
        }
        actions={
          <div className="flex items-center gap-2">
            {saveNotice && !saving && (
              <Badge tone="success" data-testid="global-tiers-saved-badge">
                {saveNotice}
              </Badge>
            )}
            <Button
              size="sm"
              variant="secondary"
              data-testid="auto-select-optimal-4-tiers-btn"
              disabled={models.length === 0 || saving}
              onClick={handleAutoSelectOptimal}
            >
              {advancedWorkspaceEnabled
                ? "Auto-Select Optimal 4 Tiers"
                : "Auto-Select Best 2 Models"}
            </Button>
          </div>
        }
      >
        <div className="space-y-3" data-testid="global-4tier-list">
          {(brands.some((b) => b.id === "antigravity_cli" && b.key_set) ||
            effectiveTiers.tier2_coder.provider === "antigravity_cli") && (
            <div
              data-testid="antigravity-routing-banner"
              className="flex flex-wrap items-center justify-between gap-2 rounded border border-emerald-800/70 bg-emerald-950/30 px-3 py-2 text-[0.6875rem] text-emerald-200"
            >
              <span className="font-medium">
                Brain &amp; Coding: Antigravity Session Quota (No API Key Required)
              </span>
              <Badge tone="success">Session Quota · Included</Badge>
            </div>
          )}

          {advancedWorkspaceEnabled
            ? TIER_METADATA.map((tier) => {
                const slot = effectiveTiers[tier.key];
                const provModels = modelsForProvider(slot.provider);
                const hasCurrentModel = provModels.some((m) => m.id === slot.model);
                return (
                  <div
                    key={tier.key}
                    data-testid={`tier-row-${tier.key}`}
                    className="space-y-2 rounded-lg border border-border bg-raised p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="font-semibold text-foreground">{tier.title}</span>
                        <Badge tone={tier.badgeTone}>{tier.badgeText}</Badge>
                      </div>
                      <span className="font-mono text-[0.625rem] text-muted">{tier.key}</span>
                    </div>
                    <p className="text-[0.6875rem] text-muted">{tier.description}</p>
                    <div className="flex flex-wrap items-center gap-2">
                      <select
                        aria-label={`${tier.shortLabel} provider`}
                        data-testid={`tier-provider-${tier.key}`}
                        value={slot.provider}
                        onChange={(event) => {
                          const provider = event.target.value;
                          const firstModel = modelsForProvider(provider)[0];
                          updateTierSlot(tier.key, {
                            provider,
                            model: firstModel?.id ?? slot.model,
                          });
                        }}
                        className="rounded border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
                      >
                        <option value="">Select provider…</option>
                        {brandOptions}
                        {slot.provider && !brands.some((b) => b.id === slot.provider) && (
                          <option value={slot.provider}>{slot.provider}</option>
                        )}
                      </select>
                      <select
                        aria-label={`${tier.shortLabel} model`}
                        data-testid={`tier-model-${tier.key}`}
                        value={slot.model}
                        onChange={(event) =>
                          updateTierSlot(tier.key, {
                            provider: slot.provider,
                            model: event.target.value,
                          })
                        }
                        className="min-w-0 flex-1 rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
                      >
                        <option value="">Select model…</option>
                        {provModels.map((model) => (
                          <option key={model.id} value={model.id}>
                            {model.id}
                          </option>
                        ))}
                        {slot.model && !hasCurrentModel && (
                          <option value={slot.model}>{slot.model}</option>
                        )}
                      </select>
                    </div>
                  </div>
                );
              })
            : SIMPLE_MODEL_SLOTS.map((simple) => {
                const slot = effectiveTiers[simple.primaryKey];
                const provModels = modelsForProvider(slot.provider);
                const hasCurrentModel = provModels.some((m) => m.id === slot.model);
                return (
                  <div
                    key={simple.id}
                    data-testid={`simple-slot-${simple.id}`}
                    className="space-y-2 rounded-lg border border-border bg-raised p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="font-semibold text-foreground">{simple.title}</span>
                        <Badge tone={simple.badgeTone}>{simple.badgeText}</Badge>
                      </div>
                    </div>
                    <p className="text-[0.6875rem] text-muted">{simple.description}</p>
                    <div className="flex flex-wrap items-center gap-2">
                      <select
                        aria-label={`${simple.title} provider`}
                        data-testid={`simple-provider-${simple.id}`}
                        value={slot.provider}
                        onChange={(event) => {
                          const provider = event.target.value;
                          const firstModel = modelsForProvider(provider)[0];
                          updateSimpleSlot(simple.id, {
                            provider,
                            model: firstModel?.id ?? slot.model,
                          });
                        }}
                        className="rounded border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
                      >
                        <option value="">Select provider…</option>
                        {brandOptions}
                        {slot.provider && !brands.some((b) => b.id === slot.provider) && (
                          <option value={slot.provider}>{slot.provider}</option>
                        )}
                      </select>
                      <select
                        aria-label={`${simple.title} model`}
                        data-testid={`simple-model-${simple.id}`}
                        value={slot.model}
                        onChange={(event) =>
                          updateSimpleSlot(simple.id, {
                            provider: slot.provider,
                            model: event.target.value,
                          })
                        }
                        className="min-w-0 flex-1 rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
                      >
                        <option value="">Select model…</option>
                        {provModels.map((model) => (
                          <option key={model.id} value={model.id}>
                            {model.id}
                          </option>
                        ))}
                        {slot.model && !hasCurrentModel && (
                          <option value={slot.model}>{slot.model}</option>
                        )}
                      </select>
                    </div>
                  </div>
                );
              })}

          <p className="text-[0.625rem] text-muted">
            Zero silent fallback: each tier executes strictly on its resolved provider + model and halts explicitly on error or quota exhaustion.
          </p>

          {routeError && (
            <p role="alert" data-testid="route-validation-error" className="text-xs text-danger">
              {routeError}
            </p>
          )}
        </div>
      </Card>

      <div className="flex min-h-[240px] gap-3">
        <div
          className="w-56 shrink-0 space-y-1 overflow-y-auto rounded border border-border bg-card p-2"
          aria-label="Brands"
          data-testid="brand-list"
        >
          {brands.map((brand) => {
            const selected = brand.id === activeBrandId;
            const keyStatus = keyStatusText(brand);
            return (
              <button
                key={brand.id}
                type="button"
                data-testid={`brand-row-${brand.id}`}
                aria-current={selected ? "true" : undefined}
                onClick={() => setSelectedBrand(brand.id)}
                className={`flex w-full flex-col gap-0.5 rounded px-2 py-1.5 text-left transition-colors ${
                  selected
                    ? "bg-muted-bg text-foreground"
                    : "text-muted hover:bg-muted-bg hover:text-foreground"
                }`}
              >
                <span className="flex items-center justify-between gap-2">
                  <span className="flex min-w-0 items-center gap-1.5">
                    <BrandIcon brand={brand.id} size={14} />
                    <span className="truncate font-medium">{brand.label}</span>
                  </span>
                  <span className="shrink-0 text-[0.625rem]">{brand.models}</span>
                </span>
                <span className="flex items-center gap-1.5 text-[0.625rem]">
                  <span
                    aria-hidden="true"
                    className={`inline-block h-1.5 w-1.5 rounded-full ${
                      brand.status === "ok"
                        ? "bg-success"
                        : brand.status === "no_key"
                          ? "bg-muted"
                          : "bg-warning"
                    }`}
                  />
                  <span>{brand.status}</span>
                  <span>· {keyStatus}</span>
                </span>
              </button>
            );
          })}
        </div>

        <div className="min-w-0 flex-1 space-y-2.5 rounded border border-border bg-card p-3">
          {activeBrand && (
            <div className="flex items-center justify-between gap-2 border-b border-border/60 pb-2">
              <div className="flex items-center gap-2">
                <BrandIcon brand={activeBrand.id} size={16} />
                <span className="text-sm font-semibold text-foreground">{activeBrand.label}</span>
              </div>
              <span className="text-[0.6875rem] text-muted">{keyStatusText(activeBrand)}</span>
            </div>
          )}

          <input
            type="search"
            aria-label="Search models"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search models…"
            className="w-full rounded border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
          />

          {visibleModels.length === 0 ? (
            <p className="p-4 text-center text-xs text-muted">No models for this brand.</p>
          ) : (
            <ul className="max-h-56 space-y-1.5 overflow-y-auto">
              {visibleModels.map((model) => (
                <li
                  key={`${model.provider}:${model.id}`}
                  data-testid={`model-row-${model.id}`}
                  className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-raised px-3 py-1.5"
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <BrandIcon brand={model.provider} size={14} />
                    <span className="truncate font-mono text-xs text-foreground">
                      {model.id}
                    </span>
                  </span>
                  <span className="flex items-center gap-1">
                    {advancedWorkspaceEnabled
                      ? TIER_METADATA.map((t) => {
                          const active =
                            effectiveTiers[t.key].provider === model.provider &&
                            effectiveTiers[t.key].model === model.id;
                          return (
                            <Button
                              key={t.key}
                              size="sm"
                              variant={active ? "primary" : "ghost"}
                              aria-pressed={active}
                              onClick={() =>
                                updateTierSlot(t.key, {
                                  provider: model.provider,
                                  model: model.id,
                                })
                              }
                            >
                              {t.shortLabel.split(" ")[0]}
                            </Button>
                          );
                        })
                      : SIMPLE_MODEL_SLOTS.map((simple) => {
                          const active =
                            effectiveTiers[simple.primaryKey].provider === model.provider &&
                            effectiveTiers[simple.primaryKey].model === model.id;
                          return (
                            <Button
                              key={simple.id}
                              size="sm"
                              variant={active ? "primary" : "ghost"}
                              aria-pressed={active}
                              onClick={() =>
                                updateSimpleSlot(simple.id, {
                                  provider: model.provider,
                                  model: model.id,
                                })
                              }
                            >
                              {simple.shortLabel}
                            </Button>
                          );
                        })}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </div>
  );
}

function keyStatusText(brand: ProviderBrand): string {
  if (brand.id === "antigravity_cli") {
    return brand.key_set ? "Session Quota · Ready" : "CLI Not Detected";
  }
  if (brand.key_set) return "Key set";
  if (brand.keyless) return brand.local ? "Local" : "Session Quota";
  return "No key";
}
