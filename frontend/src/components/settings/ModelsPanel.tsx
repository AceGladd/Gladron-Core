/**
 * Project models panel: clean catalog browser, sync status, and debounced routing
 * with quota fallback and per-purpose overrides.
 */

import { useEffect, useState, type ReactElement } from "react";

import type { CatalogModel, ProviderBrand, RouteEntry } from "../../api/types";
import { logUiEvent } from "../../api/uiLogger";
import { useSettingsStore } from "../../store/settings";
import { BrandIcon } from "../ui/BrandIcon";
import { Badge, Button, Card } from "../ui/primitives";

export const PURPOSE_KEYS = [
  "chat",
  "decompose",
  "inception",
  "diagnose",
  "audit",
  "red_team",
  "research",
  "preflight",
  "summarize",
] as const;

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
  if (lower.includes("gpt") || lower.startsWith("o1") || lower.startsWith("o3") || lower.startsWith("o4")) {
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

export function computeSmartDefaultRoutes(
  models: readonly CatalogModel[],
  preferredProvider: string,
): RouteMap {
  const providerIds = models
    .filter((m) => m.provider === preferredProvider)
    .map((m) => m.id);
  if (providerIds.length === 0) return {};

  const tierScoreCoder: Record<string, number> = {
    high: 30,
    xhigh: 25,
    medium: 18,
    "": 14,
    low: 6,
  };
  const coder = pickBestModel(providerIds, (id) => {
    const { tier } = stripEffortSuffix(id);
    return capabilityRank(id) * 1000 + (tierScoreCoder[tier] ?? 10) * 10 + versionRank(id);
  });
  const coderFamily = inferFamily(preferredProvider, coder);
  const { base: coderBase } = stripEffortSuffix(coder);

  const reviewerCandidates = providerIds.filter((id) => id !== coder);
  const reviewer = pickBestModel(
    reviewerCandidates.length > 0 ? reviewerCandidates : providerIds,
    (id) => {
      const famBonus = inferFamily(preferredProvider, id) !== coderFamily ? 100_000 : 0;
      const { tier } = stripEffortSuffix(id);
      return famBonus + capabilityRank(id) * 1000 + (tierScoreCoder[tier] ?? 10) * 10 + versionRank(id);
    },
  );
  const reviewerFamily = inferFamily(preferredProvider, reviewer);

  const altCandidates = providerIds.filter((id) => id !== coder && id !== reviewer);
  const altReviewer = pickBestModel(
    altCandidates.length > 0 ? altCandidates : [reviewer],
    (id) => {
      const fam = inferFamily(preferredProvider, id);
      const famBonus = fam !== coderFamily && fam !== reviewerFamily ? 100_000 : fam !== coderFamily ? 50_000 : 0;
      const { tier } = stripEffortSuffix(id);
      return famBonus + capabilityRank(id) * 1000 + (tierScoreCoder[tier] ?? 10) * 10 + versionRank(id);
    },
  );

  const tierScoreChat: Record<string, number> = {
    medium: 30,
    high: 24,
    "": 16,
    low: 10,
    xhigh: 8,
  };
  const chatModel = pickBestModel(providerIds, (id) => {
    const { base, tier } = stripEffortSuffix(id);
    const sameBase = base.toLowerCase() === coderBase.toLowerCase() ? 100_000 : 0;
    return sameBase + capabilityRank(id) * 1000 + (tierScoreChat[tier] ?? 10) * 10 + versionRank(id);
  });

  const tierScoreFast: Record<string, number> = {
    medium: 24,
    low: 20,
    "": 16,
    high: 10,
    xhigh: 4,
  };
  const fastModel = pickBestModel(providerIds, (id) => {
    const lower = id.toLowerCase();
    const { tier } = stripEffortSuffix(id);
    const fastBonus = /(flash|mini|haiku|lite|nano)/.test(lower)
      ? 200_000
      : tier === "low"
        ? 100_000
        : 0;
    return fastBonus + (tierScoreFast[tier] ?? 10) * 100 + versionRank(id);
  });

  const coderRoute: RouteEntry = {
    provider: preferredProvider,
    model: coder,
    fallback_provider: preferredProvider,
    fallback_model: reviewer,
  };
  const chatRoute: RouteEntry = {
    provider: preferredProvider,
    model: chatModel,
    fallback_provider: preferredProvider,
    fallback_model: reviewer,
  };
  const fastRoute: RouteEntry = {
    provider: preferredProvider,
    model: fastModel,
    fallback_provider: preferredProvider,
    fallback_model: reviewer,
  };
  const reviewerRoute: RouteEntry = {
    provider: preferredProvider,
    model: reviewer,
    fallback_provider: preferredProvider,
    fallback_model: altReviewer,
  };

  const routes: RouteMap = { default: coderRoute };
  for (const purpose of PURPOSE_KEYS) {
    if (purpose === "audit" || purpose === "red_team") {
      routes[purpose] = reviewerRoute;
    } else if (purpose === "chat") {
      routes[purpose] = chatRoute;
    } else if (purpose === "research" || purpose === "preflight" || purpose === "summarize") {
      routes[purpose] = fastRoute;
    } else {
      routes[purpose] = coderRoute;
    }
  }
  return routes;
}

export type PurposeKey = (typeof PURPOSE_KEYS)[number];

export const ROUTE_SAVE_DEBOUNCE_MS = 300;

export interface ModelsPanelProps {
  projectId: string;
  className?: string;
}

type RouteMap = Record<string, RouteEntry>;

function lastSyncLabel(brands: ProviderBrand[]): string {
  const timestamps = brands
    .map((brand) => (brand.fetched_at ? Date.parse(brand.fetched_at) : Number.NaN))
    .filter((value) => Number.isFinite(value));
  if (timestamps.length === 0) {
    return "Never synced";
  }
  return new Date(Math.max(...timestamps)).toLocaleString();
}

function routeValidationError(routes: RouteMap): string | null {
  for (const route of Object.values(routes)) {
    if (
      route.fallback_provider &&
      route.fallback_model &&
      route.provider === route.fallback_provider &&
      route.model === route.fallback_model
    ) {
      return "Fallback must differ from the primary model.";
    }
  }
  return null;
}

export function ModelsPanel({ projectId, className }: ModelsPanelProps): ReactElement {
  const catalog = useSettingsStore((s) => s.catalog);
  const routesByProject = useSettingsStore((s) => s.routesByProject);
  const routeError = useSettingsStore((s) => s.error.routes);
  const loadCatalog = useSettingsStore((s) => s.loadCatalog);
  const syncModels = useSettingsStore((s) => s.syncModels);
  const saveRoutes = useSettingsStore((s) => s.saveRoutes);

  const storeRoutes = routesByProject[projectId] ?? {};
  const [draftRoutes, setDraftRoutes] = useState<RouteMap | null>(null);
  const effectiveRoutes: RouteMap = draftRoutes ?? storeRoutes;
  const [selectedBrand, setSelectedBrand] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [overridesOpen, setOverridesOpen] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [pendingRoutes, setPendingRoutes] = useState<RouteMap | null>(null);

  const brands = Array.isArray(catalog?.brands) ? catalog.brands : [];
  const models = Array.isArray(catalog?.models) ? catalog.models : [];
  const activeBrandId = selectedBrand ?? brands[0]?.id ?? "";
  const activeBrand = brands.find((brand) => brand.id === activeBrandId) ?? null;
  const brandModels = models.filter((model) => model.provider === activeBrandId);
  const visibleModels = brandModels.filter(
    (model) =>
      search.trim() === "" ||
      model.id.toLowerCase().includes(search.trim().toLowerCase()),
  );

  useEffect(() => {
    void loadCatalog().catch(() => undefined);
  }, [projectId, loadCatalog]);

  useEffect(() => {
    if (pendingRoutes === null || !projectId) {
      return;
    }
    const timer = setTimeout(() => {
      setPendingRoutes(null);
      void saveRoutes(projectId, pendingRoutes);
    }, ROUTE_SAVE_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [pendingRoutes, projectId, saveRoutes]);

  const commitRoutes = (next: RouteMap): void => {
    setDraftRoutes(next);
    const validation = routeValidationError(next);
    setLocalError(validation);
    setPendingRoutes(validation ? null : next);
  };

  const updateRoute = (key: string, route: RouteEntry): void => {
    commitRoutes({ ...effectiveRoutes, [key]: route });
  };

  const defaultRoute: RouteEntry = effectiveRoutes["default"] ?? {
    provider: "",
    model: "",
  };

  const applySmartDefaults = (replaceAll: boolean, freshModels?: readonly CatalogModel[]): void => {
    const sourceModels = freshModels ?? models;
    const preferredProvider =
      defaultRoute.provider ||
      (brands.some((b) => b.id === "antigravity_cli" && b.key_set) ? "antigravity_cli" : activeBrandId);
    if (!preferredProvider) return;

    const smart = computeSmartDefaultRoutes(sourceModels, preferredProvider);
    if (Object.keys(smart).length === 0) return;

    if (replaceAll) {
      commitRoutes(smart);
      return;
    }

    const validByProvider = new Map<string, Set<string>>();
    for (const m of sourceModels) {
      const bucket = validByProvider.get(m.provider) ?? new Set<string>();
      bucket.add(m.id);
      validByProvider.set(m.provider, bucket);
    }

    let changed = false;
    const merged: RouteMap = { ...effectiveRoutes };
    for (const key of ["default", ...PURPOSE_KEYS]) {
      const existing = merged[key];
      const rec = smart[key];
      if (!rec) continue;
      if (!existing || !existing.provider || !existing.model) {
        merged[key] = rec;
        changed = true;
        continue;
      }
      const known = validByProvider.get(existing.provider);
      if (known && known.size > 0 && !known.has(existing.model)) {
        merged[key] = rec;
        changed = true;
        continue;
      }
      if (existing.fallback_provider && existing.fallback_model) {
        const fbKnown = validByProvider.get(existing.fallback_provider);
        if (fbKnown && fbKnown.size > 0 && !fbKnown.has(existing.fallback_model)) {
          merged[key] = {
            ...existing,
            fallback_provider: rec.fallback_provider ?? null,
            fallback_model: rec.fallback_model ?? null,
          };
          changed = true;
        }
      }
    }
    if (changed) {
      commitRoutes(merged);
    }
  };

  const modelsForProvider = (provider: string): CatalogModel[] =>
    models.filter((model) => model.provider === provider);

  const brandOptions = brands.map((brand) => (
    <option key={brand.id} value={brand.id}>
      {brand.label}
    </option>
  ));

  const renderRouteEditor = (
    route: RouteEntry,
    onChange: (next: RouteEntry) => void,
    keyPrefix: string,
    disabled = false,
  ): ReactElement => (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="w-16 shrink-0 text-[0.6875rem] text-muted">Primary</span>
        <select
          aria-label={`${keyPrefix} primary brand`}
          disabled={disabled}
          value={route.provider}
          onChange={(event) => {
            const provider = event.target.value;
            const firstModel = modelsForProvider(provider)[0];
            onChange({
              ...route,
              provider,
              model: firstModel?.id ?? "",
            });
          }}
          className="rounded border border-border bg-background px-2 py-1 text-xs text-foreground"
        >
          <option value="">Select brand…</option>
          {brandOptions}
        </select>
        <select
          aria-label={`${keyPrefix} primary model`}
          disabled={disabled}
          value={route.model}
          onChange={(event) => onChange({ ...route, model: event.target.value })}
          className="min-w-0 flex-1 rounded border border-border bg-background px-2 py-1 font-mono text-xs text-foreground"
        >
          <option value="">Select model…</option>
          {modelsForProvider(route.provider).map((model) => (
            <option key={model.id} value={model.id}>
              {model.id}
            </option>
          ))}
        </select>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <span className="w-16 shrink-0 text-[0.6875rem] text-muted">Fallback</span>
        <select
          aria-label={`${keyPrefix} fallback brand`}
          disabled={disabled}
          value={route.fallback_provider ?? ""}
          onChange={(event) => {
            const provider = event.target.value;
            const firstModel = modelsForProvider(provider)[0];
            onChange({
              ...route,
              fallback_provider: provider || null,
              fallback_model: provider ? (firstModel?.id ?? "") : null,
            });
          }}
          className="rounded border border-border bg-background px-2 py-1 text-xs text-foreground"
        >
          <option value="">None</option>
          {brandOptions}
        </select>
        <select
          aria-label={`${keyPrefix} fallback model`}
          disabled={disabled || !route.fallback_provider}
          value={route.fallback_model ?? ""}
          onChange={(event) =>
            onChange({ ...route, fallback_model: event.target.value || null })
          }
          className="min-w-0 flex-1 rounded border border-border bg-background px-2 py-1 font-mono text-xs text-foreground"
        >
          <option value="">Select model…</option>
          {modelsForProvider(route.fallback_provider ?? "").map((model) => (
            <option key={model.id} value={model.id}>
              {model.id}
            </option>
          ))}
        </select>
      </div>
      <p className="text-[0.625rem] text-muted">
        Quota fallback — used only when the primary is out of quota or rate limited.
      </p>
    </div>
  );

  return (
    <div className={`space-y-4 text-xs ${className ?? ""}`.trim()} data-testid="models-panel">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded border border-border bg-raised p-3">
        <div className="space-y-0.5">
          <div className="text-sm font-semibold text-foreground">
            {models.length} model(s) · last sync: {lastSyncLabel(brands)}
          </div>
          <div className="text-[0.6875rem] text-muted">
            Select a provider brand to inspect models and set your default primary or fallback.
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
                .then(() => {
                  const latestCatalog = useSettingsStore.getState().catalog;
                  if (latestCatalog && Array.isArray(latestCatalog.models) && latestCatalog.models.length > 0) {
                    applySmartDefaults(false, latestCatalog.models);
                  }
                })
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

      <div className="flex min-h-[320px] gap-3">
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
                onClick={() => {
                  setSelectedBrand(brand.id);
                }}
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
            <ul className="space-y-1.5">
              {visibleModels.map((model) => {
                const isPrimary =
                  defaultRoute.provider === model.provider && defaultRoute.model === model.id;
                const isFallback =
                  defaultRoute.fallback_provider === model.provider &&
                  defaultRoute.fallback_model === model.id;
                return (
                  <li
                    key={`${model.provider}:${model.id}`}
                    data-testid={`model-row-${model.id}`}
                    className={`flex flex-wrap items-center justify-between gap-2 rounded border px-3 py-2 transition-colors ${
                      isPrimary
                        ? "border-primary/60 bg-primary/10"
                        : "border-border bg-raised"
                    }`}
                  >
                    <span className="flex min-w-0 items-center gap-2">
                      <BrandIcon brand={model.provider} size={14} />
                      <span className="truncate font-mono text-xs text-foreground">
                        {model.id}
                      </span>
                    </span>
                    <span className="flex items-center gap-1.5">
                      <Button
                        size="sm"
                        variant={isPrimary ? "primary" : "ghost"}
                        aria-pressed={isPrimary}
                        onClick={() =>
                          updateRoute("default", {
                            ...defaultRoute,
                            provider: model.provider,
                            model: model.id,
                          })
                        }
                      >
                        {isPrimary ? "Default" : "Use as primary"}
                      </Button>
                      <Button
                        size="sm"
                        variant={isFallback ? "secondary" : "ghost"}
                        aria-pressed={isFallback}
                        onClick={() =>
                          updateRoute("default", {
                            ...defaultRoute,
                            fallback_provider: model.provider,
                            fallback_model: model.id,
                          })
                        }
                      >
                        {isFallback ? "Fallback active" : "Use as fallback"}
                      </Button>
                    </span>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </div>

      <Card title="Purpose Model Routes">
        <div className="space-y-3">
          {(brands.some((b) => b.id === "antigravity_cli" && b.key_set) ||
            Object.values(effectiveRoutes).some((r) => r.provider === "antigravity_cli")) && (
            <div
              data-testid="antigravity-routing-banner"
              className="flex flex-wrap items-center justify-between gap-2 rounded border border-emerald-800/70 bg-emerald-950/30 px-3 py-2 text-[0.6875rem] text-emerald-200"
            >
              <span className="font-medium">
                Brain &amp; Planning: Antigravity Session Quota (No API Key Required)
              </span>
              <Badge tone="success">Session Quota · Included</Badge>
            </div>
          )}
          <div data-testid="route-row-default" className="space-y-2">
            <div className="font-mono text-[0.6875rem] font-semibold uppercase text-foreground">
              Default (all purposes)
            </div>
            {renderRouteEditor(
              defaultRoute,
              (next) => updateRoute("default", next),
              "Default",
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <Button
              size="sm"
              variant="ghost"
              aria-expanded={overridesOpen}
              onClick={() => setOverridesOpen((previous) => !previous)}
            >
              Per-purpose overrides
            </Button>
            <Button
              size="sm"
              variant="secondary"
              data-testid="auto-select-best-routes-btn"
              disabled={models.length === 0}
              onClick={() => applySmartDefaults(true)}
            >
              Auto-Select Best Models
            </Button>
          </div>
          <div>
            {overridesOpen && (
              <div className="mt-2 space-y-2" data-testid="per-purpose-list">
                {PURPOSE_KEYS.map((purpose) => {
                  const inherited = effectiveRoutes[purpose] === undefined;
                  const route = effectiveRoutes[purpose] ?? {
                    ...defaultRoute,
                  };
                  return (
                    <div
                      key={purpose}
                      data-testid={`purpose-row-${purpose}`}
                      className="space-y-1 rounded border border-border bg-raised p-2"
                    >
                      <div className="flex items-center justify-between">
                        <span className="font-mono text-[0.6875rem] uppercase text-foreground">
                          {purpose}
                        </span>
                        <label className="flex items-center gap-1 text-[0.625rem] text-muted">
                          <input
                            type="checkbox"
                            aria-label={`Inherit default for ${purpose}`}
                            checked={inherited}
                            onChange={(event) => {
                              const next = { ...effectiveRoutes };
                              if (event.target.checked) {
                                delete next[purpose];
                              } else {
                                next[purpose] = { ...defaultRoute };
                              }
                              commitRoutes(next);
                            }}
                          />
                          Inherit default
                        </label>
                      </div>
                      {renderRouteEditor(
                        route,
                        (nextRoute) => updateRoute(purpose, nextRoute),
                        `Purpose ${purpose}`,
                        inherited,
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {(localError ?? routeError) && (
            <p role="alert" data-testid="route-validation-error" className="text-xs text-danger">
              {localError ?? routeError}
            </p>
          )}
        </div>
      </Card>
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
