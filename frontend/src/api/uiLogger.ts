/**
 * Continuous frontend UI flight logger capturing interactions, lifecycle events, and window errors.
 * Stores events in an in-memory ring buffer and ships telemetry to POST /api/logs/ui when authenticated.
 */

import { hasToken, request } from "./client";

export type UiFlightLevel = "DEBUG" | "INFO" | "WARN" | "ERROR";

export interface UiFlightEventInput {
  category: string;
  level?: UiFlightLevel | undefined;
  component: string;
  message: string;
  detail?: Record<string, unknown> | undefined;
}

export interface UiFlightEvent {
  id: string;
  ts: string;
  category: string;
  level: UiFlightLevel;
  component: string;
  message: string;
  detail?: Record<string, unknown> | undefined;
}

const MAX_UI_EVENTS = 500;

let eventCounter = 0;
const eventBuffer: UiFlightEvent[] = [];
let cachedSnapshot: readonly UiFlightEvent[] = [];
const listeners = new Set<() => void>();
let activeGlobalCleanup: (() => void) | null = null;

function createEventId(): string {
  eventCounter += 1;
  if (typeof globalThis.crypto !== "undefined" && typeof globalThis.crypto.randomUUID === "function") {
    return globalThis.crypto.randomUUID();
  }
  return `ui-${Date.now()}-${eventCounter}`;
}

function sanitizeErrorText(raw: string): string {
  const hashIndex = raw.indexOf("#");
  const withoutHash = hashIndex === -1 ? raw : raw.slice(0, hashIndex);
  const withoutUrls = withoutHash.replace(/\b[a-z]+:\/\/\S+/gi, "[redacted-url]");
  const cleaned = withoutUrls
    .replace(/\r?\n/g, " ")
    .trim()
    .slice(0, 400);
  return cleaned.length > 0 ? cleaned : "Unknown UI error";
}

