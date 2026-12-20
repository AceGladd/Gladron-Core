/**
 * Core HTTP client for Gladron Core API.
 */

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string);
  constructor(message: string);
  constructor(statusOrMessage: number | string, code = "API_ERROR", message?: string) {
    if (typeof statusOrMessage === "number") {
      super(message ?? code);
      this.status = statusOrMessage;
      this.code = code;
    } else {
      super(statusOrMessage);
      this.status = 500;
      this.code = "PARSE_ERROR";
    }
    this.name = "ApiError";
    Object.setPrototypeOf(this, ApiError.prototype);
  }
}

let token: string | null = null;

export function setToken(value: string | null): void {
  token = value;
}

export function getToken(): string | null {
  return token;
}

export function hasToken(): boolean {
  return token !== null && token.length > 0;
}

export type UnauthorizedHandler = () => void;
let unauthorizedHandler: UnauthorizedHandler | null = null;

export function setUnauthorizedHandler(fn: UnauthorizedHandler | null): void {
  unauthorizedHandler = fn;
}

export const DEFAULT_TIMEOUT_MS = 30_000;
export const LONG_LLM_TIMEOUT_MS = 300_000;
export const NO_TIMEOUT_MS = 0;

export interface ApiTrafficEntry {
  id: string;
  ts: string;
  method: string;
  path: string;
  status: number | null;
  durationMs: number;
  ok: boolean;
  errorCode?: string;
  errorMessage?: string;
}

const MAX_TRAFFIC_ENTRIES = 120;
let trafficSeq = 0;
const trafficBuffer: ApiTrafficEntry[] = [];
let trafficSnapshot: readonly ApiTrafficEntry[] = [];
const trafficListeners = new Set<() => void>();
const errorEventListeners = new Set<() => void>();

let pageUnloading = false;
let suppressNetworkErrorsUntilMs = 0;

if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  const markUnloading = (): void => {
    pageUnloading = true;
  };
  window.addEventListener("beforeunload", markUnloading);
  window.addEventListener("pagehide", markUnloading);
}

export function suppressNetworkErrorReporting(durationMs = 30_000): void {
  suppressNetworkErrorsUntilMs = Math.max(
    suppressNetworkErrorsUntilMs,
    Date.now() + Math.max(0, durationMs),
  );
}

export function resetNetworkErrorSuppressionForTest(): void {
  pageUnloading = false;
  suppressNetworkErrorsUntilMs = 0;
}

function shouldSuppressNetworkError(): boolean {
  return pageUnloading || Date.now() < suppressNetworkErrorsUntilMs;
}

function notifyTrafficListeners(): void {
  trafficSnapshot = [...trafficBuffer];
  for (const listener of trafficListeners) {
    try {
      listener();
    } catch {
      // Ignore subscriber exceptions
    }
  }
}

function recordTrafficEntry(entry: ApiTrafficEntry): void {
  if (
    entry.path.startsWith("/api/logs/ui") ||
    entry.path.startsWith("/api/logs/error-event")
  ) {
    return;
  }
  if (trafficBuffer.length >= MAX_TRAFFIC_ENTRIES) {
    trafficBuffer.shift();
  }
  trafficBuffer.push(entry);
  notifyTrafficListeners();
}

export function getRecentApiTraffic(): readonly ApiTrafficEntry[] {
  return trafficSnapshot;
}

export function clearRecentApiTraffic(): void {
  if (trafficBuffer.length === 0) {
    return;
  }
  trafficBuffer.length = 0;
  notifyTrafficListeners();
}

export function subscribeApiTraffic(listener: () => void): () => void {
  trafficListeners.add(listener);
  return () => {
    trafficListeners.delete(listener);
  };
}

export function subscribeApiErrorEvents(listener: () => void): () => void {
  errorEventListeners.add(listener);
  return () => {
    errorEventListeners.delete(listener);
  };
}

