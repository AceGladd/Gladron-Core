import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as endpoints from "../api/endpoints";
import type { ChatMessage, ChatSession } from "../api/types";
import { CHAT_POLL_INTERVAL_MS, clearChatPolling, useChatsStore } from "./chats";

function makeMessage(
  id: string,
  role: "user" | "assistant" | "system",
  content: string,
): ChatMessage {
  return {
    id,
    role,
    content,
    provider: role === "assistant" ? "antigravity" : null,
    model: role === "assistant" ? "gemini-3.8-flash-high" : null,
    used_fallback: false,
    tokens_in: 10,
    tokens_out: 20,
    created_at: "2026-11-15T20:00:00Z",
  };
}

function makeSession(id: string, activeJob: boolean): ChatSession {
  return {
    id,
    title: "Main Thread",
    provider: null,
    model: null,
    created_at: "2026-11-15T19:55:00Z",
    updated_at: "2026-11-15T20:00:00Z",
    active_job: activeJob,
  };
}

describe("useChatsStore background polling & recovery", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clearChatPolling();
    useChatsStore.setState({ byProject: {} });
  });

  afterEach(() => {
    clearChatPolling();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("polls every 2.5s while sending and recovers seamlessly when POST disconnects with active_job=true", async () => {
    const userMsg = makeMessage("m-user", "user", "Build feature");
    const assistantMsg = makeMessage("m-asst", "assistant", "Done building feature");
    let backendActive = true;
    let backendMessages: ChatMessage[] = [userMsg];

    vi.spyOn(endpoints.chats, "send").mockRejectedValue(new Error("socket hang up"));
    vi.spyOn(endpoints.chats, "list").mockImplementation(() =>
      Promise.resolve([makeSession("c1", backendActive)]),
    );
    const msgsSpy = vi
      .spyOn(endpoints.chats, "messages")
      .mockImplementation(() => Promise.resolve([...backendMessages]));

    // Does NOT reject or show false error because backend reports active_job=true
    await useChatsStore.getState().send("p1", "c1", "Build feature", "agent");

    const duringBucket = useChatsStore.getState().byProject["p1"];
    expect(duringBucket?.sending).toBe(true);
    expect(duringBucket?.error).toBeNull();

    // Advance one 2.5s interval while still running
    await vi.advanceTimersByTimeAsync(CHAT_POLL_INTERVAL_MS);
    expect(msgsSpy).toHaveBeenCalled();
    expect(useChatsStore.getState().byProject["p1"]?.sending).toBe(true);

    // Backend finishes on second poll tick
    backendActive = false;
    backendMessages = [userMsg, assistantMsg];
    await vi.advanceTimersByTimeAsync(CHAT_POLL_INTERVAL_MS);

    const doneBucket = useChatsStore.getState().byProject["p1"];
    expect(doneBucket?.sending).toBe(false);
    expect(doneBucket?.error).toBeNull();
    expect(doneBucket?.messages["c1"]?.map((m) => m.id)).toEqual(["m-user", "m-asst"]);
  });

  it("resumes polling automatically on load when a session has active_job=true", async () => {
    const userMsg = makeMessage("m1", "user", "Resume task");
    const haltedMsg = makeMessage(
      "m2",
      "system",
      "[AUTOMATION HALTED — ERROR_CODE: LLM_QUOTA_EXHAUSTED] Out of quota",
    );
    let backendActive = true;
    let backendMessages: ChatMessage[] = [userMsg];

    vi.spyOn(endpoints.chats, "list").mockImplementation(() =>
      Promise.resolve([makeSession("c1", backendActive)]),
    );
    vi.spyOn(endpoints.chats, "messages").mockImplementation(() =>
      Promise.resolve([...backendMessages]),
    );

    await useChatsStore.getState().load("p1");

    expect(useChatsStore.getState().byProject["p1"]?.sending).toBe(true);

    backendActive = false;
    backendMessages = [userMsg, haltedMsg];
    await vi.advanceTimersByTimeAsync(CHAT_POLL_INTERVAL_MS);

    const bucket = useChatsStore.getState().byProject["p1"];
    expect(bucket?.sending).toBe(false);
    expect(bucket?.messages["c1"]?.map((m) => m.content)).toContain(haltedMsg.content);
  });

  it("cancelActive stops polling, calls cancel endpoint, and refreshes messages", async () => {
    const cancelledMsg = makeMessage(
      "m-cancel",
      "system",
      "[AUTOMATION HALTED — ERROR_CODE: TASK_CANCELLED] Execution paused or stopped by user.",
    );
    const cancelSpy = vi
      .spyOn(endpoints.chats, "cancel")
      .mockResolvedValue({ cancelled: 1 });
    vi.spyOn(endpoints.chats, "messages").mockResolvedValue([cancelledMsg]);

    useChatsStore.setState({
      byProject: {
        p1: {
          sessions: [makeSession("c1", true)],
          activeId: "c1",
          messages: { c1: [] },
          hasMore: { c1: false },
          sending: true,
          sendStartedAtByChatId: {},
          error: null,
        },
      },
    });

    await useChatsStore.getState().cancelActive("p1", "c1");

    expect(cancelSpy).toHaveBeenCalledWith("p1", "c1");
    const bucket = useChatsStore.getState().byProject["p1"];
    expect(bucket?.sending).toBe(false);
    expect(bucket?.messages["c1"]?.[0]?.content).toContain("TASK_CANCELLED");
  });

  it("retains persistent sendStartedAtByChatId from backend active_job_started_at across reloads", async () => {
    const startedIso = new Date(Date.now() - 42_000).toISOString();
    vi.spyOn(endpoints.chats, "list").mockResolvedValue([
      {
        ...makeSession("c1", true),
        active_job_started_at: startedIso,
      },
    ]);
    vi.spyOn(endpoints.chats, "messages").mockResolvedValue([]);

    await useChatsStore.getState().load("p1");

    const startedMs = useChatsStore.getState().byProject["p1"]?.sendStartedAtByChatId["c1"];
    expect(startedMs).toBe(Date.parse(startedIso));
  });
});