function sanitizeStack(rawStack: unknown): string | undefined {
  if (typeof rawStack !== "string" || rawStack.trim().length === 0) {
    return undefined;
  }
  const redacted = rawStack
    .replace(/#[^\s'"`)]*/g, "")
    .replace(
      /([?&][a-z0-9_]*(?:token|key|secret|auth|password)[a-z0-9_]*=)[^\s&'"`)]*/gi,
      "$1[redacted]",
    )
    .split(/\r?\n/)
    .slice(0, 8)
    .join("\n")
    .trim()
    .slice(0, 600);
  return redacted.length > 0 ? redacted : undefined;
}

function notifyListeners(): void {
  cachedSnapshot = [...eventBuffer];
  for (const listener of listeners) {
    try {
      listener();
    } catch {
      // Ignore observer callback errors to preserve logger stability.
    }
  }
}

export function logUiEvent(event: UiFlightEventInput): void {
  const id = createEventId();
  const level: UiFlightLevel = event.level ?? "INFO";
  const detail: Record<string, unknown> = {
    ...(event.detail ?? {}),
    client_event_id: id,
  };

  const entry: UiFlightEvent = {
    id,
    ts: new Date().toISOString(),
    category: event.category,
    level,
    component: event.component,
    message: event.message,
    detail,
  };

  if (eventBuffer.length >= MAX_UI_EVENTS) {
    eventBuffer.shift();
  }
  eventBuffer.push(entry);
  notifyListeners();

  if (level === "ERROR" && event.category !== "error.ledger") {
    for (const errListener of uiErrorListeners) {
      try {
        errListener();
      } catch {
        // Ignore subscriber error
      }
    }
  }

  if (hasToken()) {
    void request("POST", "/api/logs/ui", {
      body: {
        category: entry.category,
        level: entry.level,
        component: entry.component,
        message: entry.message,
        detail,
      },
    }).catch(() => undefined);

    if (level === "ERROR" && entry.category === "ui.error") {
      void request("POST", "/api/logs/error-event", {
        body: {
          source: "ui",
          level: "ERROR",
          category: entry.category,
          component: entry.component,
          message: entry.message,
          error_code: "UI_RUNTIME_ERROR",
          detail,
        },
      }).catch(() => undefined);
    }
  }
}

const uiErrorListeners = new Set<() => void>();

export function subscribeUiErrorEvents(listener: () => void): () => void {
  uiErrorListeners.add(listener);
  return () => {
    uiErrorListeners.delete(listener);
  };
}

export function getRecentUiEvents(): readonly UiFlightEvent[] {
  return cachedSnapshot;
}

export function clearRecentUiEvents(): void {
  if (eventBuffer.length === 0) {
    return;
  }
  eventBuffer.length = 0;
  notifyListeners();
}

export function subscribeUiEvents(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function installGlobalUiFlightListeners(): () => void {
  if (typeof document === "undefined" || typeof window === "undefined") {
    return () => undefined;
  }

  if (activeGlobalCleanup !== null) {
    return activeGlobalCleanup;
  }

  const onDocumentClick = (event: MouseEvent): void => {
    const target = event.target;
    if (!(target instanceof Element)) {
      return;
    }
    const interactive = target.closest('button, [role="button"], [role="tab"], a');
    if (interactive === null) {
      return;
    }

    const testid = interactive.getAttribute("data-testid");
    const ariaLabel = interactive.getAttribute("aria-label");
    const tag = interactive.tagName.toLowerCase();
    const label = (interactive.textContent ?? "").trim().slice(0, 60);
    const descriptor = testid ?? ariaLabel ?? (label || tag);

    logUiEvent({
      category: "button.click",
      level: "INFO",
      component: "DOM",
      message: `Click ${tag}: ${descriptor}`,
      detail: {
        testid,
        ariaLabel,
        tag,
        label,
      },
    });
  };

  const onWindowError = (event: ErrorEvent): void => {
    const errObj: unknown = event.error;
    const rawMessage =
      errObj instanceof Error
        ? errObj.message || errObj.name
        : event.message || "Unhandled window error";
    const safeMessage = sanitizeErrorText(rawMessage);
    const stack = sanitizeStack(errObj instanceof Error ? errObj.stack : undefined);

    logUiEvent({
      category: "ui.error",
      level: "ERROR",
      component: "Window",
      message: safeMessage,
      detail: {
        kind: "error",
        ...(stack ? { stack } : {}),
        ...(event.filename ? { filename: sanitizeErrorText(event.filename) } : {}),
        ...(typeof event.lineno === "number" && event.lineno > 0 ? { lineno: event.lineno } : {}),
        ...(typeof event.colno === "number" && event.colno > 0 ? { colno: event.colno } : {}),
      },
    });
  };

  const onUnhandledRejection = (event: PromiseRejectionEvent): void => {
    const reason: unknown = event.reason;
    let rawMessage = "Unhandled promise rejection";
    let stack: string | undefined;
    if (reason instanceof Error) {
      rawMessage = reason.message || reason.name;
      stack = sanitizeStack(reason.stack);
    } else if (typeof reason === "string") {
      rawMessage = reason;
    } else if (
      reason !== null &&
      typeof reason === "object" &&
      "message" in reason &&
      typeof (reason as { message?: unknown }).message === "string"
    ) {
      rawMessage = (reason as { message: string }).message;
    }
    const safeMessage = sanitizeErrorText(rawMessage);

    logUiEvent({
      category: "ui.error",
      level: "ERROR",
      component: "Window",
      message: safeMessage,
      detail: {
        kind: "unhandledrejection",
        ...(stack ? { stack } : {}),
      },
    });
  };

  document.addEventListener("click", onDocumentClick, true);
  window.addEventListener("error", onWindowError);
  window.addEventListener("unhandledrejection", onUnhandledRejection);

  const cleanup = (): void => {
    document.removeEventListener("click", onDocumentClick, true);
    window.removeEventListener("error", onWindowError);
    window.removeEventListener("unhandledrejection", onUnhandledRejection);
    if (activeGlobalCleanup === cleanup) {
      activeGlobalCleanup = null;
    }
  };

  activeGlobalCleanup = cleanup;
  return cleanup;
}