function reportPersistentApiError(
  method: string,
  path: string,
  status: number | null,
  code: string,
  message: string,
): void {
  if (path.startsWith("/api/logs/")) {
    return;
  }
  for (const listener of errorEventListeners) {
    try {
      listener();
    } catch {
      // Ignore listener failure
    }
  }
  if (!hasToken() || !token) {
    return;
  }
  try {
    void fetch("/api/logs/error-event", {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({
        source: "api",
        level: status !== null && status >= 500 ? "CRITICAL" : "ERROR",
        category: "http.failure",
        component: `${method.toUpperCase()} ${path}`,
        message: `${code}: ${message}`,
        error_code: code,
        http_status: status,
        detail: { method: method.toUpperCase(), path },
      }),
      cache: "no-store",
      credentials: "omit",
    }).catch(() => undefined);
  } catch {
    // Never recursively fail on telemetry forwarding
  }
}

export interface RequestOptions<T> {
  body?: unknown;
  query?: Record<string, string | number | boolean | undefined>;
  signal?: AbortSignal;
  timeoutMs?: number | null;
  guard?: (v: unknown) => v is T;
}

function combineSignals(s1: AbortSignal, s2: AbortSignal): AbortSignal {
  if (typeof AbortSignal.any === "function") {
    return AbortSignal.any([s1, s2]);
  }
  const controller = new AbortController();
  if (s1.aborted) {
    controller.abort(s1.reason);
    return controller.signal;
  }
  if (s2.aborted) {
    controller.abort(s2.reason);
    return controller.signal;
  }
  const onAbort1 = (): void => controller.abort(s1.reason);
  const onAbort2 = (): void => controller.abort(s2.reason);
  s1.addEventListener("abort", onAbort1, { once: true });
  s2.addEventListener("abort", onAbort2, { once: true });
  return controller.signal;
}

