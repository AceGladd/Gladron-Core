import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { WindowTitleBar } from "./WindowTitleBar";

describe("WindowTitleBar", () => {
  it("renders title, version badge, drag region, and invokes Tauri window controls", () => {
    const invoke = vi.fn().mockResolvedValue(null);
    (window as unknown as { __TAURI_INTERNALS__?: { invoke: typeof invoke } }).__TAURI_INTERNALS__ = {
      invoke,
    };

    render(<WindowTitleBar title="Gladron Brain Studio" version="v2.0" />);

    expect(screen.getByTestId("window-titlebar")).toHaveAttribute("data-tauri-drag-region");
    expect(screen.getByText("Gladron Brain Studio")).toBeInTheDocument();
    expect(screen.getByText("v2.0")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("window-minimize"));
    expect(invoke).toHaveBeenCalledWith("plugin:window|minimize", { label: "main" });

    fireEvent.click(screen.getByTestId("window-maximize"));
    expect(invoke).toHaveBeenCalledWith("plugin:window|toggle_maximize", { label: "main" });

    fireEvent.click(screen.getByTestId("window-close"));
    expect(invoke).toHaveBeenCalledWith("plugin:window|close", { label: "main" });
  });
});
