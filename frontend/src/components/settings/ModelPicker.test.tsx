import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState, type ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { CatalogModel, ProviderBrand, TierModelSlot } from "../../api/types";
import { DEFAULT_ENABLED_PROVIDERS, filterVisibleBrands } from "../../utils/providerVisibility";
import { ModelCatalog } from "./ModelCatalog";
import { ModelPicker, selectableProviders } from "./ModelPicker";

function brand(id: string, label: string, ready = true): ProviderBrand {
  return { id, label, keyless: id.endsWith("_cli"), local: false, key_set: ready,
    status: "ok", models: 1, fetched_at: null };
}

function catalogModel(provider: string, id: string): CatalogModel {
  return { provider, id, context_window: null, input_price_per_mtok: null,
    output_price_per_mtok: null, tags: [] };
}

const brands = [
  brand("antigravity_cli", "Antigravity · Session Quota"),
  brand("gemini", "Google Gemini"),
  brand("gemini_cli", "Gemini CLI"),
  brand("codex_cli", "ChatGPT Pro · Codex CLI"),
  brand("openai", "OpenAI", false),
];
const models = [
  catalogModel("antigravity_cli", "gemini-neon-low"),
  catalogModel("antigravity_cli", "gemini-neon-high"),
  catalogModel("gemini", "gemini-flash-preview"),
  catalogModel("gemini_cli", "old-gemini-model"),
  catalogModel("codex_cli", "gpt-astra:medium"),
  catalogModel("codex_cli", "gpt-astra:xhigh"),
  catalogModel("codex_cli", "plain-model"),
  catalogModel("openai", "unavailable-model"),
];

function Picker({ cliOnly = false, change }: {
  cliOnly?: boolean;
  change: (value: TierModelSlot) => void;
}): ReactElement {
  const [selection, setSelection] = useState<TierModelSlot>();
  return (
    <ModelPicker
      label="Test"
      value={selection}
      brands={brands}
      models={models}
      onChange={(next) => { setSelection(next); change(next); }}
      ids={{ provider: "provider", model: "model", effort: "effort" }}
      cliOnly={cliOnly}
      className=""
    />
  );
}

afterEach(cleanup);

describe("ModelPicker", () => {
  it("offers detected Codex only when it has a session and models, and honors opt-out", () => {
    const initial = filterVisibleBrands(brands, false, DEFAULT_ENABLED_PROVIDERS);
    expect(selectableProviders(initial, models, true)).toEqual([]);

    const defaults = filterVisibleBrands(brands, false, [...DEFAULT_ENABLED_PROVIDERS, "codex_cli"]);
    expect(selectableProviders(defaults, models, true).map(({ id }) => id)).toContain("codex_cli");

    const signedOut = defaults.map((entry) => entry.id === "codex_cli" ? { ...entry, key_set: false } : entry);
    expect(selectableProviders(signedOut, models, true).map(({ id }) => id)).not.toContain("codex_cli");
    const noCodexModels = models.filter(({ provider }) => provider !== "codex_cli");
    expect(selectableProviders(defaults, noCodexModels, true).map(({ id }) => id)).not.toContain("codex_cli");

    const optedOut = filterVisibleBrands(brands, false, ["antigravity_cli", "gemini"]);
    expect(selectableProviders(optedOut, models, true).map(({ id }) => id)).not.toContain("codex_cli");
  });

  it("shows Google API as model-only and hides unavailable providers and Gemini CLI", () => {
    const change = vi.fn();
    render(<Picker change={change} />);
    const provider = screen.getByTestId("provider");

    expect(within(provider).queryByRole("option", { name: "Gemini CLI" })).toBeNull();
    expect(within(provider).queryByRole("option", { name: "OpenAI" })).toBeNull();
    expect(within(provider).getByRole("option", { name: "Google API" })).toBeInTheDocument();
    fireEvent.change(provider, { target: { value: "gemini" } });

    expect(screen.getByTestId("model")).toHaveValue("gemini-flash-preview");
    expect(screen.queryByTestId("effort")).toBeNull();
    expect(change).toHaveBeenLastCalledWith({ provider: "gemini", model: "gemini-flash-preview" });
  });

  it("groups CLI model bases and sends only a supported effort for the selected model", () => {
    const change = vi.fn();
    render(<Picker cliOnly change={change} />);
    const provider = screen.getByTestId("provider");

    expect(within(provider).queryByRole("option", { name: "Google API" })).toBeNull();
    expect(within(provider).getByRole("option", { name: "Antigravity" })).toBeInTheDocument();
    expect(within(provider).getByRole("option", { name: "Codex CLI" })).toBeInTheDocument();
    fireEvent.change(provider, { target: { value: "antigravity_cli" } });
    expect(screen.getByTestId("model")).toHaveValue("gemini-neon");
    expect(screen.getByTestId("effort")).toHaveValue("gemini-neon-high");
    fireEvent.change(screen.getByTestId("effort"), { target: { value: "gemini-neon-low" } });
    expect(change).toHaveBeenLastCalledWith({ provider: "antigravity_cli", model: "gemini-neon-low" });

    fireEvent.change(provider, { target: { value: "codex_cli" } });
    expect(screen.getByTestId("model")).toHaveValue("gpt-astra");
    expect(within(screen.getByTestId("effort")).getAllByRole("option")).toHaveLength(2);
    fireEvent.change(screen.getByTestId("effort"), { target: { value: "gpt-astra:xhigh" } });
    expect(change).toHaveBeenLastCalledWith({ provider: "codex_cli", model: "gpt-astra:xhigh" });

    fireEvent.change(screen.getByTestId("model"), { target: { value: "plain-model" } });
    expect(screen.queryByTestId("effort")).toBeNull();
    expect(change).toHaveBeenLastCalledWith({ provider: "codex_cli", model: "plain-model" });
  });
});

describe("ModelCatalog", () => {
  it("lists each base once, filters by name and keeps assignment controls out of the list", () => {
    const select = vi.fn();
    render(<ModelCatalog brands={brands} models={models} activeBrandId="codex_cli" onSelect={select} />);
    const list = within(screen.getByRole("list", { name: "Models" }));
    expect(list.getAllByRole("listitem")).toHaveLength(2);
    expect(list.getByText("gpt-astra")).toBeInTheDocument();
    expect(list.queryByRole("button")).toBeNull();
    expect(screen.getByTestId("brand-row-codex_cli")).toHaveTextContent(/Codex CLI.*2$/);
    const search = screen.getByRole("searchbox");
    fireEvent.change(search, { target: { value: "ASTRA" } });
    expect(list.getAllByRole("listitem")).toHaveLength(1);
    expect(list.queryByText("plain-model")).toBeNull();
    fireEvent.click(screen.getByTestId("brand-row-antigravity_cli"));
    expect(select).toHaveBeenCalledWith("antigravity_cli");
    expect(search).toHaveValue("");
  });
});
