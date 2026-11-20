import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DesktopContextMenu, shouldBlockBrowserShortcut } from "./DesktopContextMenu";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function mockClipboard(initialRead = ""): {
  writeText: ReturnType<typeof vi.fn>;
  readText: ReturnType<typeof vi.fn>;
} {
  const writeText = vi.fn().mockResolvedValue(undefined);
  const readText = vi.fn().mockResolvedValue(initialRead);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText, readText },
  });
  return { writeText, readText };
}

describe("DesktopContextMenu", () => {
  it("suppresses native context menu silently on empty chrome/background areas", () => {
    render(
      <div>
        <div data-testid="empty-chrome">Shell Chrome</div>
        <DesktopContextMenu />
      </div>,
    );

    const target = screen.getByTestId("empty-chrome");
    const event = new MouseEvent("contextmenu", {
      bubbles: true,
      cancelable: true,
      clientX: 120,
      clientY: 80,
    });
    target.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(true);
    expect(screen.queryByTestId("desktop-context-menu")).toBeNull();
  });

  it("does not override a component-specific context menu that already called preventDefault", () => {
    const customSpy = vi.fn((e: React.MouseEvent<HTMLDivElement>) => {
      e.preventDefault();
    });

    render(
      <div>
        <div data-testid="chat-message" onContextMenu={customSpy}>
          Message content
        </div>
        <DesktopContextMenu />
      </div>,
    );

    const target = screen.getByTestId("chat-message");
    fireEvent.contextMenu(target, { clientX: 100, clientY: 100 });

    expect(customSpy).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("desktop-context-menu")).toBeNull();
  });

  it("opens Cut / Copy / Paste menu on editable inputs and executes Cut and Paste cleanly", async () => {
    const clipboard = mockClipboard("WORLD");

    render(
      <div>
        <input data-testid="demo-input" defaultValue="hello world" />
        <DesktopContextMenu />
      </div>,
    );

    const input = screen.getByTestId("demo-input") as HTMLInputElement;
    input.focus();
    input.setSelectionRange(6, 11);

    fireEvent.contextMenu(input, { clientX: 64, clientY: 64 });

    expect(screen.getByTestId("desktop-context-menu")).toBeTruthy();
    const cutBtn = screen.getByTestId("desktop-ctx-cut") as HTMLButtonElement;
    const copyBtn = screen.getByTestId("desktop-ctx-copy") as HTMLButtonElement;
    const pasteBtn = screen.getByTestId("desktop-ctx-paste") as HTMLButtonElement;

    expect(cutBtn.disabled).toBe(false);
    expect(copyBtn.disabled).toBe(false);
    expect(pasteBtn.disabled).toBe(false);

    // Cut selected "world"
    fireEvent.click(cutBtn);
    expect(clipboard.writeText).toHaveBeenCalledWith("world");
    expect(input.value).toBe("hello ");
    expect(screen.queryByTestId("desktop-context-menu")).toBeNull();

    // Right-click again with empty selection -> Cut & Copy disabled, Paste enabled
    input.setSelectionRange(6, 6);
    fireEvent.contextMenu(input, { clientX: 64, clientY: 64 });
    expect((screen.getByTestId("desktop-ctx-cut") as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId("desktop-ctx-copy") as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId("desktop-ctx-paste") as HTMLButtonElement).disabled).toBe(false);

    // Paste "WORLD"
    fireEvent.click(screen.getByTestId("desktop-ctx-paste"));
    await waitFor(() => {
      expect(input.value).toBe("hello WORLD");
    });
  });

  it("shows Copy-only menu when non-empty text is selected on non-editable content", () => {
    const clipboard = mockClipboard();
    vi.spyOn(window, "getSelection").mockReturnValue({
      toString: () => "selected log line",
    } as Selection);

    render(
      <div>
        <pre data-testid="log-block">selected log line</pre>
        <DesktopContextMenu />
      </div>,
    );

    fireEvent.contextMenu(screen.getByTestId("log-block"), { clientX: 80, clientY: 90 });

    expect(screen.getByTestId("desktop-context-menu")).toBeTruthy();
    expect(screen.queryByTestId("desktop-ctx-cut")).toBeNull();
    expect(screen.queryByTestId("desktop-ctx-paste")).toBeNull();

    const copyBtn = screen.getByTestId("desktop-ctx-copy");
    fireEvent.click(copyBtn);
    expect(clipboard.writeText).toHaveBeenCalledWith("selected log line");
    expect(screen.queryByTestId("desktop-context-menu")).toBeNull();
  });

  it("dismisses menu on Escape and outside click", () => {
    render(
      <div>
        <textarea data-testid="demo-textarea" defaultValue="abc" />
        <div data-testid="outside">Outside</div>
        <DesktopContextMenu />
      </div>,
    );

    const textarea = screen.getByTestId("demo-textarea");
    fireEvent.contextMenu(textarea, { clientX: 50, clientY: 50 });
    expect(screen.getByTestId("desktop-context-menu")).toBeTruthy();

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("desktop-context-menu")).toBeNull();

    fireEvent.contextMenu(textarea, { clientX: 50, clientY: 50 });
    expect(screen.getByTestId("desktop-context-menu")).toBeTruthy();

    fireEvent.mouseDown(screen.getByTestId("outside"));
    expect(screen.queryByTestId("desktop-context-menu")).toBeNull();
  });

  it("blocks browser shortcuts while preserving standard editor and command palette shortcuts", () => {
    render(<DesktopContextMenu />);

    const blockedEvents: KeyboardEventInit[] = [
      { key: "F5" },
      { key: "F12" },
      { key: "r", ctrlKey: true },
      { key: "R", ctrlKey: true, shiftKey: true },
      { key: "u", ctrlKey: true },
      { key: "p", ctrlKey: true },
      { key: "I", ctrlKey: true, shiftKey: true },
      { key: "J", ctrlKey: true, shiftKey: true },
      { key: "ArrowLeft", altKey: true },
      { key: "ArrowRight", altKey: true },
    ];

    for (const init of blockedEvents) {
      const ev = new KeyboardEvent("keydown", { ...init, bubbles: true, cancelable: true });
      expect(shouldBlockBrowserShortcut(ev)).toBe(true);
      window.dispatchEvent(ev);
      expect(ev.defaultPrevented).toBe(true);
    }

    const allowedEvents: KeyboardEventInit[] = [
      { key: "c", ctrlKey: true },
      { key: "v", ctrlKey: true },
      { key: "x", ctrlKey: true },
      { key: "a", ctrlKey: true },
      { key: "z", ctrlKey: true },
      { key: "y", ctrlKey: true },
      { key: "k", ctrlKey: true },
    ];

    for (const init of allowedEvents) {
      const ev = new KeyboardEvent("keydown", { ...init, bubbles: true, cancelable: true });
      expect(shouldBlockBrowserShortcut(ev)).toBe(false);
      window.dispatchEvent(ev);
      expect(ev.defaultPrevented).toBe(false);
    }
  });
});
