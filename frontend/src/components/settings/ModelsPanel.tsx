/**
 * Project models panel: catalog browser, usage, sync status, and debounced routing
 * with quota fallback and per-purpose overrides.
 */

import { useEffect, useMemo, useState, type ReactElement } from "react";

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

export type PurposeKey = (typeof PURPOSE_KEYS)[number];

export const ROUTE_SAVE_DEBOUNCE_MS = 300;

export interface ModelsPanelProps {
  projectId: string;
  className?: string;
}

type RouteMap = Record<string, RouteEntry>;

function usageLine(
  usage: { tokens_in: number; tokens_out: number; calls: number; cost_usd: number } | undefined,
): string {
  if (!usage) {
    return "0 in · 0 out · 0 calls · $0.00";
  }
  return `${usage.tokens_in} in · ${usage.tokens_out} out · ${usage.calls} calls · $${usage.cost_usd.toFixed(2)}`;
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
  const usageByProject = useSettingsStore((s) => s.usageByProject);
  const routeError = useSettingsStore((s) => s.error.routes);
  const loadCatalog = useSettingsStore((s) => s.loadCatalog);
  const loadUsage = useSettingsStore((s) => s.loadUsage);
  const syncModels = useSettingsStore((s) => s.syncModels);
  const saveRoutes = useSettingsStore((s) => s.saveRoutes);

  const storeRoutes = routesByProject[projectId] ?? {};
  const [draftRoutes, setDraftRoutes] = useState<RouteMap | null>(null);
  const effectiveRoutes: RouteMap = draftRoutes ?? storeRoutes;
  const [selectedBrand, setSelectedBrand] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [activeTag, setActiveTag] = useState<string | null>(null);
  const [overridesOpen, setOverridesOpen] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [pendingRoutes, setPendingRoutes] = useState<RouteMap | null>(null);

  const brands = Array.isArray(catalog?.brands) ? catalog.brands : [];
  const models = Array.isArray(catalog?.models) ? catalog.models : [];
  const usage = usageByProject[projectId];
  const activeBrandId = selectedBrand ?? brands[0]?.id ?? "";
  const activeBrand = brands.find((brand) => brand.id === activeBrandId) ?? null;
  const brandModels = models.filter((model) => model.provider === activeBrandId);
  const tags = useMemo(
    () => [...new Set(brandModels.flatMap((model) => model.tags))].sort(),
    [brandModels],
  );
  const visibleModels = brandModels.filter(
    (model) =>
      (search.trim() === "" ||
        model.id.toLowerCase().includes(search.trim().toLowerCase())) &&
      (activeTag === null || model.tags.includes(activeTag)),
  );

  useEffect(() => {
    void loadCatalog().catch(() => undefined);
    void loadUsage(projectId).catch(() => undefined);
  }, [projectId, loadCatalog, loadUsage]);

  useEffect(() => {
    if (pendingRoutes === null) {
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
        <span className="w-16 shrink-0 text-[11px] text-muted">Primary</span>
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
        <span className="w-16 shrink-0 text-[11px] text-muted">Fallback</span>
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
      <p className="text-[10px] text-muted">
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
          <div className="text-[11px] text-muted" data-testid="usage-totals">
            Total: {usageLine(usage?.totals)} · Today ${(usage?.spent_today_usd ?? 0).toFixed(2)}
            {usage?.daily_budget_usd !== null && usage?.daily_budget_usd !== undefined
              ? ` of $${usage.daily_budget_usd.toFixed(2)}`
              : " · no daily budget"}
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

      <div className="flex min-h-[320px] gap-3">
        <div
          className="w-56 shrink-0 space-y-1 overflow-y-auto rounded border border-border bg-card p-2"
          aria-label="Brands"
          data-testid="brand-list"
        >
          {brands.map((brand) => {
            const selected = brand.id === activeBrandId;
            const keyStatus = brand.key_set ? "Key set" : brand.keyless ? "Local" : "No key";
            return (
              <button
                key={brand.id}
                type="button"
                data-testid={`brand-row-${brand.id}`}
                aria-current={selected ? "true" : undefined}
                onClick={() => {
                  setSelectedBrand(brand.id);
                  setActiveTag(null);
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
                  <span className="shrink-0 text-[10px]">{brand.models}</span>
                </span>
                <span className="flex items-center gap-1.5 text-[10px]">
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

        <div className="min-w-0 flex-1 space-y-2 rounded border border-border bg-card p-2">
          <div className="flex flex-wrap items-center gap-2">
            <input
              type="search"
              aria-label="Search models"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search models…"
              className="min-w-0 flex-1 rounded border border-border bg-background px-2 py-1 text-xs text-foreground"
            />
            {tags.map((tag) => (
              <button
                key={tag}
                type="button"
                aria-pressed={activeTag === tag}
                onClick={() => setActiveTag(activeTag === tag ? null : tag)}
                className={`rounded-full border px-2 py-0.5 text-[10px] ${
                  activeTag === tag
                    ? "border-primary text-primary"
                    : "border-border text-muted hover:text-foreground"
                }`}
              >
                {tag}
              </button>
            ))}
          </div>

          {activeBrand && (
            <p className="text-[11px] text-muted">
              {activeBrand.label} · {keyStatusText(activeBrand)}
            </p>
          )}

          {visibleModels.length === 0 ? (
            <p className="p-4 text-center text-xs text-muted">No models for this brand.</p>
          ) : (
            <ul className="space-y-1">
              {visibleModels.map((model) => {
                const modelUsage = usage?.by_model.find(
                  (row) => row.provider === model.provider && row.model === model.id,
                );
                return (
                  <li
                    key={`${model.provider}:${model.id}`}
                    data-testid={`model-row-${model.id}`}
                    className="rounded border border-border bg-raised p-2"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="flex min-w-0 items-center gap-1.5">
                        <BrandIcon brand={model.provider} size={14} />
                        <span className="truncate font-mono text-xs text-foreground">{model.id}</span>
                      </span>
                      <span className="flex gap-1">
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() =>
                            updateRoute("default", {
                              ...defaultRoute,
                              provider: model.provider,
                              model: model.id,
                            })
                          }
                        >
                          Use as primary
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() =>
                            updateRoute("default", {
                              ...defaultRoute,
                              fallback_provider: model.provider,
                              fallback_model: model.id,
                            })
                          }
                        >
                          Use as fallback
                        </Button>
                      </span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-2 text-[10px] text-muted">
                      {model.tags.map((tag) => (
                        <Badge key={tag} tone="neutral">
                          {tag}
                        </Badge>
                      ))}
                      <span>context {model.context_window ?? "unknown"}</span>
                      <span data-testid={`model-price-${model.id}`} className="font-mono text-foreground">
                        {`$${(model.input_price_per_mtok ?? 0).toFixed(2)} in · $${(model.output_price_per_mtok ?? 0).toFixed(2)} out / 1M`}
                      </span>
                    </div>
                    <div className="mt-1 text-[10px] text-foreground" data-testid={`model-usage-${model.id}`}>
                      {usageLine(modelUsage)}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </div>

      <Card title="Purpose Model Routes">
        <div className="space-y-3">
          <div data-testid="route-row-default" className="space-y-2">
            <div className="font-mono text-[11px] font-semibold uppercase text-foreground">
              Default (all purposes)
            </div>
            {renderRouteEditor(
              defaultRoute,
              (next) => updateRoute("default", next),
              "Default",
            )}
          </div>

          <div>
            <Button
              size="sm"
              variant="ghost"
              aria-expanded={overridesOpen}
              onClick={() => setOverridesOpen((previous) => !previous)}
            >
              Per-purpose overrides
            </Button>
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
                        <span className="font-mono text-[11px] uppercase text-foreground">
                          {purpose}
                        </span>
                        <label className="flex items-center gap-1 text-[10px] text-muted">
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
  if (brand.key_set) return "Key set";
  if (brand.keyless) return "Local";
  return "No key";
}
