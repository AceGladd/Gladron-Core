import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { StartupSplash } from "./StartupSplash";

describe("StartupSplash dual-panel launcher", () => {
  afterEach(() => {
    cleanup();
  });
  it("renders both Brain and Core cards and emits selection on click", () => {
    const onSelect = vi.fn();
    render(<StartupSplash ready={true} onSelectPanel={onSelect} />);
    expect(screen.getByTestId("launch-brain-card")).toBeInTheDocument();
    expect(screen.getByTestId("launch-core-card")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("launch-brain-card"));
    expect(onSelect).toHaveBeenCalledWith("brain");
    fireEvent.click(screen.getByTestId("launch-core-card"));
    expect(onSelect).toHaveBeenCalledWith("core");
  });

  it("supports keyboard shortcuts 1 and 2 and remember toggle", () => {
    const onSelect = vi.fn();
    const onRemember = vi.fn();
    render(
      <StartupSplash
        ready={true}
        rememberChoice={false}
        onToggleRemember={onRemember}
        onSelectPanel={onSelect}
      />,
    );
    fireEvent.keyDown(window, { key: "1" });
    expect(onSelect).toHaveBeenCalledWith("brain");
    fireEvent.keyDown(window, { key: "2" });
    expect(onSelect).toHaveBeenCalledWith("core");
    fireEvent.click(screen.getByTestId("remember-choice-checkbox"));
    expect(onRemember).toHaveBeenCalledWith(true);
  });
});
