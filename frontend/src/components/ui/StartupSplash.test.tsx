import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { StartupSplash } from "./StartupSplash";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("StartupSplash", () => {
  it("keeps the logo mounted through a slow connection and dismisses only after readiness", async () => {
    vi.useFakeTimers();
    const dismiss = vi.fn();
    const { rerender, container } = render(<StartupSplash ready={false} onDismiss={dismiss} />);
    const logo = container.querySelector("img");
    expect(logo).toHaveAttribute("src", "/gladron_core_logo.png");
    expect(screen.getByRole("status")).toHaveTextContent("Connecting to Gladron Core...");
    await act(() => vi.advanceTimersByTime(5000));
    expect(dismiss).not.toHaveBeenCalled();
    rerender(<StartupSplash ready onDismiss={dismiss} />);
    expect(container.querySelector("img")).toBe(logo);
    expect(screen.getByRole("status")).toHaveTextContent("Core connected");
    await act(() => vi.advanceTimersByTime(180));
    expect(dismiss).toHaveBeenCalledOnce();
  });

  it("allows skipping a fast startup and cancels the timer on unmount", async () => {
    vi.useFakeTimers();
    const dismiss = vi.fn();
    const { unmount } = render(<StartupSplash ready onDismiss={dismiss} />);
    fireEvent.click(screen.getByRole("button", { name: "Skip Gladron Core startup splash" }));
    unmount();
    await act(() => vi.runAllTimers());
    expect(dismiss).toHaveBeenCalledOnce();
  });

  it("bypasses the intro delay for reduced motion", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("matchMedia", () => ({ matches: true }));
    const dismiss = vi.fn();
    render(<StartupSplash ready onDismiss={dismiss} />);
    await act(() => vi.advanceTimersByTime(180));
    expect(dismiss).toHaveBeenCalledOnce();
  });
});
