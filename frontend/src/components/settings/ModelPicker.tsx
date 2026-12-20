import type { ReactElement } from "react";

import type { CatalogModel, ProviderBrand, TierModelSlot } from "../../api/types";

export function isCliModelProvider(provider: string): boolean {
  return provider.endsWith("_cli") && provider !== "gemini_cli";
}

interface ModelChoice {
  base: string;
  variants: { id: string; effort?: string }[];
}

export function providerLabel({ id, label }: Pick<ProviderBrand, "id" | "label">): string {
  if (id === "antigravity_cli") return "Antigravity";
  if (id === "codex_cli") return "Codex CLI";
  if (id === "gemini") return "Google API";
  return label;
}

export function modelChoices(provider: string, models: readonly CatalogModel[]): ModelChoice[] {
  const groups = new Map<string, ModelChoice>();
  for (const { id } of models) {
    const match = provider === "antigravity_cli"
      ? /^(.+)-(low|medium|high|xhigh)$/i.exec(id)
      : provider === "codex_cli"
        ? /^(.+):([a-z][a-z0-9_]*)$/.exec(id)
        : null;
    const base = match?.[1] ?? id;
    const effort = match?.[2]?.toLowerCase();
    const group = groups.get(base) ?? { base, variants: [] };
    group.variants.push(effort ? { id, effort } : { id });
    groups.set(base, group);
  }
  return [...groups.values()];
}

function defaultVariant(provider: string, group: ModelChoice): string {
  const preferred = provider === "antigravity_cli"
    ? group.variants.find((variant) => variant.effort === "high")
    : undefined;
  return (preferred ?? group.variants[0])!.id;
}

export function selectableProviders(
  brands: readonly ProviderBrand[],
  models: readonly CatalogModel[],
  cliOnly: boolean,
): ProviderBrand[] {
  const modelProviders = new Set(models.map((model) => model.provider));
  return brands.filter(({ id, key_set }) =>
    key_set && modelProviders.has(id) && id !== "gemini_cli" &&
    (!cliOnly || isCliModelProvider(id)),
  );
}

export function firstModelSlot(
  provider: string,
  models: readonly CatalogModel[],
): TierModelSlot | undefined {
  const first = modelChoices(provider, models.filter((model) => model.provider === provider))[0];
  return first ? { provider, model: defaultVariant(provider, first) } : undefined;
}

interface ModelPickerProps {
  label: string;
  value?: TierModelSlot | undefined;
  brands: readonly ProviderBrand[];
  models: readonly CatalogModel[];
  onChange: (value: TierModelSlot) => void;
  ids: { provider: string; model: string; effort: string };
  cliOnly?: boolean;
  disabled?: boolean;
  inheritedFrom?: TierModelSlot | undefined;
  onInherit?: (() => void) | undefined;
  className: string;
}

export function ModelPicker({
  label,
  value,
  brands,
  models,
  onChange,
  ids,
  cliOnly = false,
  disabled = false,
  inheritedFrom,
  onInherit,
  className,
}: ModelPickerProps): ReactElement {
  const savedSlot = value ?? inheritedFrom;
  const slot = cliOnly && savedSlot && !isCliModelProvider(savedSlot.provider)
    ? undefined
    : savedSlot;
  const provider = slot?.provider ?? "";
  const providers = selectableProviders(brands, models, cliOnly);
  const groups = modelChoices(provider, models.filter((model) => model.provider === provider));
  const group = groups.find(({ base, variants }) =>
    base === slot?.model || variants.some(({ id }) => id === slot?.model),
  );
  const model = group?.base ?? slot?.model ?? "";
  const efforts = group?.variants.filter((variant) => variant.effort !== undefined) ?? [];
  const selectedVariant = group?.variants.find(({ id }) => id === slot?.model)?.id ??
    (group ? defaultVariant(provider, group) : "");
  const inherited = value === undefined && inheritedFrom !== undefined;
  const cliProviders = providers.filter(({ id }) => isCliModelProvider(id));
  const apiProviders = providers.filter(({ id }) => !isCliModelProvider(id));

  const renderProvider = (brand: ProviderBrand): ReactElement => (
    <option key={brand.id} value={brand.id}>{providerLabel(brand)}</option>
  );

  return (
    <>
      <select
        aria-label={label + " provider"}
        data-testid={ids.provider}
        value={inherited ? "__inherit__" : provider}
        disabled={disabled}
        onChange={(event) => {
          if (event.target.value === "__inherit__") {
            onInherit?.();
            return;
          }
          const next = firstModelSlot(event.target.value, models);
          if (next) onChange(next);
        }}
        className={`picker ${className}`}
      >
        {!onInherit && <option value="" disabled>Select provider…</option>}
        {onInherit && <option value="__inherit__">Inherit Global</option>}
        {cliProviders.length > 0 && <optgroup label="CLI Subscription">{cliProviders.map(renderProvider)}</optgroup>}
        {apiProviders.length > 0 && <optgroup label="API Key / Local Ollama">{apiProviders.map(renderProvider)}</optgroup>}
        {!inherited && provider && !providers.some(({ id }) => id === provider) && (
          <option value={provider} disabled>
            {providerLabel(brands.find(({ id }) => id === provider) ?? { id: provider, label: provider }) + " (unavailable)"}
          </option>
        )}
      </select>
      <select
        aria-label={label + " model"}
        data-testid={ids.model}
        value={model}
        disabled={disabled || inherited || !providers.some(({ id }) => id === provider)}
        onChange={(event) => {
          const next = groups.find(({ base }) => base === event.target.value);
          if (next) {
            const oldEffort = efforts.find(({ id }) => id === selectedVariant)?.effort;
            const preserved = next.variants.find((variant) => variant.effort === oldEffort);
            onChange({ ...slot, provider, model: preserved?.id ?? defaultVariant(provider, next) });
          }
        }}
        className={`picker ${className}`}
      >
        {!model && <option value="">Select model…</option>}
        {groups.map(({ base }) => <option key={base} value={base}>{base}</option>)}
        {model && !group && <option value={model}>{model}</option>}
      </select>
      {efforts.length > 0 && (
        <select
          aria-label={label + " effort"}
          data-testid={ids.effort}
          value={selectedVariant}
          disabled={disabled || inherited || !providers.some(({ id }) => id === provider)}
          onChange={(event) => onChange({ ...slot, provider, model: event.target.value })}
          className={`picker ${className}`}
        >
          {efforts.map(({ effort, id }) => (
            <option key={id} value={id}>
              {effort === "xhigh" ? "Extra high" : effort!.charAt(0).toUpperCase() + effort!.slice(1)}
            </option>
          ))}
        </select>
      )}
    </>
  );
}
