/**
 * Resilient WebSocket client for Gladron Core event streaming.
 */

import { parseEnvelope, type StreamEvent } from "./events";

export type StreamStatus = "connecting" | "open" | "reconnecting" | "closed";

export interface WebSocketLike {
  onopen: ((this: WebSocket, ev: Event) => unknown) | null;
  onclose: ((this: WebSocket, ev: CloseEvent) => unknown) | null;
  onerror: ((this: WebSocket, ev: Event) => unknown) | null;
  onmessage: ((this: WebSocket, ev: MessageEvent) => unknown) | null;
  close(code?: number, reason?: string): void;
}

export interface StreamStats {
  dropped: number;
  delivered: number;
  resyncs: number;
}

export type SetTimerFn = (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
export type ClearTimerFn = (id: ReturnType<typeof setTimeout>) => void;

export interface StreamClientOptions {
  onEvent: (e: StreamEvent) => void;
  onStatus: (s: StreamStatus) => void;
  onResync: () => Promise<void>;
  fetchTicket: () => Promise<string>;
  createSocket?: (url: string) => WebSocketLike;
  backoff?: { baseMs: number; maxMs: number };
  now?: () => number;
  random?: () => number;
  setTimer?: SetTimerFn;
  clearTimer?: ClearTimerFn;
}

export class StreamClient {
  private readonly opts: StreamClientOptions;
  private readonly setTimer: SetTimerFn;
  private readonly clearTimer: ClearTimerFn;

  private socket: WebSocketLike | null = null;
  private status: StreamStatus = "closed";
  private lastSeq = 0;
  private closed = false;
  private reconnectAttempts = 0;
  private heartbeatTimer: ReturnType<typeof setTimeout> | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private messageQueue: Promise<void> = Promise.resolve();

  public readonly stats: StreamStats = {
    dropped: 0,
    delivered: 0,
    resyncs: 0,
  };

  constructor(opts: StreamClientOptions) {
    this.opts = opts;
    this.setTimer = opts.setTimer ?? ((fn, ms) => globalThis.setTimeout(fn, ms));
    this.clearTimer = opts.clearTimer ?? ((id) => globalThis.clearTimeout(id));
  }

  public getStatus(): StreamStatus {
    return this.status;
  }

  public getLastSeq(): number {
    return this.lastSeq;
  }

  public setLastSeq(n: number): void {
    this.lastSeq = n;
  }

  private setStatus(s: StreamStatus): void {
    if (this.status !== s) {
      this.status = s;
      this.opts.onStatus(s);
    }
  }

  public async connect(lastSeq?: number): Promise<void> {
    if (lastSeq !== undefined) {
      this.lastSeq = lastSeq;
    }
    this.closed = false;

    if (this.reconnectTimer !== null) {
      this.clearTimer(this.reconnectTimer);
      this.reconnectTimer = null;
    }

    this.setStatus("connecting");

    let ticket: string;
    try {
      ticket = await this.opts.fetchTicket();
    } catch {
      if (!this.closed) {
        this.scheduleReconnect();
      }
      return;
    }

    if (this.closed) {
      return;
    }

    const isHttps =
      typeof window !== "undefined" && window.location?.protocol === "https:";
    const proto = isHttps ? "wss:" : "ws:";
    const host =
      typeof window !== "undefined" && window.location?.host
        ? window.location.host
        : "localhost";
    const url = `${proto}//${host}/ws/stream?ticket=${encodeURIComponent(ticket)}&last_seq=${this.lastSeq}`;

    let socket: WebSocketLike;
    try {
      if (this.opts.createSocket) {
        socket = this.opts.createSocket(url);
      } else if (typeof WebSocket !== "undefined") {
        socket = new WebSocket(url);
      } else {
        throw new Error("No WebSocket implementation available");
      }
    } catch {
      if (!this.closed) {
        this.scheduleReconnect();
      }
      return;
    }

    this.socket = socket;

    socket.onopen = (): void => {
      if (this.socket !== socket || this.closed) {
        return;
      }
      this.reconnectAttempts = 0;
      this.setStatus("open");
      this.resetHeartbeat();
    };

    socket.onmessage = (ev: MessageEvent): void => {
      if (this.socket !== socket || this.closed) {
        return;
      }
      this.handleIncomingMessage(ev.data);
    };

    socket.onerror = (err: Event): void => {
      if (this.socket !== socket || this.closed) {
        return;
      }
      // eslint-disable-next-line no-console
      console.error("StreamClient socket error:", err);
    };

    socket.onclose = (): void => {
      if (this.socket !== socket) {
        return;
      }
      this.clearHeartbeat();
      this.socket = null;
      if (this.closed) {
        this.setStatus("closed");
      } else {
        this.scheduleReconnect();
      }
    };
  }

  private isControlPing(raw: string): boolean {
    try {
      const parsed: unknown = JSON.parse(raw);
      if (
        typeof parsed === "object" &&
        parsed !== null &&
        !Array.isArray(parsed)
      ) {
        const rec = parsed as Record<string, unknown>;
        return (
          (rec["type"] === "ping" || rec["type"] === "heartbeat") &&
          rec["seq"] === undefined
        );
      }
      return false;
    } catch {
      return false;
    }
  }

  private handleIncomingMessage(rawData: unknown): void {
    this.resetHeartbeat();

    const text = typeof rawData === "string" ? rawData : String(rawData);
    if (this.isControlPing(text)) {
      return;
    }

    const event = parseEnvelope(text);
    if (!event) {
      this.stats.dropped++;
      return;
    }

    this.messageQueue = this.messageQueue.then(async () => {
      if (this.closed) {
        return;
      }

      if (event.seq === this.lastSeq) {
        // Duplicate event: ignore
        return;
      }

      if (event.seq > this.lastSeq + 1 || event.seq < this.lastSeq) {
        // Gap detected or server restarted backwards: trigger resync once
        this.stats.resyncs++;
        await this.opts.onResync();
        // Continue from the new lastSeq reported by the resync
        if (event.seq > this.lastSeq) {
          this.lastSeq = event.seq;
          this.stats.delivered++;
          this.opts.onEvent(event);
        }
        return;
      }

      // In-order event
      this.lastSeq = event.seq;
      this.stats.delivered++;
      this.opts.onEvent(event);
    });
  }

  private resetHeartbeat(): void {
    this.clearHeartbeat();
    if (!this.closed && this.status === "open") {
      this.heartbeatTimer = this.setTimer(() => {
        if (!this.closed && this.status === "open") {
          // 45s without messages while open: close socket and trigger reconnect
          try {
            this.socket?.close();
          } catch {
            // Socket close fallback
          }
        }
      }, 45_000);
    }
  }

  private clearHeartbeat(): void {
    if (this.heartbeatTimer !== null) {
      this.clearTimer(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private scheduleReconnect(): void {
    if (this.closed) {
      return;
    }
    this.setStatus("reconnecting");

    const baseMs = this.opts.backoff?.baseMs ?? 500;
    const maxMs = this.opts.backoff?.maxMs ?? 15_000;
    const rawBackoff = Math.min(
      baseMs * Math.pow(2, this.reconnectAttempts),
      maxMs,
    );
    const randomFn = this.opts.random ?? Math.random;
    // Jitter ±20% (multiplier between 0.8 and 1.2)
    const jitter = 1 + (randomFn() * 0.4 - 0.2);
    const delay = Math.round(rawBackoff * jitter);
    this.reconnectAttempts++;

    this.reconnectTimer = this.setTimer(() => {
      this.reconnectTimer = null;
      if (!this.closed) {
        void this.connect();
      }
    }, delay);
  }

  public close(): void {
    this.closed = true;
    this.clearHeartbeat();
    if (this.reconnectTimer !== null) {
      this.clearTimer(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.socket) {
      try {
        this.socket.close();
      } catch {
        // Socket already closed
      }
      this.socket = null;
    }
    this.setStatus("closed");
  }
}
