/**
 * Zustand store for project-scoped chat sessions, message pages, and optimistic sends.
 */

import { create } from "zustand";

import { chats as chatsApi } from "../api/endpoints";
import type {
  ChatMessage,
  ChatSession,
  CreateChatRequest,
  DeleteChatResponse,
  TaskLoopSummary,
  TaskStageEvent,
} from "../api/types";

const PAGE_LIMIT = 50;
export const CHAT_POLL_INTERVAL_MS = 2_500;
let optimisticCounter = 0;

export interface ChatProjectState {
  sessions: ChatSession[];
  activeId: string | null;
  messages: Record<string, ChatMessage[]>;
  hasMore: Record<string, boolean>;
  sending: boolean;
  sendStartedAtByChatId: Record<string, number>;
  error: string | null;
}

export interface ChatsState {
  byProject: Record<string, ChatProjectState>;
  taskStageByProject: Record<string, TaskStageEvent | null>;
  verificationByMessageId: Record<string, TaskLoopSummary>;
  setTaskStage: (pid: string, stage: TaskStageEvent | null) => void;
  load: (pid: string) => Promise<void>;
  create: (pid: string, body?: CreateChatRequest) => Promise<ChatSession>;
  rename: (pid: string, chatId: string, title: string) => Promise<void>;
  remove: (pid: string, chatId: string) => Promise<DeleteChatResponse>;
  select: (pid: string, chatId: string) => Promise<void>;
  loadMore: (pid: string, chatId: string) => Promise<void>;
  send: (
    pid: string,
    chatId: string,
    text: string,
    mode?: "agent" | "ask",
    askModel?: { provider: string; model: string },
  ) => Promise<void>;
  cancelActive: (pid: string, chatId?: string) => Promise<void>;
}

const activePollTimers = new Map<string, ReturnType<typeof setInterval>>();
const inFlightPollKeys = new Set<string>();

function pollKey(pid: string, chatId: string): string {
  return `${pid}::${chatId}`;
}

export function stopChatPolling(pid: string, chatId: string): void {
  const key = pollKey(pid, chatId);
  const timer = activePollTimers.get(key);
  if (timer !== undefined) {
    clearInterval(timer);
    activePollTimers.delete(key);
  }
  inFlightPollKeys.delete(key);
}

export function clearChatPolling(): void {
  for (const timer of activePollTimers.values()) {
    clearInterval(timer);
  }
  activePollTimers.clear();
  inFlightPollKeys.clear();
}

export function emptyChatProjectState(): ChatProjectState {
  return {
    sessions: [],
    activeId: null,
    messages: {},
    hasMore: {},
    sending: false,
    sendStartedAtByChatId: {},
    error: null,
  };
}

