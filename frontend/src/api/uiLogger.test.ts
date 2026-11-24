import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  clearRecentUiEvents,
  getRecentUiEvents,
  installGlobalUiFlightListeners,
} from "./uiLogger";

describe("uiLogger global flight listeners", () => {
  let cleanupListeners: (() => void) | null = null;

  beforeEach(() => {
    clearRecentUiEvents();
  });

  afterEach(() => {
    if (cleanupListeners) {
      cleanupListeners();
      cleanupListeners = null;
    }
    clearRecentUiEvents();
  });

  it("captures sanitized stack, filename, lineno, and colno on window error", () => {
    cleanupListeners = installGlobalUiFlightListeners();

    const err = new Error(
      "Crash hitting http://127.0.0.1:8420/?token=secret-tok-123#access_token=abc",
    );
    err.stack = [
      "Error: Crash hitting ?token=secret-tok-123",
      "    at SettingsModal (http://127.0.0.1:8420/assets/index.js#token=supersecret:12:4)",
    ].join("\n");

    const ev = new ErrorEvent("error", {
      message: err.message,
      error: err,
      filename: "http://127.0.0.1:8420/assets/index.js?token=secret-tok-123#hash=secret",
      lineno: 42,
      colno: 7,
    });
    window.dispatchEvent(ev);

    const errors = getRecentUiEvents().filter((item) => item.category === "ui.error");
    expect(errors).toHaveLength(1);
    const logged = errors[0];
    expect(logged?.level).toBe("ERROR");
    expect(logged?.message).not.toContain("secret-tok-123");
    expect(logged?.message).not.toContain("access_token=abc");
    expect(logged?.detail).toMatchObject({
      kind: "error",
      lineno: 42,
      colno: 7,
    });
    const stack = logged?.detail?.["stack"];
    const filename = logged?.detail?.["filename"];
    expect(typeof stack).toBe("string");
    expect(stack).toContain("SettingsModal");
    expect(stack).not.toContain("supersecret");
    expect(typeof filename).toBe("string");
    expect(filename).not.toContain("secret-tok-123");
  });

  it("captures sanitized stack on unhandledrejection", () => {
    cleanupListeners = installGlobalUiFlightListeners();

    const err = new Error("Rejected request");
    err.stack = [
      "Error: Rejected request",
      "    at fetchJson (http://127.0.0.1:8420/assets/index.js?api_key=leak999:5:1)",
    ].join("\n");

    const ev = new Event("unhandledrejection");
    Object.defineProperty(ev, "reason", { value: err, configurable: true });
    window.dispatchEvent(ev);

    const errors = getRecentUiEvents().filter((item) => item.category === "ui.error");
    expect(errors).toHaveLength(1);
    const logged = errors[0];
    expect(logged?.detail?.["kind"]).toBe("unhandledrejection");
    const stack = logged?.detail?.["stack"];
    expect(typeof stack).toBe("string");
    expect(stack).toContain("fetchJson");
    expect(stack).not.toContain("leak999");
  });
});
