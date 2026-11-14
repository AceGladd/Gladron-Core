/**
 * Project chat workspace: multi-chat tabs, virtualized history, grounded composer,
 * optimistic sends, and notices for missing model configuration.
 */

import {
  useEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type MouseEvent as ReactMouseEvent,
  type ReactElement,
  type UIEvent,
} from "react";

import type { ChatMessage } from "../../api/types";
import { logUiEvent } from "../../api/uiLogger";
import { useChatsStore } from "../../store/chats";
import { useVirtualList } from "../telemetry/useVirtualList";
import { SafeMarkdown } from "../SafeMarkdown";
import { Badge, Button } from "../ui/primitives";
import { Modal } from "../ui/primitives2";
import { playAgentDoneSound } from "./ChatPane";

export const MAX_MESSAGE_CHARS = 32_000;
export const VIRTUALIZE_AFTER = 80;
const MESSAGE_ESTIMATED_HEIGHT = 96;

export interface ChatWorkspaceProps {
  projectId: string;
  onOpenSettings?: ((tab?: "models") => void) | undefined;
  className?: string;
}

function formatTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function ChatWorkspace({
  projectId,
  onOpenSettings,
  className,
}: ChatWorkspaceProps): ReactElement {
  const bucket = useChatsStore((s) => s.byProject[projectId]);
  const load = useChatsStore((s) => s.load);
  const create = useChatsStore((s) => s.create);
  const rename = useChatsStore((s) => s.rename);
  const remove = useChatsStore((s) => s.remove);
  const select = useChatsStore((s) => s.select);
  const loadMore = useChatsStore((s) => s.loadMore);
  const send = useChatsStore((s) => s.send);

  const sessions = bucket?.sessions ?? [];
  const activeId = bucket?.activeId ?? null;
  const messages = activeId !== null ? (bucket?.messages[activeId] ?? []) : [];
  const hasMore = activeId !== null ? Boolean(bucket?.hasMore[activeId]) : false;
  const sending = bucket?.sending ?? false;

  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [pendingCloseId, setPendingCloseId] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [sendError, setSendError] = useState<string | null>(null);

  const listRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const stickToBottomRef = useRef(true);

  const virtual = useVirtualList({
    count: messages.length,
    itemHeight: MESSAGE_ESTIMATED_HEIGHT,
    overscan: 6,
    containerRef: listRef,
  });

  useEffect(() => {
    if (useChatsStore.getState().byProject[projectId]) {
      return;
    }
    void load(projectId).catch(() => undefined);
  }, [projectId, load]);

  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;
    textarea.style.height = "auto";
    const maxHeight =
      typeof window !== "undefined" ? Math.floor(window.innerHeight * 0.4) : 240;
    textarea.style.height = `${Math.min(textarea.scrollHeight, maxHeight)}px`;
  }, [draft]);

  useEffect(() => {
    const element = listRef.current;
    if (element && stickToBottomRef.current) {
      element.scrollTop = element.scrollHeight;
    }
  }, [messages.length, activeId]);

  const closeChat = async (chatId: string): Promise<void> => {
    setPendingCloseId(null);
    await remove(projectId, chatId).catch(() => undefined);
  };

  const requestClose = (chatId: string): void => {
    const current = useChatsStore.getState().byProject[projectId];
    const chatMessages = current?.messages[chatId] ?? [];
    if (chatMessages.length > 0) {
      setPendingCloseId(chatId);
      return;
    }
    void closeChat(chatId);
  };

  const handleNewChat = async (): Promise<void> => {
    await create(projectId).catch(() => undefined);
  };

  const cycleChat = (direction: number): void => {
    const current = useChatsStore.getState().byProject[projectId];
    if (!current || current.sessions.length === 0) return;
    const index = current.sessions.findIndex((session) => session.id === current.activeId);
    const base = index < 0 ? 0 : index;
    const next =
      (base + direction + current.sessions.length) % current.sessions.length;
    const session = current.sessions[next];
    if (session) {
      void select(projectId, session.id).catch(() => undefined);
    }
  };

  useEffect(() => {
    const handler = (event: globalThis.KeyboardEvent): void => {
      if (!event.ctrlKey) return;
      const key = event.key.toLowerCase();
      if (key === "t") {
        event.preventDefault();
        void handleNewChat();
      } else if (key === "w") {
        event.preventDefault();
        const current = useChatsStore.getState().byProject[projectId];
        if (current?.activeId) {
          requestClose(current.activeId);
        }
      } else if (event.key === "Tab") {
        event.preventDefault();
        cycleChat(event.shiftKey ? -1 : 1);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
    // Handlers use the live store state; only the project identity is reactive here.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  const startRename = (chatId: string, title: string): void => {
    setRenamingId(chatId);
    setRenameValue(title);
  };

  const commitRename = async (): Promise<void> => {
    if (!renamingId) return;
    const title = renameValue.trim();
    const chatId = renamingId;
    setRenamingId(null);
    if (title && title !== sessions.find((session) => session.id === chatId)?.title) {
      await rename(projectId, chatId, title).catch(() => undefined);
    }
  };

  const handleScroll = (event: UIEvent<HTMLDivElement>): void => {
    virtual.onScroll(event);
    const element = event.currentTarget;
    stickToBottomRef.current =
      element.scrollHeight - element.scrollTop - element.clientHeight < 48;
  };

  const handleSend = async (): Promise<void> => {
    if (activeId === null || sending) return;
    const text = draft.trim();
    if (!text) return;
    setSendError(null);
    stickToBottomRef.current = true;
    logUiEvent({
      category: "chat.send",
      level: "INFO",
      component: "ChatWorkspace",
      message: "Sending chat message",
    });
    try {
      await send(projectId, activeId, text);
      setDraft("");
      playAgentDoneSound();
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to send message";
      setSendError(msg);
      logUiEvent({
        category: "chat.error",
        level: "ERROR",
        component: "ChatWorkspace",
        message: msg,
      });
    }
  };

  const handleComposerKeyDown = (
    event: ReactKeyboardEvent<HTMLTextAreaElement>,
  ): void => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void handleSend();
    }
  };

  const handleTabKeyDown = (
    event: ReactKeyboardEvent<HTMLButtonElement>,
    chatId: string,
    title: string,
  ): void => {
    if (event.key === "F2") {
      event.preventDefault();
      startRename(chatId, title);
    }
  };

  const handleAuxClick = (
    event: ReactMouseEvent<HTMLButtonElement>,
    chatId: string,
  ): void => {
    if (event.button === 1) {
      event.preventDefault();
      requestClose(chatId);
    }
  };

  const renderedMessages =
    messages.length > VIRTUALIZE_AFTER
      ? messages.slice(virtual.startIndex, virtual.endIndex)
      : messages;

  return (
    <div
      data-testid="chat-workspace"
      className={`flex min-h-0 flex-col bg-background text-foreground ${className ?? ""}`.trim()}
    >
      <div className="flex min-w-0 items-center gap-1 overflow-x-auto border-b border-border pb-1">
        <div role="tablist" aria-label="Chats" className="flex min-w-0 items-center gap-1">
          {sessions.map((session) => {
            const active = session.id === activeId;
            return (
              <div key={session.id} className="flex shrink-0 items-center">
                {renamingId === session.id ? (
                  <input
                    aria-label="Rename chat"
                    value={renameValue}
                    onChange={(event) => setRenameValue(event.target.value)}
                    onBlur={() => void commitRename()}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        void commitRename();
                      } else if (event.key === "Escape") {
                        setRenamingId(null);
                      }
                    }}
                    className="w-36 rounded border border-primary bg-background px-2 py-1 text-xs text-foreground focus:outline-none"
                  />
                ) : (
                  <button
                    type="button"
                    role="tab"
                    aria-selected={active}
                    aria-label={session.title}
                    onClick={() => void select(projectId, session.id).catch(() => undefined)}
                    onDoubleClick={() => startRename(session.id, session.title)}
                    onAuxClick={(event) => handleAuxClick(event, session.id)}
                    onKeyDown={(event) =>
                      handleTabKeyDown(event, session.id, session.title)
                    }
                    className={`max-w-[180px] truncate rounded-t border border-b-0 px-2 py-1 text-xs transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                      active
                        ? "border-border bg-card font-medium text-foreground"
                        : "border-transparent text-muted hover:bg-muted-bg hover:text-foreground"
                    }`}
                  >
                    {session.title}
                  </button>
                )}
                <button
                  type="button"
                  aria-label={`Close ${session.title}`}
                  onClick={() => requestClose(session.id)}
                  className="-ml-1 mr-1 rounded px-1 text-[10px] text-muted hover:bg-muted-bg hover:text-danger focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                >
                  ×
                </button>
              </div>
            );
          })}
        </div>
        <button
          type="button"
          aria-label="New chat"
          onClick={() => void handleNewChat()}
          className="ml-1 flex h-6 w-6 shrink-0 items-center justify-center rounded border border-border text-xs text-muted hover:bg-muted-bg hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          +
        </button>
      </div>

      <div
        ref={listRef}
        data-testid="chat-messages"
        onScroll={handleScroll}
        className="min-h-0 flex-1 overflow-y-auto p-2"
      >
        {hasMore && activeId !== null && (
          <div className="pb-2 text-center">
            <Button
              size="sm"
              variant="secondary"
              onClick={() => void loadMore(projectId, activeId).catch(() => undefined)}
            >
              Load earlier
            </Button>
          </div>
        )}

        {messages.length === 0 ? (
          <p className="p-4 text-center text-xs text-muted">
            No messages yet. Ask anything about this project.
          </p>
        ) : messages.length > VIRTUALIZE_AFTER ? (
          <div style={{ height: `${virtual.totalHeight}px`, position: "relative" }}>
            <div style={{ transform: `translateY(${virtual.offsetTop}px)` }}>
              {renderedMessages.map((message) => (
                <MessageRow
                  key={message.id}
                  message={message}
                  onOpenSettings={onOpenSettings}
                />
              ))}
            </div>
          </div>
        ) : (
          renderedMessages.map((message) => (
            <MessageRow
              key={message.id}
              message={message}
              onOpenSettings={onOpenSettings}
            />
          ))
        )}
      </div>

      <div className="border-t border-border p-2">
        {sendError && (
          <p role="alert" className="pb-1 text-xs text-danger">
            {sendError}
          </p>
        )}
        <div className="flex items-end gap-2">
          <textarea
            ref={textareaRef}
            aria-label="Message"
            rows={1}
            maxLength={MAX_MESSAGE_CHARS}
            value={draft}
            disabled={sending || activeId === null}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={handleComposerKeyDown}
            placeholder="Ask the project assistant… (Enter to send, Shift+Enter for newline)"
            className="min-h-[32px] min-w-0 flex-1 resize-none rounded border border-border bg-background px-2 py-1.5 text-xs text-foreground placeholder-muted focus:outline-none focus:ring-1 focus:ring-primary disabled:opacity-60"
          />
          <Button
            size="sm"
            variant="primary"
            disabled={sending || activeId === null || !draft.trim()}
            onClick={() => void handleSend()}
          >
            Send
          </Button>
        </div>
        <div className="mt-1 flex justify-end text-[10px] text-muted">
          <span data-testid="char-counter" className={draft.length > MAX_MESSAGE_CHARS ? "text-danger" : ""}>
            {draft.length} / {MAX_MESSAGE_CHARS}
          </span>
        </div>
      </div>

      <Modal
        open={pendingCloseId !== null}
        title="Close chat"
        onClose={() => setPendingCloseId(null)}
        footer={
          <div className="flex justify-end gap-2">
            <Button variant="secondary" onClick={() => setPendingCloseId(null)}>
              Cancel
            </Button>
            <Button
              variant="danger"
              onClick={() => {
                if (pendingCloseId) {
                  void closeChat(pendingCloseId);
                }
              }}
            >
              Close chat
            </Button>
          </div>
        }
      >
        <p className="text-xs text-foreground">
          This chat has messages. Closing it deletes the conversation permanently.
        </p>
      </Modal>
    </div>
  );
}

