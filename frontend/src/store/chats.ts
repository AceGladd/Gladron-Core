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
} from "../api/types";

const PAGE_LIMIT = 50;
let optimisticCounter = 0;

export interface ChatProjectState {
  sessions: ChatSession[];
  activeId: string | null;
  messages: Record<string, ChatMessage[]>;
  hasMore: Record<string, boolean>;
  sending: boolean;
  error: string | null;
}

export interface ChatsState {
  byProject: Record<string, ChatProjectState>;
  load: (pid: string) => Promise<void>;
  create: (pid: string, body?: CreateChatRequest) => Promise<ChatSession>;
  rename: (pid: string, chatId: string, title: string) => Promise<void>;
  remove: (pid: string, chatId: string) => Promise<DeleteChatResponse>;
  select: (pid: string, chatId: string) => Promise<void>;
  loadMore: (pid: string, chatId: string) => Promise<void>;
  send: (pid: string, chatId: string, text: string) => Promise<void>;
}

export function emptyChatProjectState(): ChatProjectState {
  return {
    sessions: [],
    activeId: null,
    messages: {},
    hasMore: {},
    sending: false,
    error: null,
  };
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

  return {
    byProject: {},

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

      updateBucket(pid, (previous) => ({
        ...previous,
        sessions,
        activeId,
        error: malformed ? "Invalid chat list response" : null,
      }));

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

    send: async (pid: string, chatId: string, text: string): Promise<void> => {
      const pending = optimisticMessage(text);
      updateBucket(pid, (previous) => ({
        ...previous,
        sending: true,
        messages: {
          ...previous.messages,
          [chatId]: [...(previous.messages[chatId] ?? []), pending],
        },
      }));

      try {
        const response = await chatsApi.send(pid, chatId, text);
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
            messages: { ...previous.messages, [chatId]: messages },
          };
        });
      } catch (err: unknown) {
        updateBucket(pid, (previous) => ({
          ...previous,
          sending: false,
          messages: {
            ...previous.messages,
            [chatId]: (previous.messages[chatId] ?? []).filter(
              (message) => message.id !== pending.id,
            ),
          },
        }));
        throw err;
      }
    },
  };
});

export const chatsStore = useChatsStore;
