import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ModelControls } from "./ModelControls";

afterEach(cleanup);

describe("ModelControls", () => {
  it("can inspect defaults and collapse both selectors without changing the routing", () => {
    const save = vi.fn();
    render(
      <ModelControls defaults disabled={false} onDefaultsChange={save}>
        <span>Prompt</span><span>Code</span>
      </ModelControls>,
    );
    const toggle = screen.getByRole("button", { name: "Show model selectors" });
    expect(screen.queryByText("Prompt")).toBeNull();
    expect(screen.queryByText("Code")).toBeNull();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Prompt")).toBeInTheDocument();
    expect(screen.getByText("Code")).toBeInTheDocument();
    fireEvent.click(toggle);
    expect(screen.queryByText("Code")).toBeNull();
    expect(save).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("checkbox", { name: "Defaults" }));
    expect(save).toHaveBeenCalledWith(false);
  });

  it("shows custom selections and hides them when the profile switches back to defaults", () => {
    const controls = (defaults: boolean) => (
      <ModelControls key={String(defaults)} defaults={defaults} disabled onDefaultsChange={vi.fn()}>
        <span>Prompt</span>
      </ModelControls>
    );
    const { rerender } = render(controls(false));
    expect(screen.getByText("Prompt")).toBeInTheDocument();
    rerender(controls(true));
    expect(screen.queryByText("Prompt")).toBeNull();
    expect(screen.getByRole("checkbox")).toBeChecked();
  });
});