function MessageRow({
  message,
  onOpenSettings,
}: {
  message: ChatMessage;
  onOpenSettings?: ((tab?: "models") => void) | undefined;
}): ReactElement {
  if (message.role === "system") {
    return (
      <div
        data-testid={`chat-message-${message.id}`}
        role="note"
        className="mb-2 rounded border border-warning bg-raised p-2 text-xs"
      >
        <div className="mb-1 flex items-center gap-2 text-[10px] uppercase tracking-wider text-warning">
          <span>System notice</span>
          <time>{formatTime(message.created_at)}</time>
        </div>
        <SafeMarkdown source={message.content} />
        <button
          type="button"
          onClick={() => onOpenSettings?.("models")}
          className="mt-1 text-xs font-medium text-primary hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          Open Settings → Models
        </button>
      </div>
    );
  }

  const isUser = message.role === "user";
  return (
    <div
      data-testid={`chat-message-${message.id}`}
      className={`mb-2 rounded-lg border p-2 ${isUser ? "border-border bg-muted-bg" : "border-border bg-card"}`}
    >
      <div className="mb-1 flex flex-wrap items-center gap-2 text-[10px] text-muted">
        <span className="font-semibold uppercase tracking-wider text-foreground">
          {message.role}
        </span>
        <time>{formatTime(message.created_at)}</time>
        {message.model && <Badge tone="neutral">{message.model}</Badge>}
        {message.used_fallback && <Badge tone="warning">Quota fallback</Badge>}
      </div>
      <div className="max-w-none text-xs text-foreground">
        <SafeMarkdown source={message.content} />
      </div>
    </div>
  );
}
