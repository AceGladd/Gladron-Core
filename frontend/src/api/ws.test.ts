import * as fs from "node:fs";
import * as path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  EVENT_TYPES,
  parseEnvelope,
  type EventType,
  type StreamEvent,
} from "./events";
import { StreamClient, type StreamStatus, type WebSocketLike } from "./ws";

class FakeWebSocket implements WebSocketLike {
  public readonly url: string;
  public onopen: ((this: WebSocket, ev: Event) => unknown) | null = null;
  public onclose: ((this: WebSocket, ev: CloseEvent) => unknown) | null = null;
  public onerror: ((this: WebSocket, ev: Event) => unknown) | null = null;
  public onmessage: ((this: WebSocket, ev: MessageEvent) => unknown) | null = null;
  public isClosed = false;

  constructor(url: string) {
    this.url = url;
  }

  public open(): void {
    if (this.onopen) {
      this.onopen.call(this as unknown as WebSocket, new Event("open"));
    }
  }

  public sendServerMessage(data: string): void {
    if (this.onmessage) {
      this.onmessage.call(
        this as unknown as WebSocket,
        new MessageEvent("message", { data }),
      );
    }
  }

  public triggerError(err?: Event): void {
    if (this.onerror) {
      this.onerror.call(
        this as unknown as WebSocket,
        err ?? new Event("error"),
      );
    }
  }

  public close(): void {
    this.isClosed = true;
    if (this.onclose) {
      this.onclose.call(
        this as unknown as WebSocket,
        new CloseEvent("close"),
      );
    }
  }
}

const flushAsync = async (): Promise<void> => {
  await Promise.resolve();
  await Promise.resolve();
};

function makeSampleEvent(
  seq: number,
  eventSeq = 1,
  type: EventType = "run_state_changed",
): string {
  return JSON.stringify({
    seq,
    event_seq: eventSeq,
    project_id: "proj-1",
    type,
    timestamp: "2026-11-08T12:00:00.000Z",
    payload: {
      from: "IDLE",
      to: "PREPARING",
      reason: "start test",
      version: 1,
    },
  });
}