async function executeFetch(
  method: string,
  path: string,
  acceptHeader: string,
  opts?: {
    body?: unknown;
    query?: Record<string, string | number | boolean | undefined>;
    signal?: AbortSignal;
    timeoutMs?: number | null;
  },
): Promise<Response> {
  if (!path.startsWith("/api/")) {
    throw new ApiError(400, "INVALID_PATH", "Path must start with /api/");
  }

  let fullUrl = path;
  if (opts?.query) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(opts.query)) {
      if (value !== undefined) {
        params.set(key, String(value));
      }
    }
    const queryString = params.toString();
    if (queryString.length > 0) {
      fullUrl += (path.includes("?") ? "&" : "?") + queryString;
    }
  }

  const headers: Record<string, string> = {
    Accept: acceptHeader,
  };
  if (hasToken() && token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  if (opts?.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  const uncapped =
    opts?.timeoutMs === null ||
    opts?.timeoutMs === 0 ||
    opts?.timeoutMs === Number.POSITIVE_INFINITY;
  const timeoutSignal = uncapped
    ? undefined
    : AbortSignal.timeout(
        typeof opts?.timeoutMs === "number" && opts.timeoutMs > 0
          ? opts.timeoutMs
          : DEFAULT_TIMEOUT_MS,
      );
  const signal =
    timeoutSignal && opts?.signal
      ? combineSignals(timeoutSignal, opts.signal)
      : (timeoutSignal ?? opts?.signal);

  const upperMethod = method.toUpperCase();
  const init: RequestInit = {
    method: upperMethod,
    headers,
    cache: "no-store",
    credentials: "omit",
  };
  if (signal !== undefined) {
    init.signal = signal;
  }
  if (opts?.body !== undefined) {
    init.body = JSON.stringify(opts.body);
  }

  const startedAt =
    typeof performance !== "undefined" && typeof performance.now === "function"
      ? performance.now()
      : Date.now();
  let res: Response;
  try {
    res = await fetch(fullUrl, init);
  } catch (err: unknown) {
    const durationMs = Math.max(
      0,
      Math.round(
        (typeof performance !== "undefined" && typeof performance.now === "function"
          ? performance.now()
          : Date.now()) - startedAt,
      ),
    );
    const errObj =
      typeof err === "object" && err !== null
        ? (err as { name?: unknown; message?: unknown })
        : null;
    const errName =
      err instanceof Error
        ? err.name
        : typeof errObj?.name === "string"
          ? errObj.name
          : "";
    const isTimeout = errName === "TimeoutError";
    const isAbort = isTimeout || errName === "AbortError";
    const errMessage =
      err instanceof Error
        ? err.message
        : typeof errObj?.message === "string"
          ? errObj.message
          : "Network request failed";
    trafficSeq += 1;
    recordTrafficEntry({
      id: `api-${trafficSeq}`,
      ts: new Date().toISOString(),
      method: upperMethod,
      path,
      status: null,
      durationMs,
      ok: false,
      errorCode: isTimeout ? "TIMEOUT" : isAbort ? "ABORTED" : "NETWORK_ERROR",
      errorMessage: errMessage,
    });
    if (!isAbort && !shouldSuppressNetworkError()) {
      reportPersistentApiError(upperMethod, path, null, "NETWORK_ERROR", errMessage);
    }
    throw err;
  }

  const elapsedMs = Math.max(
    0,
    Math.round(
      (typeof performance !== "undefined" && typeof performance.now === "function"
        ? performance.now()
        : Date.now()) - startedAt,
    ),
  );

  if (!res.ok) {
    let code = "HTTP_ERROR";
    let message = `HTTP ${res.status}`;

    try {
      const errorBody: unknown = await res.json();
      if (
        errorBody !== null &&
        typeof errorBody === "object" &&
        "error" in errorBody &&
        errorBody.error !== null &&
        typeof errorBody.error === "object"
      ) {
        const errObj = errorBody.error as Record<string, unknown>;
        if (typeof errObj["code"] === "string") {
          code = errObj["code"];
        }
        if (typeof errObj["message"] === "string") {
          message = errObj["message"];
        }
      }
    } catch {
      // Body is not JSON or cannot be read; fallback message HTTP <status> is kept.
    }

    trafficSeq += 1;
    recordTrafficEntry({
      id: `api-${trafficSeq}`,
      ts: new Date().toISOString(),
      method: upperMethod,
      path,
      status: res.status,
      durationMs: elapsedMs,
      ok: false,
      errorCode: code,
      errorMessage: message,
    });
    if (res.status >= 500) {
      reportPersistentApiError(upperMethod, path, res.status, code, message);
    }

    if (res.status === 401 && unauthorizedHandler) {
      try {
        unauthorizedHandler();
      } catch {
        // Silently preserve original ApiError
      }
    }

    throw new ApiError(res.status, code, message);
  }

  trafficSeq += 1;
  recordTrafficEntry({
    id: `api-${trafficSeq}`,
    ts: new Date().toISOString(),
    method: upperMethod,
    path,
    status: res.status,
    durationMs: elapsedMs,
    ok: true,
  });

  return res;
}

export async function request<T>(
  method: string,
  path: string,
  opts?: RequestOptions<T>,
): Promise<T> {
  const res = await executeFetch(method, path, "application/json", opts);

  if (res.status === 204) {
    return undefined as T;
  }

  const text = await res.text();
  if (!text || text.trim().length === 0) {
    return undefined as T;
  }

  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    throw new ApiError(res.status, "JSON_PARSE_ERROR", "Failed to parse JSON response");
  }

  if (opts?.guard) {
    if (!opts.guard(data)) {
      throw new ApiError(res.status, "INVALID_RESPONSE", `unexpected response shape: ${path}`);
    }
  }

  return data as T;
}

export async function requestText(
  method: string,
  path: string,
  opts?: Omit<RequestOptions<string>, "guard">,
): Promise<string> {
  const res = await executeFetch(method, path, "text/plain, application/json", opts);

  if (res.status === 204) {
    return "";
  }

  return await res.text();
}
