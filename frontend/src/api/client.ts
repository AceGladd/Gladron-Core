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

export function hasToken(): boolean {
  return token !== null && token.length > 0;
}

export type UnauthorizedHandler = () => void;
let unauthorizedHandler: UnauthorizedHandler | null = null;

export function setUnauthorizedHandler(fn: UnauthorizedHandler | null): void {
  unauthorizedHandler = fn;
}

export interface RequestOptions<T> {
  body?: unknown;
  query?: Record<string, string | number | boolean | undefined>;
  signal?: AbortSignal;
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

export async function request<T>(
  method: string,
  path: string,
  opts?: RequestOptions<T>,
): Promise<T> {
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
    Accept: "application/json",
  };
  if (hasToken() && token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  if (opts?.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  const timeoutSignal = AbortSignal.timeout(30_000);
  const signal = opts?.signal ? combineSignals(timeoutSignal, opts.signal) : timeoutSignal;

  const init: RequestInit = {
    method: method.toUpperCase(),
    headers,
    cache: "no-store",
    credentials: "omit",
    signal,
  };
  if (opts?.body !== undefined) {
    init.body = JSON.stringify(opts.body);
  }

  const res = await fetch(fullUrl, init);

  if (res.status === 204) {
    return undefined as T;
  }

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

    if (res.status === 401 && unauthorizedHandler) {
      try {
        unauthorizedHandler();
      } catch {
        // Silently preserve original ApiError
      }
    }

    throw new ApiError(res.status, code, message);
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