describe("StreamClient & WebSocket Events", () => {
  let createdSockets: FakeWebSocket[] = [];
  let currentSocket: FakeWebSocket | null = null;

  beforeEach(() => {
    vi.useFakeTimers();
    createdSockets = [];
    currentSocket = null;
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  function createTestClient(overrides?: {
    onEvent?: (e: StreamEvent) => void;
    onStatus?: (s: StreamStatus) => void;
    onResync?: () => Promise<void>;
    fetchTicket?: () => Promise<string>;
    random?: () => number;
  }) {
    let ticketCounter = 0;
    const receivedEvents: StreamEvent[] = [];
    const statusHistory: StreamStatus[] = [];
    const resyncCalls: number[] = [];

    const fetchTicket =
      overrides?.fetchTicket ??
      vi.fn(async () => {
        await Promise.resolve();
        ticketCounter++;
        return `ticket-${ticketCounter}`;
      });

    const onEvent =
      overrides?.onEvent ??
      vi.fn((e: StreamEvent) => {
        receivedEvents.push(e);
      });

    const onStatus =
      overrides?.onStatus ??
      vi.fn((s: StreamStatus) => {
        statusHistory.push(s);
      });

    const onResync = vi.fn(
      overrides?.onResync ??
        (async () => {
          await Promise.resolve();
          resyncCalls.push(Date.now());
        }),
    );

    const client = new StreamClient({
      onEvent,
      onStatus,
      onResync,
      fetchTicket,
      createSocket: (url: string) => {
        const ws = new FakeWebSocket(url);
        createdSockets.push(ws);
        currentSocket = ws;
        return ws;
      },
      backoff: { baseMs: 500, maxMs: 15_000 },
      random: overrides?.random ?? (() => 0.5), // exact 0% jitter for deterministic timing
    });

    return {
      client,
      fetchTicket,
      onEvent,
      onStatus,
      onResync,
      receivedEvents,
      statusHistory,
      resyncCalls,
    };
  }

  it("fetches ticket per connect, builds URL with ticket and last_seq without secret tokens", async () => {
    const { client, fetchTicket } = createTestClient();

    const connectPromise = client.connect(42);
    await flushAsync();
    await connectPromise;

    expect(fetchTicket).toHaveBeenCalledTimes(1);
    expect(currentSocket).not.toBeNull();
    expect(currentSocket?.url).toContain("ticket=ticket-1");
    expect(currentSocket?.url).toContain("last_seq=42");
    expect(currentSocket?.url).not.toContain("token");
    expect(currentSocket?.url).not.toContain("secret");
  });

  it("handles ordered event delivery and updates lastSeq", async () => {
    const { client, receivedEvents } = createTestClient();

    await client.connect(0);
    currentSocket?.open();

    currentSocket?.sendServerMessage(makeSampleEvent(1));
    await flushAsync();

    currentSocket?.sendServerMessage(makeSampleEvent(2));
    await flushAsync();

    currentSocket?.sendServerMessage(makeSampleEvent(3));
    await flushAsync();

    expect(receivedEvents.map((e) => e.seq)).toEqual([1, 2, 3]);
    expect(client.getLastSeq()).toBe(3);
    expect(client.stats.delivered).toBe(3);
    expect(client.stats.dropped).toBe(0);
  });

  it("ignores duplicate or older events", async () => {
    const { client, receivedEvents } = createTestClient();

    await client.connect(5);
    currentSocket?.open();

    // Event with seq <= lastSeq (5)
    currentSocket?.sendServerMessage(makeSampleEvent(5));
    await flushAsync();

    currentSocket?.sendServerMessage(makeSampleEvent(3));
    await flushAsync();

    expect(receivedEvents.length).toBe(0);

    // Event with seq 6 delivered
    currentSocket?.sendServerMessage(makeSampleEvent(6));
    await flushAsync();

    expect(receivedEvents.length).toBe(1);
    expect(receivedEvents[0]?.seq).toBe(6);

    // Re-send seq 6 (duplicate) -> ignored
    currentSocket?.sendServerMessage(makeSampleEvent(6));
    await flushAsync();

    expect(receivedEvents.length).toBe(1);
  });

  it("triggers exactly one resync on sequence gap and continues from updated lastSeq", async () => {
    let clientRef: StreamClient | null = null;
    const { client, onResync, receivedEvents } = createTestClient({
      onResync: async () => {
        await Promise.resolve();
        // simulate caller resync catching up to seq 9 via REST
        clientRef?.setLastSeq(9);
      },
    });
    clientRef = client;

    await client.connect(5);
    currentSocket?.open();

    // Event with gap: received 10 while lastSeq is 5 (10 > 5 + 1)
    currentSocket?.sendServerMessage(makeSampleEvent(10));
    await flushAsync();

    expect(onResync).toHaveBeenCalledTimes(1);
    expect(client.stats.resyncs).toBe(1);
    // After resync caught up to 9, event 10 is newer than 9 so it gets delivered
    expect(client.getLastSeq()).toBe(10);
    expect(receivedEvents.length).toBe(1);
    expect(receivedEvents[0]?.seq).toBe(10);
  });

  it("triggers resync when sequence counter goes backwards (server restarted)", async () => {
    let clientRef: StreamClient | null = null;
    const { client, onResync, receivedEvents } = createTestClient({
      onResync: async () => {
        await Promise.resolve();
        // server restarted, client resync resets base sequence to 0
        clientRef?.setLastSeq(0);
      },
    });
    clientRef = client;

    await client.connect(100);
    currentSocket?.open();

    // Event with seq 1 when lastSeq is 100 (1 < 100)
    currentSocket?.sendServerMessage(makeSampleEvent(1));
    await flushAsync();

    expect(onResync).toHaveBeenCalledTimes(1);
    expect(client.stats.resyncs).toBe(1);
    expect(client.getLastSeq()).toBe(1);
    expect(receivedEvents.length).toBe(1);
    expect(receivedEvents[0]?.seq).toBe(1);
  });

  it("reconnects with exponential backoff and fetches a new ticket on each attempt", async () => {
    const { client, fetchTicket, statusHistory } = createTestClient({
      random: () => 0.5, // 0% jitter -> exactly base * 2^attempt
    });

    await client.connect(0);
    expect(fetchTicket).toHaveBeenCalledTimes(1);
    const firstSocket = currentSocket;
    firstSocket?.open();

    expect(statusHistory).toContain("connecting");
    expect(statusHistory).toContain("open");

    // Close unexpectedly
    firstSocket?.close();
    await flushAsync();

    expect(client.getStatus()).toBe("reconnecting");

    // Attempt 0 backoff: 500ms
    vi.advanceTimersByTime(499);
    expect(fetchTicket).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(1);
    await flushAsync();
    expect(fetchTicket).toHaveBeenCalledTimes(2);
    expect(currentSocket).not.toBe(firstSocket);
    const secondSocket = currentSocket;

    // Second socket fails immediately
    secondSocket?.close();
    await flushAsync();

    // Attempt 1 backoff: 500 * 2 = 1000ms
    vi.advanceTimersByTime(999);
    expect(fetchTicket).toHaveBeenCalledTimes(2);

    vi.advanceTimersByTime(1);
    await flushAsync();
    expect(fetchTicket).toHaveBeenCalledTimes(3);

    // Cleanup
    client.close();
  });

  it("stops reconnecting when close() is called", async () => {
    const { client, fetchTicket } = createTestClient();

    await client.connect(0);
    currentSocket?.open();

    client.close();
    expect(client.getStatus()).toBe("closed");

    // Advance time significantly
    vi.advanceTimersByTime(60_000);
    await flushAsync();

    // No new ticket fetch or socket creation
    expect(fetchTicket).toHaveBeenCalledTimes(1);
    expect(client.getStatus()).toBe("closed");
  });

  it("drops malformed JSON, invalid envelopes, and unknown or invalid-payload messages with counter", async () => {
    const { client, receivedEvents } = createTestClient();

    await client.connect(0);
    currentSocket?.open();

    // 1. Invalid JSON
    currentSocket?.sendServerMessage("NOT_JSON");
    await flushAsync();
    expect(client.stats.dropped).toBe(1);

    // 2. Non-object
    currentSocket?.sendServerMessage(JSON.stringify("just a string"));
    await flushAsync();
    expect(client.stats.dropped).toBe(2);

    // 3. Missing sequence
    currentSocket?.sendServerMessage(
      JSON.stringify({
        type: "run_state_changed",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {},
      }),
    );
    await flushAsync();
    expect(client.stats.dropped).toBe(3);

    // 4. Unknown event type
    currentSocket?.sendServerMessage(
      JSON.stringify({
        seq: 1,
        event_seq: 1,
        project_id: null,
        type: "non_existent_event_type",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {},
      }),
    );
    await flushAsync();
    expect(client.stats.dropped).toBe(4);

    // 5. Valid type but invalid payload structure
    currentSocket?.sendServerMessage(
      JSON.stringify({
        seq: 1,
        event_seq: 1,
        project_id: null,
        type: "run_state_changed",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          from: 123, // should be string
        },
      }),
    );
    await flushAsync();
    expect(client.stats.dropped).toBe(5);

    expect(receivedEvents.length).toBe(0);
    client.close();
  });

  it("triggers heartbeat timeout reconnect after 45 seconds without messages", async () => {
    const { client } = createTestClient();

    await client.connect(0);
    const socket = currentSocket;
    socket?.open();

    expect(client.getStatus()).toBe("open");
    expect(socket?.isClosed).toBe(false);

    // Advance 44 seconds (heartbeat not expired)
    vi.advanceTimersByTime(44_000);
    expect(socket?.isClosed).toBe(false);

    // Advance 1 more second to reach 45 seconds
    vi.advanceTimersByTime(1_000);
    expect(socket?.isClosed).toBe(true);

    client.close();
  });

  it("resets heartbeat timer cleanly on server control ping without dropping", async () => {
    const { client, receivedEvents } = createTestClient();

    await client.connect(0);
    const socket = currentSocket;
    socket?.open();

    // Advance 25s, receive server ping control frame, then advance 30s more (>45s total)
    vi.advanceTimersByTime(25_000);
    socket?.sendServerMessage(
      JSON.stringify({ type: "ping", ts: "2026-11-16T00:00:25Z" }),
    );
    await flushAsync();

    vi.advanceTimersByTime(30_000);
    expect(socket?.isClosed).toBe(false);
    expect(client.getStatus()).toBe("open");
    expect(client.stats.dropped).toBe(0);
    expect(receivedEvents).toHaveLength(0);

    client.close();
  });

  it("tracks status transitions correctly", async () => {
    const statuses: StreamStatus[] = [];
    const { client } = createTestClient({
      onStatus: (s) => statuses.push(s),
    });

    expect(client.getStatus()).toBe("closed");

    const p = client.connect(0);
    await flushAsync();
    await p;

    expect(statuses).toContain("connecting");

    currentSocket?.open();
    expect(statuses).toContain("open");

    currentSocket?.close();
    await flushAsync();
    expect(statuses).toContain("reconnecting");

    client.close();
    expect(statuses[statuses.length - 1]).toBe("closed");
  });

  describe("Event Specification Contract", () => {
    it("asserts EVENT_TYPES exactly matches the 22 event types in docs/ws-events.md", () => {
      const docPath = path.resolve(__dirname, "../../../docs/ws-events.md");
      expect(fs.existsSync(docPath)).toBe(true);

      const content = fs.readFileSync(docPath, "utf-8");
      const section3 =
        content
          .split("## 3. Registered Event Payloads")[1]
          ?.split("## 4. REST")[0] ?? "";

      const parsedDocTypes: string[] = [];
      for (const rawLine of section3.split("\n")) {
        const line = rawLine.trim();
        if (line.startsWith("### `") && line.endsWith("`")) {
          parsedDocTypes.push(line.slice(5, -1));
        }
      }

      expect(parsedDocTypes.length).toBe(22);
      expect(EVENT_TYPES).toEqual(parsedDocTypes);
    });

    it("verifies parseEnvelope correctly validates each of the 22 event payload structures", () => {
      for (const evType of EVENT_TYPES) {
        let validPayload: Record<string, unknown> = {};

        switch (evType) {
          case "run_state_changed":
            validPayload = {
              from: "IDLE",
              to: "PREPARING",
              reason: "test",
              version: 1,
            };
            break;
          case "module_status_changed":
            validPayload = {
              module_id: "m1",
              order_index: 1,
              status: "IN_PROGRESS",
              code_attempts: 1,
            };
            break;
          case "attempt_started":
            validPayload = {
              module_id: "m1",
              attempt_number: 1,
              ladder_level: 1,
            };
            break;
          case "preflight_result":
            validPayload = {
              module_id: "m1",
              passed: true,
              findings_count: 0,
            };
            break;
          case "map_status":
            validPayload = {
              provider: "graphify",
              degraded: false,
              commit: "abc",
              message: "ok",
            };
            break;
          case "worker_output":
            validPayload = {
              module_id: "m1",
              attempt_number: 1,
              text: "output",
            };
            break;
          case "gate_started":
            validPayload = { gate: "G0" };
            break;
          case "gate_finished":
            validPayload = {
              gate: "G0",
              status: "PASSED",
              findings_count: 0,
              duration_ms: 10,
            };
            break;
          case "finding":
            validPayload = {
              gate: "G1",
              severity: "HIGH",
              rule_id: "F2",
              message: "msg",
            };
            break;
          case "verification_finished":
            validPayload = {
              attempt_id: "att-1",
              passed: true,
              fingerprint: "fp",
            };
            break;
          case "decision_required":
            validPayload = { kind: "arr" };
            break;
          case "proposal_created":
            validPayload = {
              proposal_id: "p1",
              kind: "rule",
              text: "txt",
            };
            break;
          case "halt_report_ready":
            validPayload = { module_id: "m1", path: "p" };
            break;
          case "cost_update":
            validPayload = {
              provider: "p",
              model: "m",
              tokens_in: 1,
              tokens_out: 2,
              estimated_cost_usd: 0.1,
              spent_today_usd: 0.5,
            };
            break;
          case "notification":
            validPayload = { kind: "k", title: "t", body: "b" };
            break;
          case "command":
            validPayload = { name: "n", actor: "a" };
            break;
          case "runner_error":
            validPayload = { detail: "d" };
            break;
          case "project_created":
            validPayload = {
              project_id: "p",
              name: "n",
              repo_path: "r",
              base_branch: "b",
            };
            break;
          case "project_updated":
            validPayload = { project_id: "p", auto_pilot: true };
            break;
          case "slice_applied":
            validPayload = { module_id: "m", reason: "r" };
            break;
          case "telemetry_updated":
            validPayload = {
              module_id: "m",
              attempt_number: 1,
              tokens_in: 10,
              tokens_out: 20,
            };
            break;
          case "chat_task_stage":
            validPayload = {
              chat_id: "chat-1",
              stage: "planning",
              attempt: 1,
              max_attempts: 3,
              message: "Planning task execution",
              detail: {},
            };
            break;
        }

        const envelopeStr = JSON.stringify({
          seq: 1,
          event_seq: 1,
          project_id: "p1",
          type: evType,
          timestamp: "2026-11-08T00:00:00Z",
          payload: validPayload,
        });

        const parsed = parseEnvelope(envelopeStr);
        expect(parsed, `Failed to parse envelope for ${evType}`).not.toBeNull();
        expect(parsed?.type).toBe(evType);
      }
    });
  });

  it("uses bound global timers without throwing Illegal invocation under strict receiver checks", async () => {
    const origSetTimeout = globalThis.setTimeout;
    const origClearTimeout = globalThis.clearTimeout;

    const strictSetTimeout = function (
      this: unknown,
      handler: (...args: unknown[]) => void,
      timeout?: number,
      ...args: unknown[]
    ): ReturnType<typeof setTimeout> {
      if (this !== globalThis) {
        throw new TypeError("Illegal invocation");
      }
      return origSetTimeout.call(globalThis, handler, timeout, ...args);
    };

    const strictClearTimeout = function (
      this: unknown,
      handle: ReturnType<typeof setTimeout> | number | undefined,
    ): void {
      if (this !== globalThis) {
        throw new TypeError("Illegal invocation");
      }
      origClearTimeout.call(globalThis, handle);
    };

    Reflect.set(globalThis, "setTimeout", strictSetTimeout);
    Reflect.set(globalThis, "clearTimeout", strictClearTimeout);

    try {
      const { client } = createTestClient();
      await client.connect(0);
      currentSocket?.open();

      // Unexpected close triggers reconnect timer scheduling (default setTimer).
      currentSocket?.close();
      await flushAsync();

      // Closing client clears pending reconnect timer (default clearTimer).
      client.close();
      expect(client.getStatus()).toBe("closed");
    } finally {
      Reflect.set(globalThis, "setTimeout", origSetTimeout);
      Reflect.set(globalThis, "clearTimeout", origClearTimeout);
    }
  });
});
