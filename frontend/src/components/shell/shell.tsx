/**
 * Antigravity 2.0-style desktop workbench shell:
 * minimal top titlebar with sidebar toggle & window controls,
 * project-tree sidebar with status dots & nested chats, and flush rounded workspace.
 */

import {
  useEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactElement,
  type ReactNode,
} from "react";

import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Folder,
  FolderOpen,
  MessageSquare,
  PanelLeft,
  PanelLeftClose,
  Pause,
  Pencil,
  Plus,
  Settings as SettingsIcon,
  Sparkles,
  Square,
  Trash2,
  X,
} from "lucide-react";

import { control as controlApi } from "../../api/endpoints";
import { logUiEvent } from "../../api/uiLogger";
import { useChatsStore } from "../../store/chats";
import { isSelfUpdateProject, useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import { ProjectHub } from "../project/ProjectHub";
import { GladronLogo } from "../ui/BrandIcon";
import { Button } from "../ui/primitives";
import { Modal } from "../ui/primitives2";

const TOP_BAR_HEIGHT = 38;
const SIDEBAR_DEFAULT_WIDTH = 264;
const SIDEBAR_MIN_WIDTH = 200;
const SIDEBAR_MAX_WIDTH = 420;
const PANEL_DEFAULT_HEIGHT = 200;
const PANEL_MIN_HEIGHT = 120;
const PANEL_MAX_RATIO = 0.6;
const RESIZE_STEP = 20;

export type ShellSettingsTab = "providers" | "models" | "workers";
export type WorkspaceView = "prompt_studio" | "chat" | "automations" | "self_update";
export type ProjectStatusDotTone = "working" | "attention" | "idle";

const WORKING_RUN_STATES = new Set([
  "INCEPTION",
  "PREPARING",
  "DISPATCHED",
  "WORKING",
  "VERIFYING",
  "DIAGNOSING",
  "RUNNING",
  "FIXING",
  "FINAL_REGRESSION",
]);

const ATTENTION_RUN_STATES = new Set([
  "PAUSED",
  "AWAITING_DECISION",
  "AWAITING_APPROVAL",
  "ABORTED",
]);

export function getChatActivityState(
  chatBucket:
    | {
        sending?: boolean;
        error?: string | null;
        activeId?: string | null;
        sessions?: Array<{ id: string; active_job?: boolean }>;
        messages?: Record<string, Array<{ role: string; content: string }>>;
      }
    | undefined,
): { active: boolean; halted: boolean } {
  const active = Boolean(
    chatBucket?.sending || chatBucket?.sessions?.some((s) => s.active_job === true),
  );
  if (active) {
    return { active: true, halted: false };
  }
  const activeId = chatBucket?.activeId ?? chatBucket?.sessions?.[0]?.id ?? null;
  const msgs = activeId ? (chatBucket?.messages?.[activeId] ?? []) : [];
  let lastNonUser: { role: string; content: string } | undefined;
  for (let i = msgs.length - 1; i >= 0; i -= 1) {
    if (msgs[i]?.role !== "user") {
      lastNonUser = msgs[i];
      break;
    }
  }
  const halted = Boolean(
    chatBucket?.error ||
      (lastNonUser?.role === "system" &&
        lastNonUser.content.includes("[AUTOMATION HALTED")),
  );
  return { active: false, halted };
}

export function getProjectStatusDotTone(
  runState: string | undefined,
  onboardingStatus?: string,
  chatActive?: boolean,
  chatHalted?: boolean,
): ProjectStatusDotTone {
  const normalized = (runState ?? "IDLE").toUpperCase();
  if (chatActive || WORKING_RUN_STATES.has(normalized)) {
    return "working";
  }
  if (
    chatHalted ||
    ATTENTION_RUN_STATES.has(normalized) ||
    normalized.startsWith("HALTED_") ||
    normalized.startsWith("BLOCKED_") ||
    onboardingStatus === "pending_approval"
  ) {
    return "attention";
  }
  return "idle";
}

// ============================================================================
// Layout Component
// ============================================================================

export interface LayoutProps {
  sidebar: ReactNode;
  topBar: ReactNode;
  children: ReactNode;
  panel?: ReactNode | undefined;
  panelOpen?: boolean | undefined;
  onTogglePanel?: (() => void) | undefined;
  bottomBar?: ReactNode | undefined;
  sidebarCollapsed?: boolean | undefined;
}

export function Layout({
  sidebar,
  topBar,
  children,
  panel,
  panelOpen,
  onTogglePanel,
  bottomBar,
  sidebarCollapsed = false,
}: LayoutProps): ReactElement {
  const [sidebarWidth, setSidebarWidth] = useState<number>(SIDEBAR_DEFAULT_WIDTH);
  const [panelHeight, setPanelHeight] = useState<number>(PANEL_DEFAULT_HEIGHT);
  const [panelMaxHeight, setPanelMaxHeight] = useState<number>(360);
  const [panelCollapsed, setPanelCollapsed] = useState<boolean>(false);

  const isPanelVisible = panelOpen !== undefined ? panelOpen : !panelCollapsed;

  const workbenchRef = useRef<HTMLDivElement | null>(null);
  const sidebarDragRef = useRef<{ startX: number; startWidth: number } | null>(null);
  const panelDragRef = useRef<{ startY: number; startHeight: number } | null>(null);

  useEffect(() => {
    const measure = (): void => {
      const measured = workbenchRef.current?.clientHeight ?? 0;
      if (measured > 0) {
        setPanelMaxHeight(
          Math.max(PANEL_MIN_HEIGHT, Math.floor(measured * PANEL_MAX_RATIO)),
        );
      }
    };
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, []);

  useEffect(() => {
    if (!panel && panelOpen === undefined) {
      return;
    }
    const onKeyDown = (event: globalThis.KeyboardEvent): void => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "j") {
        event.preventDefault();
        if (onTogglePanel) {
          onTogglePanel();
        } else {
          setPanelCollapsed((previous) => !previous);
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [panel, panelOpen, onTogglePanel]);

  const handleSidebarPointerDown = (event: ReactPointerEvent<HTMLDivElement>): void => {
    sidebarDragRef.current = { startX: event.clientX, startWidth: sidebarWidth };
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const handleSidebarPointerMove = (event: ReactPointerEvent<HTMLDivElement>): void => {
    const drag = sidebarDragRef.current;
    if (!drag) return;
    const next = drag.startWidth + (event.clientX - drag.startX);
    setSidebarWidth(
      Math.max(SIDEBAR_MIN_WIDTH, Math.min(SIDEBAR_MAX_WIDTH, next)),
    );
  };

  const endSidebarDrag = (event: ReactPointerEvent<HTMLDivElement>): void => {
    sidebarDragRef.current = null;
    try {
      event.currentTarget.releasePointerCapture(event.pointerId);
    } catch {
      // Pointer capture may already be released by the browser.
    }
  };

  const handleSidebarKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>): void => {
    if (event.key === "ArrowRight") {
      event.preventDefault();
      setSidebarWidth((previous) =>
        Math.min(SIDEBAR_MAX_WIDTH, previous + RESIZE_STEP),
      );
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      setSidebarWidth((previous) =>
        Math.max(SIDEBAR_MIN_WIDTH, previous - RESIZE_STEP),
      );
    }
  };

  const handlePanelPointerDown = (event: ReactPointerEvent<HTMLDivElement>): void => {
    panelDragRef.current = { startY: event.clientY, startHeight: panelHeight };
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const handlePanelPointerMove = (event: ReactPointerEvent<HTMLDivElement>): void => {
    const drag = panelDragRef.current;
    if (!drag) return;
    const next = drag.startHeight + (drag.startY - event.clientY);
    setPanelHeight(
      Math.max(PANEL_MIN_HEIGHT, Math.min(panelMaxHeight, next)),
    );
  };

  const endPanelDrag = (event: ReactPointerEvent<HTMLDivElement>): void => {
    panelDragRef.current = null;
    try {
      event.currentTarget.releasePointerCapture(event.pointerId);
    } catch {
      // Pointer capture may already be released by the browser.
    }
  };

  const handlePanelKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>): void => {
    if (event.key === "ArrowUp") {
      event.preventDefault();
      setPanelHeight((previous) =>
        Math.min(panelMaxHeight, previous + RESIZE_STEP),
      );
    } else if (event.key === "ArrowDown") {
      event.preventDefault();
      setPanelHeight((previous) =>
        Math.max(PANEL_MIN_HEIGHT, previous - RESIZE_STEP),
      );
    }
  };

  return (
    <div
      data-testid="layout-root"
      className="flex h-full w-full flex-col overflow-hidden bg-background text-foreground"
    >
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-50 focus:rounded focus:bg-primary focus:px-4 focus:py-2 focus:text-primary-fg focus:outline-none"
      >
        Skip to content
      </a>

      <header
        data-testid="layout-topbar"
        data-tauri-drag-region=""
        style={{ height: `${TOP_BAR_HEIGHT}px` }}
        className="agy-titlebar-drag shrink-0 overflow-hidden bg-background/95"
      >
        {topBar}
      </header>

      <div
        data-testid="layout-workbench-row"
        className="flex min-h-0 min-w-0 flex-1 gap-2 overflow-hidden p-2 pt-1"
      >
        {!sidebarCollapsed && (
          <>
            <aside
              data-testid="layout-sidebar"
              style={{ width: `${sidebarWidth}px` }}
              className="flex h-full min-h-0 shrink-0 flex-col overflow-hidden rounded-xl border border-border/80 bg-card/90 shadow-sm"
              aria-label="Application Sidebar"
            >
              <div className="min-h-0 flex-1 overflow-y-auto">{sidebar}</div>
            </aside>
            {/* eslint-disable jsx-a11y/no-noninteractive-element-interactions, jsx-a11y/no-noninteractive-tabindex */}
            <div
              role="separator"
              tabIndex={0}
              aria-orientation="vertical"
              aria-label="Resize sidebar"
              aria-valuenow={sidebarWidth}
              aria-valuemin={SIDEBAR_MIN_WIDTH}
              aria-valuemax={SIDEBAR_MAX_WIDTH}
              onPointerDown={handleSidebarPointerDown}
              onPointerMove={handleSidebarPointerMove}
              onPointerUp={endSidebarDrag}
              onPointerCancel={endSidebarDrag}
              onKeyDown={handleSidebarKeyDown}
              className="-mx-1 h-full w-1.5 shrink-0 cursor-col-resize rounded-full bg-transparent transition-colors hover:bg-primary/60 focus:bg-primary focus:outline-none"
            />
            {/* eslint-enable jsx-a11y/no-noninteractive-element-interactions, jsx-a11y/no-noninteractive-tabindex */}
          </>
        )}

        <div
          ref={workbenchRef}
          data-testid="layout-workbench"
          className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-xl border border-border/80 bg-card/65 shadow-sm"
        >
          <main
            id="main-content"
            role="main"
            tabIndex={-1}
            data-testid="layout-content"
            className="flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto focus:outline-none"
          >
            {children}
          </main>

          {panel && isPanelVisible && (
            <section
              data-testid="layout-panel"
              style={{ height: `${panelHeight}px` }}
              className="flex min-h-0 shrink-0 flex-col border-t border-border bg-card"
              aria-label="Bottom panel"
            >
              {/* eslint-disable jsx-a11y/no-noninteractive-element-interactions, jsx-a11y/no-noninteractive-tabindex */}
              <div
                role="separator"
                tabIndex={0}
                aria-orientation="horizontal"
                aria-label="Resize panel"
                aria-valuenow={panelHeight}
                aria-valuemin={PANEL_MIN_HEIGHT}
                aria-valuemax={panelMaxHeight}
                onPointerDown={handlePanelPointerDown}
                onPointerMove={handlePanelPointerMove}
                onPointerUp={endPanelDrag}
                onPointerCancel={endPanelDrag}
                onKeyDown={handlePanelKeyDown}
                className="h-1 w-full shrink-0 cursor-row-resize bg-muted-bg transition-colors hover:bg-primary focus:bg-primary focus:outline-none"
              />
              {/* eslint-enable jsx-a11y/no-noninteractive-element-interactions, jsx-a11y/no-noninteractive-tabindex */}
              <div className="min-h-0 flex-1 overflow-auto p-2">{panel}</div>
            </section>
          )}

          {bottomBar && (
            <div
              data-testid="layout-bottom-bar"
              className="shrink-0 border-t border-border/80 bg-background/85 px-3 py-1.5"
            >
              {bottomBar}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

// ============================================================================
// Sidebar Component (Antigravity 2.0)
// ============================================================================

export interface SidebarProps {
  collapsed?: boolean | undefined;
  activeWorkspaceView?: WorkspaceView | undefined;
  onSelectWorkspaceView?: ((view: WorkspaceView) => void) | undefined;
  onNewProject?: (() => void) | undefined;
  onOpenSettings?: ((tab?: ShellSettingsTab) => void) | undefined;
  unresolvedErrorCount?: number | undefined;
}

const DOT_STYLES: Record<ProjectStatusDotTone, { colorClass: string; label: string }> = {
  working: {
    colorClass:
      "bg-[#22c55e] animate-pulse shadow-[0_0_8px_rgba(34,197,94,0.8)]",
    label: "Working",
  },
  attention: {
    colorClass: "bg-[#ef4444]",
    label: "Needs attention or paused",
  },
  idle: {
    colorClass: "bg-[#3f3f46]",
    label: "Idle",
  },
};

export function Sidebar({
  collapsed = false,
  activeWorkspaceView = "chat",
  onSelectWorkspaceView,
  onNewProject,
  onOpenSettings,
  unresolvedErrorCount = 0,
}: SidebarProps): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const selectProject = useProjectsStore((s) => s.select);
  const removeProject = useProjectsStore((s) => s.remove);
  const byProjectRun = useRunStore((s) => s.byProject);
  const advancedWorkspaceEnabled = useSettingsStore((s) => s.advancedWorkspaceEnabled);

  const chatsByProject = useChatsStore((s) => s.byProject);
  const loadChats = useChatsStore((s) => s.load);
  const createChat = useChatsStore((s) => s.create);
  const selectChat = useChatsStore((s) => s.select);
  const renameChat = useChatsStore((s) => s.rename);
  const removeChat = useChatsStore((s) => s.remove);

  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [confirmDeleteProjectId, setConfirmDeleteProjectId] = useState<string | null>(null);
  const [deletingProject, setDeletingProject] = useState(false);
  const [confirmDeleteChat, setConfirmDeleteChat] = useState<{
    projectId: string;
    chatId: string;
    title: string;
  } | null>(null);
  const [deletingChat, setDeletingChat] = useState(false);
  const [renamingChat, setRenamingChat] = useState<{
    projectId: string;
    chatId: string;
    draft: string;
  } | null>(null);
  const [savingRename, setSavingRename] = useState(false);
  const [newProjectModalOpen, setNewProjectModalOpen] = useState(false);

  const visibleProjects = projects.filter((proj) => !isSelfUpdateProject(proj));
  const activeProjectObj = projects.find((proj) => proj.id === activeProjectId) ?? null;
  const targetNewChatProjectId =
    activeProjectObj && !isSelfUpdateProject(activeProjectObj)
      ? activeProjectObj.id
      : (visibleProjects[0]?.id ?? null);

  const isProjectExpanded = (projectId: string): boolean => {
    const explicit = expandedIds[projectId];
    if (explicit !== undefined) {
      return explicit;
    }
    return projectId === activeProjectId;
  };

  const ensureChatsLoaded = (projectId: string): void => {
    if (!useChatsStore.getState().byProject[projectId]) {
      void loadChats(projectId).catch(() => undefined);
    }
  };

  const handleToggleExpand = (projectId: string): void => {
    const next = !isProjectExpanded(projectId);
    setExpandedIds((prev) => ({ ...prev, [projectId]: next }));
    if (next) {
      ensureChatsLoaded(projectId);
    }
  };

  const handleSelectProject = async (projectId: string): Promise<void> => {
    setExpandedIds((prev) => ({ ...prev, [projectId]: true }));
    if (activeProjectId !== projectId) {
      await selectProject(projectId);
    }
    ensureChatsLoaded(projectId);
    onSelectWorkspaceView?.("chat");
  };

  const handleCreateChatForProject = async (projectId: string): Promise<void> => {
    setExpandedIds((prev) => ({ ...prev, [projectId]: true }));
    if (activeProjectId !== projectId) {
      await selectProject(projectId).catch(() => undefined);
    }
    const created = await createChat(projectId).catch(() => undefined);
    if (created?.id) {
      await selectChat(projectId, created.id).catch(() => undefined);
    }
    onSelectWorkspaceView?.("chat");
  };

  const handleSelectConversation = async (
    projectId: string,
    chatId: string,
  ): Promise<void> => {
    setExpandedIds((prev) => ({ ...prev, [projectId]: true }));
    if (activeProjectId !== projectId) {
      await selectProject(projectId);
    }
    await selectChat(projectId, chatId).catch(() => undefined);
    onSelectWorkspaceView?.("chat");
  };

  const handleConfirmDeleteProject = async (): Promise<void> => {
    if (!confirmDeleteProjectId) return;
    setDeletingProject(true);
    try {
      await removeProject(confirmDeleteProjectId);
      setConfirmDeleteProjectId(null);
    } finally {
      setDeletingProject(false);
    }
  };

  const handleConfirmDeleteChat = async (): Promise<void> => {
    if (!confirmDeleteChat) return;
    setDeletingChat(true);
    try {
      await removeChat(confirmDeleteChat.projectId, confirmDeleteChat.chatId);
      setConfirmDeleteChat(null);
    } catch {
      setConfirmDeleteChat(null);
    } finally {
      setDeletingChat(false);
    }
  };

  const handleCommitRenameChat = async (): Promise<void> => {
    if (!renamingChat || savingRename) return;
    const trimmed = renamingChat.draft.trim();
    if (!trimmed) {
      setRenamingChat(null);
      return;
    }
    setSavingRename(true);
    try {
      await renameChat(renamingChat.projectId, renamingChat.chatId, trimmed);
      setRenamingChat(null);
    } catch {
      setRenamingChat(null);
    } finally {
      setSavingRename(false);
    }
  };

  const projectPendingDelete = confirmDeleteProjectId
    ? projects.find((p) => p.id === confirmDeleteProjectId) ?? null
    : null;

  if (collapsed) {
    return <div className="h-full" />;
  }

  return (
    <div
      data-testid="sidebar-root"
      className="flex h-full min-h-0 flex-col justify-between p-2.5"
    >
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto pr-0.5">
        {/* Top Primary Actions */}
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              data-testid="sidebar-new-project-btn"
              onClick={() => {
                if (onNewProject) {
                  onNewProject();
                } else if (projects.length > 0) {
                  setNewProjectModalOpen(true);
                } else {
                  void selectProject(null);
                }
              }}
              className="flex flex-1 cursor-pointer items-center justify-center gap-1.5 rounded-lg border border-primary/40 bg-primary/15 px-2.5 py-1.5 text-xs font-medium text-foreground transition-colors hover:bg-primary/25 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
            >
              <Plus size={14} aria-hidden="true" />
              <span>New Project</span>
            </button>
            <button
              type="button"
              data-testid="sidebar-new-chat-btn"
              aria-label="New Conversation"
              title="New Conversation"
              disabled={!targetNewChatProjectId}
              onClick={() => {
                if (targetNewChatProjectId) {
                  void handleCreateChatForProject(targetNewChatProjectId);
                }
              }}
              className="flex cursor-pointer items-center justify-center gap-1 rounded-lg border border-border bg-raised px-2.5 py-1.5 text-xs font-medium text-foreground transition-colors hover:border-primary/50 hover:bg-muted-bg disabled:cursor-not-allowed disabled:opacity-40 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
            >
              <MessageSquare size={13} aria-hidden="true" />
              <span>+</span>
            </button>
          </div>

          {/* Primary Workspace Switcher: Chat & Prompt Studio */}
          <div className="space-y-1">
            <div className="grid grid-cols-2 gap-1 rounded-lg border border-border/80 bg-background/60 p-0.5">
              <button
                type="button"
                data-testid="nav-chat-workspace"
                aria-current={activeWorkspaceView === "chat" ? "page" : undefined}
                onClick={() => onSelectWorkspaceView?.("chat")}
                className={`flex cursor-pointer items-center justify-center gap-1.5 rounded-md px-2 py-1.5 text-[11px] font-medium transition-colors ${
                  activeWorkspaceView === "chat"
                    ? "bg-primary/20 text-foreground"
                    : "text-muted hover:text-foreground"
                }`}
              >
                <MessageSquare size={12} className="shrink-0 text-primary" aria-hidden="true" />
                <span className="truncate">Chat</span>
              </button>
              <button
                type="button"
                data-testid="nav-prompt-studio"
                aria-current={activeWorkspaceView === "prompt_studio" ? "page" : undefined}
                onClick={() => onSelectWorkspaceView?.("prompt_studio")}
                className={`flex cursor-pointer items-center justify-center gap-1.5 rounded-md px-2 py-1.5 text-[11px] font-medium transition-colors ${
                  activeWorkspaceView === "prompt_studio"
                    ? "bg-primary/20 text-foreground"
                    : "text-muted hover:text-foreground"
                }`}
              >
                <Sparkles size={12} className="shrink-0" aria-hidden="true" />
                <span className="truncate">Prompt Studio</span>
              </button>
            </div>

            {/* Dedicated Gladron Core Self-Update & Error Telemetry Workspace */}
            <button
              type="button"
              data-testid="sidebar-self-update-btn"
              aria-current={activeWorkspaceView === "self_update" ? "page" : undefined}
              onClick={() => onSelectWorkspaceView?.("self_update")}
              className={`flex w-full cursor-pointer items-center justify-between gap-2 rounded-lg border-l-2 px-2.5 py-2 text-left text-xs font-medium transition-colors duration-150 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                activeWorkspaceView === "self_update"
                  ? "border-l-primary bg-primary/12 text-foreground"
                  : "border-l-transparent text-muted hover:bg-raised hover:text-foreground"
              }`}
            >
              <span className="flex min-w-0 items-center gap-2">
                <AlertTriangle
                  size={14}
                  className={
                    unresolvedErrorCount > 0 ? "shrink-0 text-rose-400" : "shrink-0 text-muted"
                  }
                  aria-hidden="true"
                />
                <span className="truncate">Gladron Core Update &amp; Bug Fix</span>
              </span>
              {unresolvedErrorCount > 0 && (
                <span
                  data-testid="sidebar-self-update-badge"
                  className="inline-flex min-w-[18px] shrink-0 items-center justify-center rounded-full bg-rose-500/20 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-rose-300"
                >
                  {unresolvedErrorCount}
                </span>
              )}
            </button>
          </div>

          {advancedWorkspaceEnabled && (
            <button
              type="button"
              data-testid="nav-automations-brain"
              aria-current={activeWorkspaceView === "automations" ? "page" : undefined}
              onClick={() => onSelectWorkspaceView?.("automations")}
              className={`flex w-full cursor-pointer items-center gap-2 rounded-lg border-l-2 px-2.5 py-2 text-left text-xs font-medium transition-colors duration-150 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                activeWorkspaceView === "automations"
                  ? "border-l-primary bg-primary/12 text-foreground"
                  : "border-l-transparent text-muted hover:bg-raised hover:text-foreground"
              }`}
            >
              <Sparkles size={14} className="shrink-0 text-primary" aria-hidden="true" />
              <span className="truncate">Automations &amp; Brain</span>
            </button>
          )}
        </div>

        {/* Projects Tree */}
        <div className="space-y-1">
          <div className="px-1.5 pt-1 text-[10px] font-semibold uppercase tracking-wider text-muted/80">
            Projects
          </div>

          {visibleProjects.length === 0 ? (
            <p className="px-2 py-2 text-xs text-muted">
              No projects yet. Click + New Project to begin.
            </p>
          ) : (
            <ul className="space-y-1" aria-label="Projects">
              {visibleProjects.map((proj) => {
                const isActive = proj.id === activeProjectId;
                const expanded = isProjectExpanded(proj.id);
                const run = byProjectRun[proj.id];
                const chatActivity = getChatActivityState(chatsByProject[proj.id]);
                const dotTone = getProjectStatusDotTone(
                  run?.runState,
                  proj.onboarding_status,
                  chatActivity.active,
                  chatActivity.halted,
                );
                const dotMeta = DOT_STYLES[dotTone];
                const chatBucket = chatsByProject[proj.id];
                const sessions = chatBucket?.sessions ?? [];
                const activeChatId = chatBucket?.activeId ?? null;

                return (
                  <li key={proj.id} className="space-y-0.5">
                    <div
                      className={`group flex items-center gap-1 rounded-lg border-l-2 px-1.5 py-1 transition-colors duration-150 ${
                        isActive && activeWorkspaceView === "chat"
                          ? "border-l-primary bg-raised/90 text-foreground"
                          : "border-l-transparent text-foreground/85 hover:bg-raised/60"
                      }`}
                    >
                      <button
                        type="button"
                        aria-label={expanded ? `Collapse ${proj.name}` : `Expand ${proj.name}`}
                        aria-expanded={expanded}
                        onClick={() => handleToggleExpand(proj.id)}
                        className="flex h-5 w-4 shrink-0 cursor-pointer items-center justify-center rounded text-muted hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                      >
                        {expanded ? (
                          <ChevronDown size={13} aria-hidden="true" />
                        ) : (
                          <ChevronRight size={13} aria-hidden="true" />
                        )}
                      </button>

                      <button
                        type="button"
                        onClick={() => void handleSelectProject(proj.id)}
                        aria-label={proj.name}
                        aria-current={isActive ? "true" : undefined}
                        className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 rounded py-0.5 text-left text-xs font-medium focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                      >
                        <span
                          data-testid={`project-status-dot-${proj.id}`}
                          data-status={dotTone}
                          title={dotMeta.label}
                          aria-label={dotMeta.label}
                          className={`inline-block h-2 w-2 shrink-0 rounded-full ${dotMeta.colorClass}`}
                        />
                        {expanded ? (
                          <FolderOpen size={14} className="shrink-0 text-muted" aria-hidden="true" />
                        ) : (
                          <Folder size={14} className="shrink-0 text-muted" aria-hidden="true" />
                        )}
                        <span className="truncate">{proj.name}</span>
                      </button>

                      <div className="flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity group-hover:opacity-100 group-focus-within:opacity-100">
                        <button
                          type="button"
                          aria-label={`New chat in ${proj.name}`}
                          title="New chat"
                          onClick={() => void handleCreateChatForProject(proj.id)}
                          className="flex h-5 w-5 cursor-pointer items-center justify-center rounded text-muted hover:bg-muted-bg hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                        >
                          <Plus size={12} aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          aria-label={`Delete project ${proj.name}`}
                          title="Delete project"
                          onClick={() => setConfirmDeleteProjectId(proj.id)}
                          className="flex h-5 w-5 cursor-pointer items-center justify-center rounded text-muted hover:bg-danger/15 hover:text-danger focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                        >
                          <Trash2 size={11} aria-hidden="true" />
                        </button>
                      </div>
                    </div>

                    {expanded && (
                      <ul
                        aria-label={`${proj.name} conversations`}
                        className="space-y-0.5 pl-6 pr-1"
                      >
                        {sessions.map((chat) => {
                          const isActiveChat =
                            isActive &&
                            activeWorkspaceView === "chat" &&
                            chat.id === activeChatId;
                          const isRenamingThisChat =
                            renamingChat?.projectId === proj.id &&
                            renamingChat.chatId === chat.id;
                          return (
                            <li
                              key={chat.id}
                              className={`group/chat flex items-center gap-1 rounded-md border-l-2 px-1.5 py-1 transition-colors duration-150 ${
                                isActiveChat
                                  ? "border-l-primary bg-primary/12 text-foreground"
                                  : "border-l-transparent text-muted hover:bg-raised/60 hover:text-foreground"
                              }`}
                            >
                              {isRenamingThisChat ? (
                                <form
                                  onSubmit={(event) => {
                                    event.preventDefault();
                                    void handleCommitRenameChat();
                                  }}
                                  className="flex min-w-0 flex-1 items-center gap-1"
                                >
                                  <input
                                    type="text"
                                    aria-label="Rename conversation title"
                                    data-testid={`rename-chat-input-${chat.id}`}
                                    value={renamingChat.draft}
                                    onChange={(event) =>
                                      setRenamingChat((prev) =>
                                        prev ? { ...prev, draft: event.target.value } : null,
                                      )
                                    }
                                    onKeyDown={(event) => {
                                      if (event.key === "Escape") {
                                        setRenamingChat(null);
                                      }
                                    }}
                                    disabled={savingRename}
                                    className="min-w-0 flex-1 rounded border border-primary/60 bg-background px-1.5 py-0.5 text-[11px] text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                                  />
                                  <button
                                    type="submit"
                                    data-testid={`save-rename-chat-${chat.id}`}
                                    aria-label="Save conversation title"
                                    disabled={savingRename}
                                    className="flex h-4 w-4 shrink-0 cursor-pointer items-center justify-center rounded text-emerald-400 hover:bg-emerald-500/15 focus:outline-none"
                                  >
                                    <Check size={11} aria-hidden="true" />
                                  </button>
                                  <button
                                    type="button"
                                    aria-label="Cancel rename"
                                    onClick={() => setRenamingChat(null)}
                                    className="flex h-4 w-4 shrink-0 cursor-pointer items-center justify-center rounded text-muted hover:bg-raised hover:text-foreground focus:outline-none"
                                  >
                                    <X size={11} aria-hidden="true" />
                                  </button>
                                </form>
                              ) : (
                                <>
                                  <button
                                    type="button"
                                    aria-label={chat.title}
                                    aria-current={isActiveChat ? "true" : undefined}
                                    onClick={() => void handleSelectConversation(proj.id, chat.id)}
                                    className="flex min-w-0 flex-1 cursor-pointer items-center gap-1.5 text-left text-[11px] focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                                  >
                                    <MessageSquare
                                      size={11}
                                      className="shrink-0 opacity-70"
                                      aria-hidden="true"
                                    />
                                    <span className="truncate">{chat.title}</span>
                                  </button>
                                  <button
                                    type="button"
                                    data-testid={`rename-chat-${chat.id}`}
                                    aria-label={`Rename conversation ${chat.title}`}
                                    title="Rename conversation"
                                    onClick={() =>
                                      setRenamingChat({
                                        projectId: proj.id,
                                        chatId: chat.id,
                                        draft: chat.title,
                                      })
                                    }
                                    className="flex h-4 w-4 shrink-0 cursor-pointer items-center justify-center rounded text-muted opacity-0 transition-opacity hover:bg-raised hover:text-foreground group-hover/chat:opacity-100 group-focus-within/chat:opacity-100 focus:opacity-100 focus:outline-none"
                                  >
                                    <Pencil size={10} aria-hidden="true" />
                                  </button>
                                  <button
                                    type="button"
                                    data-testid={`delete-chat-${chat.id}`}
                                    aria-label={`Delete conversation ${chat.title}`}
                                    title="Delete conversation"
                                    onClick={() =>
                                      setConfirmDeleteChat({
                                        projectId: proj.id,
                                        chatId: chat.id,
                                        title: chat.title,
                                      })
                                    }
                                    className="flex h-4 w-4 shrink-0 cursor-pointer items-center justify-center rounded text-muted opacity-0 transition-opacity hover:bg-danger/15 hover:text-danger group-hover/chat:opacity-100 group-focus-within/chat:opacity-100 focus:opacity-100 focus:outline-none"
                                  >
                                    <X size={11} aria-hidden="true" />
                                  </button>
                                </>
                              )}
                            </li>
                          );
                        })}
                      </ul>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </div>

      {/* Bottom Settings Anchor */}
      <div className="shrink-0 border-t border-border/70 pt-2">
        <button
          type="button"
          data-testid="sidebar-settings-btn"
          aria-label="Settings"
          onClick={() => onOpenSettings?.()}
          className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs font-medium text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          <SettingsIcon size={15} aria-hidden="true" />
          <span>Settings</span>
        </button>
      </div>

      <Modal
        open={projectPendingDelete !== null}
        title="Delete Project"
        size="sm"
        onClose={() => setConfirmDeleteProjectId(null)}
        footer={
          <div className="flex justify-end gap-2">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setConfirmDeleteProjectId(null)}
            >
              Cancel
            </Button>
            <Button
              variant="danger"
              size="sm"
              loading={deletingProject}
              onClick={() => void handleConfirmDeleteProject()}
            >
              Remove Project
            </Button>
          </div>
        }
      >
        <p className="text-xs text-foreground">
          Are you sure you want to delete this project? Remove{" "}
          <strong>{projectPendingDelete?.name}</strong> from Gladron? Your repository folder on
          disk is preserved.
        </p>
      </Modal>

      <Modal
        open={confirmDeleteChat !== null}
        title="Delete Conversation"
        size="sm"
        onClose={() => setConfirmDeleteChat(null)}
        footer={
          <div className="flex justify-end gap-2">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setConfirmDeleteChat(null)}
            >
              Cancel
            </Button>
            <Button
              variant="danger"
              size="sm"
              data-testid="confirm-delete-chat-btn"
              loading={deletingChat}
              onClick={() => void handleConfirmDeleteChat()}
            >
              Delete Conversation
            </Button>
          </div>
        }
      >
        <p className="text-xs text-foreground">
          Are you sure you want to delete this conversation?{" "}
          <strong>{confirmDeleteChat?.title}</strong> will be permanently removed.
        </p>
      </Modal>

      <Modal
        open={newProjectModalOpen}
        title="New Project"
        size="lg"
        onClose={() => setNewProjectModalOpen(false)}
      >
        {newProjectModalOpen && (
          <ProjectHub
            inModal
            onProjectCreated={(created) => {
              setExpandedIds((prev) => ({ ...prev, [created.id]: true }));
              setNewProjectModalOpen(false);
              onSelectWorkspaceView?.("chat");
            }}
            onOpenChat={() => {
              setNewProjectModalOpen(false);
              onSelectWorkspaceView?.("chat");
            }}
          />
        )}
      </Modal>
    </div>
  );
}

// ============================================================================
// TopBar Component (Minimal Antigravity 2.0 Window Bar)
// ============================================================================

type WindowControlAction = "minimize" | "maximize" | "close";
type WindowControlCommand =
  | "plugin:window|minimize"
  | "plugin:window|toggle_maximize"
  | "plugin:window|close";

interface TauriInternalsBridge {
  invoke?: (command: string, args?: Record<string, unknown>) => unknown;
}

type TauriInternalsWindow = Window & {
  __TAURI_INTERNALS__?: TauriInternalsBridge;
};

async function triggerWindowControl(
  action: WindowControlAction,
  command: WindowControlCommand,
): Promise<void> {
  const win =
    typeof window !== "undefined"
      ? (window as unknown as TauriInternalsWindow)
      : undefined;
  const invoke = win?.__TAURI_INTERNALS__?.invoke;

  if (typeof invoke !== "function") {
    logUiEvent({
      category: "window.control",
      level: "INFO",
      component: "TopBar",
      message: `Window control clicked: ${action}`,
      detail: { action, command, available: false },
    });
    return;
  }

  logUiEvent({
    category: "window.control",
    level: "INFO",
    component: "TopBar",
    message: `Window control invoked: ${action}`,
    detail: { action, command, available: true },
  });

  try {
    await Promise.resolve(invoke(command, { label: "main" }));
  } catch (err: unknown) {
    const errorMessage = err instanceof Error ? err.message : String(err);
    logUiEvent({
      category: "window.control",
      level: "ERROR",
      component: "TopBar",
      message: `Window control failed (${action}): ${errorMessage}`,
      detail: { action, command, error: errorMessage },
    });
  }
}

export interface TopBarProps {
  sidebarCollapsed?: boolean | undefined;
  onToggleSidebar?: (() => void) | undefined;
}

export function TopBar({
  sidebarCollapsed = false,
  onToggleSidebar,
}: TopBarProps): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const byProjectRun = useRunStore((s) => s.byProject);
  const chatsByProject = useChatsStore((s) => s.byProject);

  const activeProject = projects.find((p) => p.id === activeProjectId);
  const activeRun = activeProjectId ? byProjectRun[activeProjectId] : undefined;
  const chatActivity = activeProjectId
    ? getChatActivityState(chatsByProject[activeProjectId])
    : { active: false, halted: false };
  const topBarTone = activeProject
    ? getProjectStatusDotTone(
        activeRun?.runState,
        activeProject.onboarding_status,
        chatActivity.active,
        chatActivity.halted,
      )
    : "idle";
  const topBarMeta = DOT_STYLES[topBarTone];
  const topBarShortLabel =
    topBarTone === "working"
      ? "Working"
      : topBarTone === "attention"
        ? "Attention"
        : "Idle";

  const handleStopAction = (mode: "pause" | "abort"): void => {
    if (!activeProjectId) {
      return;
    }
    const rpc =
      mode === "pause"
        ? typeof controlApi.pause === "function"
          ? controlApi.pause(activeProjectId)
          : controlApi.send(activeProjectId, "pause")
        : typeof controlApi.emergencyStop === "function"
          ? controlApi.emergencyStop(activeProjectId)
          : controlApi.send(activeProjectId, "abort");
    void rpc.catch(() => undefined).finally(() => {
      const chatsState = useChatsStore.getState();
      if (typeof chatsState.cancelActive === "function") {
        void chatsState.cancelActive(activeProjectId).catch(() => undefined);
      }
      const runState = useRunStore.getState();
      if (typeof runState.loadState === "function") {
        void runState.loadState(activeProjectId).catch(() => undefined);
      }
    });
  };

  return (
    <div
      data-tauri-drag-region=""
      className="agy-titlebar-drag flex h-full min-w-0 items-center justify-between gap-2 px-2.5"
    >
      <div
        data-tauri-drag-region=""
        className="flex min-w-0 items-center gap-2"
      >
        <button
          type="button"
          data-testid="sidebar-toggle-btn"
          aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
          title={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
          aria-expanded={!sidebarCollapsed}
          onClick={onToggleSidebar}
          className="agy-titlebar-nodrag inline-flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          {sidebarCollapsed ? (
            <PanelLeft size={15} aria-hidden="true" />
          ) : (
            <PanelLeftClose size={15} aria-hidden="true" />
          )}
        </button>

        <div className="flex items-center gap-1.5">
          <GladronLogo size={18} />
          <span className="truncate text-xs font-semibold tracking-tight text-foreground">
            Gladron Core
          </span>
        </div>

        {activeProject && (
          <div className="agy-titlebar-nodrag ml-1.5 flex items-center gap-1.5">
            <span
              data-testid="topbar-status-indicator"
              data-status={topBarTone}
              title={topBarMeta.label}
              className="inline-flex items-center gap-1.5 rounded-full border border-border/70 bg-raised/70 px-2 py-0.5 text-[11px] font-medium text-foreground/90"
            >
              <span
                className={`h-1.5 w-1.5 shrink-0 rounded-full ${topBarMeta.colorClass}`}
                aria-hidden="true"
              />
              <span>{topBarShortLabel}</span>
            </span>

            {topBarTone === "working" && (
              <>
                <button
                  type="button"
                  data-testid="topbar-pause-btn"
                  title="Pause active automation"
                  aria-label="Pause execution"
                  onClick={() => handleStopAction("pause")}
                  className="inline-flex h-5 cursor-pointer items-center gap-1 rounded border border-amber-500/40 bg-amber-500/10 px-1.5 text-[11px] font-medium text-amber-300 transition-colors hover:bg-amber-500/20"
                >
                  <Pause size={10} aria-hidden="true" />
                  <span>Pause</span>
                </button>
                <button
                  type="button"
                  data-testid="topbar-emergency-stop-btn"
                  title="Emergency Stop active automation"
                  aria-label="Emergency Stop"
                  onClick={() => handleStopAction("abort")}
                  className="inline-flex h-5 cursor-pointer items-center gap-1 rounded border border-red-500/40 bg-red-500/10 px-1.5 text-[11px] font-medium text-red-300 transition-colors hover:bg-red-500/20"
                >
                  <Square size={10} aria-hidden="true" />
                  <span>Stop</span>
                </button>
              </>
            )}
          </div>
        )}
      </div>

      <div
        data-tauri-drag-region=""
        className="min-w-0 flex-1 h-full"
      />

      <div
        data-testid="window-controls"
        className="agy-titlebar-nodrag flex shrink-0 items-center gap-0.5"
      >
        <button
          type="button"
          data-testid="window-minimize"
          aria-label="Minimize window"
          title="Minimize window"
          onClick={() => {
            void triggerWindowControl("minimize", "plugin:window|minimize");
          }}
          className="agy-titlebar-nodrag inline-flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center whitespace-nowrap rounded text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          <svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none">
            <path
              d="M2.5 6.5H9.5"
              stroke="currentColor"
              strokeWidth="1.25"
              strokeLinecap="round"
            />
          </svg>
        </button>

        <button
          type="button"
          data-testid="window-maximize"
          aria-label="Maximize window"
          title="Maximize window"
          onClick={() => {
            void triggerWindowControl("maximize", "plugin:window|toggle_maximize");
          }}
          className="agy-titlebar-nodrag inline-flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center whitespace-nowrap rounded text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          <svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none">
            <rect
              x="2.5"
              y="2.5"
              width="7"
              height="7"
              rx="0.75"
              stroke="currentColor"
              strokeWidth="1.25"
            />
          </svg>
        </button>

        <button
          type="button"
          data-testid="window-close"
          aria-label="Close window"
          title="Close window"
          onClick={() => {
            void triggerWindowControl("close", "plugin:window|close");
          }}
          className="agy-titlebar-nodrag inline-flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center whitespace-nowrap rounded text-muted transition-colors hover:bg-[#e11d48] hover:text-white focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          <svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none">
            <path
              d="M3 3L9 9M9 3L3 9"
              stroke="currentColor"
              strokeWidth="1.25"
              strokeLinecap="round"
            />
          </svg>
        </button>
      </div>
    </div>
  );
}

// ============================================================================
// ProjectDrawer Component (Non-blocking Right Slide-Over Panel)
// ============================================================================

export interface ProjectDrawerProps {
  open: boolean;
  projectName?: string | undefined;
  title: string;
  onClose: () => void;
  children: ReactNode;
  widthClass?: string | undefined;
}

export function ProjectDrawer({
  open,
  projectName,
  title,
  onClose,
  children,
  widthClass = "w-[min(560px,88vw)]",
}: ProjectDrawerProps): ReactElement | null {
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: globalThis.KeyboardEvent): void => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  return (
    <>
      <button
        type="button"
        data-testid="project-drawer-backdrop"
        aria-label={`Close ${title} drawer backdrop`}
        tabIndex={-1}
        onClick={onClose}
        className="fixed inset-0 z-40 h-screen w-screen cursor-default appearance-none border-0 bg-black/60 p-0 transition-opacity duration-150"
      />
      <aside
        data-testid="project-slide-over-drawer"
        aria-label={`${title} drawer`}
        className={`fixed right-4 top-14 bottom-4 z-50 flex ${widthClass} max-h-[calc(100vh-4.5rem)] flex-col overflow-hidden rounded-2xl border border-border bg-card shadow-2xl transition-transform duration-150`}
      >
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-2.5">
        <div className="flex min-w-0 items-center gap-2">
          {projectName && (
            <span className="truncate rounded-md border border-primary/40 bg-primary/15 px-2 py-0.5 text-[11px] font-medium text-foreground">
              {projectName}
            </span>
          )}
          <h2 className="truncate text-xs font-semibold uppercase tracking-wider text-foreground">
            {title}
          </h2>
        </div>
        <button
          type="button"
          data-testid="project-drawer-close"
          aria-label={`Close ${title} drawer`}
          onClick={onClose}
          className="inline-flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          <X size={14} aria-hidden="true" />
        </button>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto p-4">{children}</div>
    </aside>
    </>
  );
}