function resolveStartedAtMs(iso: string | null | undefined): number {
  if (iso) {
    const parsed = Date.parse(iso);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return Date.now();
}

function omitChatTimestamp(
  map: Record<string, number>,
  chatId: string,
): Record<string, number> {
  if (!(chatId in map)) {
    return map;
  }
  const next = { ...map };
  delete next[chatId];
  return next;
}

function optimisticMessage(text: string): ChatMessage {
  optimisticCounter += 1;
  return {
    id: `optimistic-${optimisticCounter}`,
    role: "user",
    content: text,
    provider: null,
    model: null,
    used_fallback: false,
    tokens_in: 0,
    tokens_out: 0,
    created_at: new Date().toISOString(),
  };
}

export const useChatsStore = create<ChatsState>((set, get) => {
  const bucket = (pid: string): ChatProjectState =>
    get().byProject[pid] ?? emptyChatProjectState();

  const updateBucket = (
    pid: string,
    updater: (current: ChatProjectState) => ChatProjectState,
  ): void => {
    set((state) => ({
      byProject: {
        ...state.byProject,
        [pid]: updater(state.byProject[pid] ?? emptyChatProjectState()),
      },
    }));
  };

  const startJobPolling = (
    pid: string,
    chatId: string,
    priorIds: Set<string>,
    pendingId?: string,
  ): void => {
    const key = pollKey(pid, chatId);
    if (activePollTimers.has(key)) {
      return;
    }

    const pollTick = async (): Promise<void> => {
      if (inFlightPollKeys.has(key)) {
        return;
      }
      inFlightPollKeys.add(key);
      try {
        const [latestMessages, latestSessions] = await Promise.all([
          chatsApi.messages(pid, chatId, { limit: PAGE_LIMIT }).catch(() => null),
          typeof chatsApi.list === "function"
            ? chatsApi.list(pid).catch(() => null)
            : Promise.resolve(null),
        ]);

        const sessionsArr = Array.isArray(latestSessions)
          ? latestSessions
          : null;
        const targetSession = sessionsArr?.find((s) => s.id === chatId);
        const stillRunning = targetSession?.active_job === true;
        const finishedOnBackend = targetSession?.active_job === false;

        let newReplyArrived = false;
        if (Array.isArray(latestMessages)) {
          const newItems = latestMessages.filter((message) => !priorIds.has(message.id));
          newReplyArrived = newItems.some((message) => message.role !== "user");
          updateBucket(pid, (previous) => {
            const currentMsgs = previous.messages[chatId] ?? [];
            const pendingItem = pendingId
              ? currentMsgs.find((m) => m.id === pendingId)
              : undefined;
            const hasUserInLatest = pendingItem
              ? latestMessages.some(
                  (m) => m.role === "user" && m.content === pendingItem.content,
                )
              : true;
            const merged =
              pendingItem && !hasUserInLatest
                ? [...latestMessages, pendingItem]
                : latestMessages;
            return {
              ...previous,
              sessions: sessionsArr ?? previous.sessions,
              sendStartedAtByChatId: stillRunning
                ? {
                    ...previous.sendStartedAtByChatId,
                    [chatId]:
                      previous.sendStartedAtByChatId[chatId] ??
                      resolveStartedAtMs(targetSession?.active_job_started_at),
                  }
                : previous.sendStartedAtByChatId,
              messages: { ...previous.messages, [chatId]: merged },
              hasMore: {
                ...previous.hasMore,
                [chatId]: latestMessages.length >= PAGE_LIMIT,
              },
            };
          });
        } else if (sessionsArr !== null) {
          updateBucket(pid, (previous) => ({
            ...previous,
            sessions: sessionsArr,
          }));
        }

        if (!stillRunning && (finishedOnBackend || newReplyArrived)) {
          stopChatPolling(pid, chatId);
          updateBucket(pid, (previous) => ({
            ...previous,
            sending: false,
            sendStartedAtByChatId: omitChatTimestamp(
              previous.sendStartedAtByChatId,
              chatId,
            ),
            error: null,
          }));
        }
      } finally {
        inFlightPollKeys.delete(key);
      }
    };

    const timer = setInterval(() => {
      void pollTick();
    }, CHAT_POLL_INTERVAL_MS);
    activePollTimers.set(key, timer);
  };

const VERIFICATION_STORAGE_KEY = "gladron.chat.verifications.v1";
const MAX_PERSISTED_VERIFICATIONS = 60;

function loadPersistedVerifications(): Record<string, TaskLoopSummary> {
  if (typeof window === "undefined" || !window.localStorage) {
    return {};
  }
  try {
    const raw = window.localStorage.getItem(VERIFICATION_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      return {};
    }
    return parsed as Record<string, TaskLoopSummary>;
  } catch {
    return {};
  }
}

function savePersistedVerifications(map: Record<string, TaskLoopSummary>): void {
  if (typeof window === "undefined" || !window.localStorage) {
    return;
  }
  try {
    const entries = Object.entries(map);
    const trimmed =
      entries.length > MAX_PERSISTED_VERIFICATIONS
        ? Object.fromEntries(entries.slice(-MAX_PERSISTED_VERIFICATIONS))
        : map;
    window.localStorage.setItem(VERIFICATION_STORAGE_KEY, JSON.stringify(trimmed));
  } catch {
    // Ignore storage quota or private-mode errors
  }
}

  return {
    byProject: {},
    taskStageByProject: {},
    verificationByMessageId: loadPersistedVerifications(),
    setTaskStage: (pid: string, stage: TaskStageEvent | null) => {
      set((state) => ({
        taskStageByProject: {
          ...state.taskStageByProject,
          [pid]: stage,
        },
      }));
    },

    load: async (pid: string): Promise<void> => {
      let response: unknown;
      try {
        response = await chatsApi.list(pid);
      } catch (err: unknown) {
        updateBucket(pid, (previous) => ({
          ...previous,
          sessions: [],
          activeId: null,
          error: err instanceof Error ? err.message : "Failed to load chats",
        }));
        return;
      }

      const malformed = !Array.isArray(response);
      const sessions = Array.isArray(response) ? (response as ChatSession[]) : [];
      const current = bucket(pid);
      const preserved =
        current.activeId !== null &&
        sessions.some((session) => session.id === current.activeId);
      const activeId = preserved ? current.activeId : (sessions[0]?.id ?? null);
      const activeJobSessions = sessions.filter((session) => session.active_job === true);

      updateBucket(pid, (previous) => {
        const nextStartedAt: Record<string, number> = {};
        for (const activeSession of activeJobSessions) {
          nextStartedAt[activeSession.id] =
            previous.sendStartedAtByChatId[activeSession.id] ??
            resolveStartedAtMs(activeSession.active_job_started_at);
        }
        return {
          ...previous,
          sessions,
          activeId,
          sending: activeJobSessions.length > 0,
          sendStartedAtByChatId: nextStartedAt,
          error: malformed ? "Invalid chat list response" : null,
        };
      });

      for (const activeSession of activeJobSessions) {
        const knownIds = new Set(
          (bucket(pid).messages[activeSession.id] ?? []).map((message) => message.id),
        );
        startJobPolling(pid, activeSession.id, knownIds);
      }

      if (activeId !== null) {
        await get().select(pid, activeId);
      }
    },

    create: async (
      pid: string,
      body?: CreateChatRequest,
    ): Promise<ChatSession> => {
      const session = await chatsApi.create(pid, body);
      updateBucket(pid, (previous) => ({
        ...previous,
        sessions: [...previous.sessions, session],
        activeId: session.id,
        messages: { ...previous.messages, [session.id]: [] },
        hasMore: { ...previous.hasMore, [session.id]: false },
      }));
      return session;
    },

    rename: async (pid: string, chatId: string, title: string): Promise<void> => {
      const updated = await chatsApi.rename(pid, chatId, title);
      updateBucket(pid, (previous) => ({
        ...previous,
        sessions: previous.sessions.map((session) =>
          session.id === chatId ? updated : session,
        ),
      }));
    },

    remove: async (pid: string, chatId: string): Promise<DeleteChatResponse> => {
      stopChatPolling(pid, chatId);
      const result = await chatsApi.remove(pid, chatId);
      updateBucket(pid, (previous) => {
        const sessions = previous.sessions.filter(
          (session) => session.id !== chatId,
        );
        const messages = { ...previous.messages };
        const hasMore = { ...previous.hasMore };
        delete messages[chatId];
        delete hasMore[chatId];
        const activeId =
          previous.activeId === chatId
            ? (sessions[0]?.id ?? null)
            : previous.activeId;
        return { ...previous, sessions, messages, hasMore, activeId };
      });

      const deletedMsgIds = new Set(
        (bucket(pid).messages[chatId] ?? []).map((m) => m.id),
      );
      if (deletedMsgIds.size > 0) {
        set((state) => {
          const nextMap: Record<string, TaskLoopSummary> = {};
          let changed = false;
          for (const [mid, summary] of Object.entries(state.verificationByMessageId)) {
            if (deletedMsgIds.has(mid)) {
              changed = true;
            } else {
              nextMap[mid] = summary;
            }
          }
          if (!changed) return {};
          savePersistedVerifications(nextMap);
          return { verificationByMessageId: nextMap };
        });
      }

      if (bucket(pid).sessions.length === 0) {
        await get().load(pid);
      }
      return result;
    },

    select: async (pid: string, chatId: string): Promise<void> => {
      updateBucket(pid, (previous) => ({ ...previous, activeId: chatId }));
      const current = bucket(pid);
      if (current.messages[chatId] !== undefined) {
        return;
      }
      const page = await chatsApi.messages(pid, chatId, { limit: PAGE_LIMIT });
      updateBucket(pid, (previous) => ({
        ...previous,
        messages: { ...previous.messages, [chatId]: page },
        hasMore: { ...previous.hasMore, [chatId]: page.length >= PAGE_LIMIT },
      }));
    },

    loadMore: async (pid: string, chatId: string): Promise<void> => {
      const current = bucket(pid);
      const existing = current.messages[chatId] ?? [];
      if (!current.hasMore[chatId] || existing.length === 0) {
        return;
      }
      const oldest = existing[0];
      if (!oldest) {
        return;
      }
      const older = await chatsApi.messages(pid, chatId, {
        before: oldest.id,
        limit: PAGE_LIMIT,
      });
      updateBucket(pid, (previous) => ({
        ...previous,
        messages: {
          ...previous.messages,
          [chatId]: [...older, ...(previous.messages[chatId] ?? [])],
        },
        hasMore: {
          ...previous.hasMore,
          [chatId]: older.length >= PAGE_LIMIT,
        },
      }));
    },

    send: async (
      pid: string,
      chatId: string,
      text: string,
      mode: "agent" | "ask" = "agent",
      askModel?: { provider: string; model: string },
    ): Promise<void> => {
      const pending = optimisticMessage(text);
      const priorMessages = bucket(pid).messages[chatId] ?? [];
      const priorIds = new Set(priorMessages.map((message) => message.id));
      const priorCount = priorMessages.length;

      updateBucket(pid, (previous) => ({
        ...previous,
        sending: true,
        sendStartedAtByChatId: {
          ...previous.sendStartedAtByChatId,
          [chatId]: Date.now(),
        },
        error: null,
        messages: {
          ...previous.messages,
          [chatId]: [...(previous.messages[chatId] ?? []), pending],
        },
      }));

      startJobPolling(pid, chatId, priorIds, pending.id);

      try {
        const response = askModel
          ? await chatsApi.send(pid, chatId, text, mode, askModel)
          : await chatsApi.send(pid, chatId, text, mode);
        stopChatPolling(pid, chatId);
        if (response.verification && response.assistant_message) {
          const assistantId = response.assistant_message.id;
          const verif = response.verification;
          set((state) => {
            const nextMap = {
              ...state.verificationByMessageId,
              [assistantId]: verif,
            };
            savePersistedVerifications(nextMap);
            return {
              verificationByMessageId: nextMap,
              taskStageByProject: {
                ...state.taskStageByProject,
                [pid]: null,
              },
            };
          });
        } else {
          set((state) => ({
            taskStageByProject: {
              ...state.taskStageByProject,
              [pid]: null,
            },
          }));
        }
        updateBucket(pid, (previous) => {
          const messages = (previous.messages[chatId] ?? []).map((message) =>
            message.id === pending.id ? response.user_message : message,
          );
          if (response.assistant_message) {
            messages.push(response.assistant_message);
          }
          if (response.system_message) {
            messages.push(response.system_message);
          }
          return {
            ...previous,
            sending: false,
            sendStartedAtByChatId: omitChatTimestamp(
              previous.sendStartedAtByChatId,
              chatId,
            ),
            error: null,
            sessions: previous.sessions.map((s) =>
              s.id === chatId ? { ...s, active_job: false } : s,
            ),
            messages: { ...previous.messages, [chatId]: messages },
          };
        });
      } catch (err: unknown) {
        const errMsg = err instanceof Error ? err.message : "Failed to send message";
        let persistedUserOnly = false;
        try {
          const [latest, sessionsResp] = await Promise.all([
            chatsApi.messages(pid, chatId, { limit: PAGE_LIMIT }),
            typeof chatsApi.list === "function"
              ? chatsApi.list(pid).catch(() => null)
              : Promise.resolve(null),
          ]);
          const sessionsArr = Array.isArray(sessionsResp)
            ? sessionsResp
            : null;
          const targetSession = sessionsArr?.find((s) => s.id === chatId);
          const newItems = latest.filter((message) => !priorIds.has(message.id));
          const hasUserMsg = newItems.some(
            (message) => message.role === "user" && message.content === text,
          );
          const hasReply = newItems.some((message) => message.role !== "user");
          if (latest.length > priorCount && hasUserMsg && hasReply) {
            stopChatPolling(pid, chatId);
            updateBucket(pid, (previous) => ({
              ...previous,
              sending: false,
              sendStartedAtByChatId: omitChatTimestamp(
                previous.sendStartedAtByChatId,
                chatId,
              ),
              error: null,
              sessions: sessionsArr ?? previous.sessions,
              messages: { ...previous.messages, [chatId]: latest },
              hasMore: {
                ...previous.hasMore,
                [chatId]: latest.length >= PAGE_LIMIT,
              },
            }));
            return;
          }
          if (targetSession?.active_job === true) {
            updateBucket(pid, (previous) => ({
              ...previous,
              sending: true,
              sendStartedAtByChatId: {
                ...previous.sendStartedAtByChatId,
                [chatId]:
                  previous.sendStartedAtByChatId[chatId] ??
                  resolveStartedAtMs(targetSession.active_job_started_at),
              },
              error: null,
              sessions: sessionsArr ?? previous.sessions,
              messages: {
                ...previous.messages,
                [chatId]: hasUserMsg ? latest : [...latest, pending],
              },
            }));
            startJobPolling(pid, chatId, priorIds, hasUserMsg ? undefined : pending.id);
            return;
          }
          if (latest.length > priorCount && hasUserMsg) {
            persistedUserOnly = true;
            stopChatPolling(pid, chatId);
            updateBucket(pid, (previous) => ({
              ...previous,
              sending: false,
              sendStartedAtByChatId: omitChatTimestamp(
                previous.sendStartedAtByChatId,
                chatId,
              ),
              error: errMsg,
              messages: { ...previous.messages, [chatId]: latest },
            }));
          }
        } catch {
          // Reload request itself failed; handle fallback state cleanly below.
        }

        stopChatPolling(pid, chatId);
        if (!persistedUserOnly) {
          updateBucket(pid, (previous) => ({
            ...previous,
            sending: false,
            sendStartedAtByChatId: omitChatTimestamp(
              previous.sendStartedAtByChatId,
              chatId,
            ),
            error: errMsg,
            messages: {
              ...previous.messages,
              [chatId]: (previous.messages[chatId] ?? []).filter(
                (message) => message.id !== pending.id,
              ),
            },
          }));
        }
        throw err;
      }
    },

    cancelActive: async (pid: string, chatId?: string): Promise<void> => {
      const targetId = chatId ?? bucket(pid).activeId;
      if (!targetId) {
        return;
      }
      stopChatPolling(pid, targetId);
      try {
        if (typeof chatsApi.cancel === "function") {
          await chatsApi.cancel(pid, targetId);
        }
      } finally {
        const latest = await chatsApi
          .messages(pid, targetId, { limit: PAGE_LIMIT })
          .catch(() => null);
        updateBucket(pid, (previous) => ({
          ...previous,
          sending: false,
          sendStartedAtByChatId: omitChatTimestamp(
            previous.sendStartedAtByChatId,
            targetId,
          ),
          sessions: previous.sessions.map((s) =>
            s.id === targetId ? { ...s, active_job: false } : s,
          ),
          messages: Array.isArray(latest)
            ? { ...previous.messages, [targetId]: latest }
            : previous.messages,
        }));
      }
    },
  };
});

export const chatsStore = useChatsStore;
