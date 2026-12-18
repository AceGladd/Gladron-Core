import { Search } from "lucide-react";
import { useState, type ReactElement } from "react";

import type { CatalogModel, ProviderBrand } from "../../api/types";
import { BrandIcon } from "../ui/BrandIcon";
import { modelChoices, providerLabel } from "./ModelPicker";

interface ModelCatalogProps {
  brands: readonly ProviderBrand[];
  models: readonly CatalogModel[];
  activeBrandId: string;
  onSelect: (id: string) => void;
}

function connectionLabel(brand: ProviderBrand): string {
  if (brand.id === "antigravity_cli" || brand.id === "codex_cli") {
    return brand.key_set ? "Session Quota · Ready" : "CLI Not Detected";
  }
  if (brand.key_set) return "Key set";
  if (brand.keyless) return brand.local ? "Local" : "Session Quota";
  return "No key";
}

export function ModelCatalog({
  brands, models, activeBrandId, onSelect,
}: ModelCatalogProps): ReactElement {
  const [search, setSearch] = useState("");
  const query = search.trim().toLowerCase();
  const groups = brands.map((brand) => ({
    brand,
    choices: modelChoices(brand.id, models.filter((model) => model.provider === brand.id)),
  }));
  const active = groups.find(({ brand }) => brand.id === activeBrandId);
  const visible = active?.choices.filter(({ base }) => base.toLowerCase().includes(query)) ?? [];

  return (
    <div className="@container">
      <div className="flex flex-col rounded-lg border border-border bg-card @min-[26rem]:flex-row">
        <div
          className="flex max-h-56 flex-wrap gap-1 overflow-auto border-b border-border p-1.5 @min-[26rem]:block @min-[26rem]:w-40 @min-[26rem]:shrink-0 @min-[26rem]:border-r @min-[26rem]:border-b-0"
          aria-label="Brands"
          data-testid="brand-list"
        >
          {groups.map(({ brand, choices }) => (
            <button
              key={brand.id}
              type="button"
              data-testid={`brand-row-${brand.id}`}
              aria-current={brand.id === activeBrandId ? "true" : undefined}
              title={connectionLabel(brand)}
              onClick={() => { setSearch(""); onSelect(brand.id); }}
              className="flex cursor-pointer items-center gap-2 rounded-md px-2 py-2 text-xs text-muted hover:text-foreground aria-current:bg-muted-bg aria-current:text-foreground @min-[26rem]:w-full"
            >
              <BrandIcon brand={brand.id} size={14} />
              <span className="truncate">{providerLabel(brand)}</span>
              <span className="sr-only">{brand.status} · {connectionLabel(brand)}</span>
              <span className="ml-auto text-[0.625rem] text-muted tabular-nums">{choices.length}</span>
            </button>
          ))}
        </div>
        <div className="min-w-0 flex-1">
          <label className="flex items-center gap-2 border-b border-border px-3 text-muted focus-within:text-foreground">
            <Search size={13} aria-hidden="true" />
            <input
              type="search"
              aria-label="Search models"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search models…"
              className="min-w-0 flex-1 bg-transparent py-2.5 text-xs text-foreground outline-none"
            />
          </label>
          {visible.length === 0 ? (
            <p className="p-4 text-center text-xs text-muted">
              {query ? "No matching models." : "No models for this brand."}
            </p>
          ) : (
            <ul key={activeBrandId} aria-label="Models" className="max-h-48 divide-y divide-border/60 overflow-y-auto px-3">
              {visible.map(({ base }) => (
                <li key={base} data-testid={`model-row-${base}`} className="py-1.5 font-mono text-xs break-all text-foreground">
                  {base}
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </div>
  );
}
