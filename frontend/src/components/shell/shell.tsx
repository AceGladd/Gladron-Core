/**
 * IDE workbench shell: activity bar, explorer sidebar, top bar, resizable panel, status bar.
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
  Brain,
  ChevronLeft,
  ChevronRight,
  Code2,
  Coins,
  FolderTree,
  MessageSquare,
  OctagonX,
  Pause,
  Play,
  Radar as RadarIcon,
  Settings as SettingsIcon,
  SkipForward,
  Workflow,
  type LucideIcon,
} from "lucide-react";

import { control as controlApi } from "../../api/endpoints";
import { logUiEvent } from "../../api/uiLogger";
import { useProjectsStore } from "../../store/projects";
import { selectBadge, useRunStore } from "../../store/run";
import { useSessionStore } from "../../store/session";
import { useSettingsStore } from "../../store/settings";
import { Badge, Button } from "../ui/primitives";

const ACTIVITY_BAR_WIDTH = 48;
const STATUS_BAR_HEIGHT = 24;
const TOP_BAR_HEIGHT = 40;
const SIDEBAR_DEFAULT_WIDTH = 264;
const SIDEBAR_MIN_WIDTH = 200;
const SIDEBAR_MAX_WIDTH = 420;
const PANEL_DEFAULT_HEIGHT = 200;
const PANEL_MIN_HEIGHT = 120;
const PANEL_MAX_RATIO = 0.6;
const RESIZE_STEP = 20;

// ============================================================================
// Layout Component
// ============================================================================

export interface LayoutProps {
  activityBar?: ReactNode;
  sidebar: ReactNode;
  topBar: ReactNode;
  children: ReactNode;
  panel?: ReactNode;
  statusBar?: ReactNode;
  sidebarCollapsed?: boolean;
  onToggleSidebar?: () => void;
}

export function Layout({
  activityBar,
  sidebar,
  topBar,
  children,
  panel,
  statusBar,
  sidebarCollapsed = false,
  onToggleSidebar,
}: LayoutProps): ReactElement {
  const [sidebarWidth, setSidebarWidth] = useState<number>(SIDEBAR_DEFAULT_WIDTH);
  const [panelHeight, setPanelHeight] = useState<number>(PANEL_DEFAULT_HEIGHT);
  const [panelMaxHeight, setPanelMaxHeight] = useState<number>(360);
  const [panelCollapsed, setPanelCollapsed] = useState<boolean>(false);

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
    if (!panel) {
      return;
    }
    const onKeyDown = (event: globalThis.KeyboardEvent): void => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "j") {
        event.preventDefault();
        setPanelCollapsed((previous) => !previous);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [panel]);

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

      <div
        data-testid="layout-workbench-row"
        className="flex min-h-0 min-w-0 flex-1 overflow-hidden"
      >
        <div
          data-testid="layout-activity-bar"
          style={{ width: `${ACTIVITY_BAR_WIDTH}px` }}
          className="h-full shrink-0 border-r border-border bg-activity"
        >
          {activityBar}
        </div>

        {sidebarCollapsed ? (
          <div
            data-testid="layout-sidebar-collapsed"
            className="flex w-6 shrink-0 flex-col items-center border-r border-border bg-card pt-2"
          >
            <button
              type="button"
              onClick={onToggleSidebar}
              aria-label="Expand sidebar"
              title="Expand sidebar"
              className="flex h-6 w-5 items-center justify-center rounded text-muted hover:bg-muted-bg hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
            >
              <ChevronRight size={14} aria-hidden="true" />
            </button>
          </div>
        ) : (
          <>
            <aside
              data-testid="layout-sidebar"
              style={{ width: `${sidebarWidth}px` }}
              className="flex h-full min-h-0 shrink-0 flex-col border-r border-border bg-card"
              aria-label="Application Sidebar"
            >
              <div className="flex h-9 shrink-0 items-center justify-between border-b border-border px-2">
                <span className="text-[11px] font-semibold uppercase tracking-wider text-muted">
                  Explorer
                </span>
                <button
                  type="button"
                  onClick={onToggleSidebar}
                  aria-label="Collapse sidebar"
                  title="Collapse sidebar"
                  className="flex h-6 w-6 items-center justify-center rounded text-muted hover:bg-muted-bg hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                >
                  <ChevronLeft size={14} aria-hidden="true" />
                </button>
              </div>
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
              className="h-full w-1 shrink-0 cursor-col-resize bg-transparent transition-colors hover:bg-primary focus:bg-primary focus:outline-none"
            />
            {/* eslint-enable jsx-a11y/no-noninteractive-element-interactions, jsx-a11y/no-noninteractive-tabindex */}
          </>
        )}

        <div
          ref={workbenchRef}
          data-testid="layout-workbench"
          className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden"
        >
          <header
            data-testid="layout-topbar"
            data-tauri-drag-region=""
            style={{ height: `${TOP_BAR_HEIGHT}px` }}
            className="agy-titlebar-drag shrink-0 overflow-hidden border-b border-border bg-card shadow-[inset_0_-1px_0_rgba(225,29,72,0.18)]"
          >
            {topBar}
          </header>

          <main
            id="main-content"
            role="main"
            tabIndex={-1}
            data-testid="layout-content"
            className="min-h-0 min-w-0 flex-1 overflow-y-auto focus:outline-none"
          >
            {children}
          </main>

          {panel && !panelCollapsed && (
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
        </div>
      </div>

      {statusBar !== undefined && (
        <footer
          data-testid="layout-statusbar"
          style={{ height: `${STATUS_BAR_HEIGHT}px` }}
          className="shrink-0 border-t border-border bg-statusbar"
        >
          {statusBar}
        </footer>
      )}
    </div>
  );
}

// ============================================================================
// Activity Bar
// ============================================================================

export type ActivityView =
  | "explorer"
  | "chat"
  | "pipeline"
  | "brain"
  | "codemap"
  | "radar"
  | "cost";

export type ShellSettingsTab = "providers" | "models";

interface ActivityItem {
  id: ActivityView;
  label: string;
  icon: LucideIcon;
}

const ACTIVITY_ITEMS: readonly ActivityItem[] = [
  { id: "explorer", label: "Explorer", icon: FolderTree },
  { id: "chat", label: "Chat", icon: MessageSquare },
  { id: "pipeline", label: "Pipeline", icon: Workflow },
  { id: "brain", label: "Brain", icon: Brain },
  { id: "codemap", label: "Code map", icon: Code2 },
  { id: "radar", label: "Radar", icon: RadarIcon },
  { id: "cost", label: "Cost", icon: Coins },
];

export interface ActivityBarProps {
  activeView: ActivityView;
  onSelect: (view: ActivityView) => void;
  onOpenSettings?: (() => void) | undefined;
  disableProjectViews?: boolean;
}

export function ActivityBar({
  activeView,
  onSelect,
  onOpenSettings,
  disableProjectViews = false,
}: ActivityBarProps): ReactElement {
  const handleKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>): void => {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") {
      return;
    }
    event.preventDefault();
    const bar = event.currentTarget.closest("[data-testid='activity-bar']");
    const buttons = Array.from(
      bar?.querySelectorAll<HTMLButtonElement>("button[data-activity-item]") ?? [],
    );
    if (buttons.length === 0) {
      return;
    }
    const index = buttons.indexOf(event.currentTarget);
    const delta = event.key === "ArrowDown" ? 1 : -1;
    const nextIndex = (index + delta + buttons.length) % buttons.length;
    buttons[nextIndex]?.focus();
  };

  return (
    <nav
      data-testid="activity-bar"
      aria-label="Activity Bar"
      className="flex h-full w-full flex-col items-center justify-between py-1"
    >
      <div className="flex w-full flex-col items-center gap-1">
        {ACTIVITY_ITEMS.map((item) => {
          const active = item.id === activeView;
          const disabled = disableProjectViews && item.id !== "explorer";
          return (
            <button
              key={item.id}
              type="button"
              data-activity-item={item.id}
              aria-label={item.label}
              title={item.label}
              aria-current={active ? "page" : undefined}
              disabled={disabled}
              onClick={() => {
                if (!disabled) {
                  onSelect(item.id);
                }
              }}
              onKeyDown={handleKeyDown}
              className={`flex h-9 w-9 items-center justify-center rounded text-base transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                active
                  ? "bg-muted-bg text-primary"
                  : "text-muted hover:bg-muted-bg hover:text-foreground"
              } disabled:cursor-not-allowed disabled:opacity-35`}
            >
              <item.icon size={18} aria-hidden="true" />
            </button>
          );
        })}
      </div>

      <button
        type="button"
        aria-label="Settings"
        title="Settings"
        onClick={onOpenSettings}
        className="flex h-9 w-9 items-center justify-center rounded text-base text-muted transition-colors hover:bg-muted-bg hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
      >
        <SettingsIcon size={18} aria-hidden="true" />
      </button>
    </nav>
  );
}

// ============================================================================
// Sidebar (Explorer)
// ============================================================================

export interface SidebarProps {
  collapsed?: boolean;
  onOpenSettings?: ((tab?: ShellSettingsTab) => void) | undefined;
}

function folderBasename(repoPath: string): string {
  const parts = repoPath.split(/[\\/]+/).filter(Boolean);
  return parts.at(-1) ?? repoPath;
}

function routeSummary(
  routes: Record<string, { model: string; fallback_model?: string | null }>,
): { primary: string; fallback: string | null; label: string } {
  const primaryRoute = routes["chat"] ?? Object.values(routes)[0];
  const primary = primaryRoute?.model ?? "No model configured";
  const fallback = primaryRoute?.fallback_model ?? null;
  return {
    primary,
    fallback,
    label: fallback ? `${primary} +${fallback}` : primary,
  };
}

export function Sidebar({ collapsed = false, onOpenSettings }: SidebarProps): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const select = useProjectsStore((s) => s.select);
  const byProject = useRunStore((s) => s.byProject);
  const routesByProject = useSettingsStore((s) => s.routesByProject);

  const activeProject = projects.find((project) => project.id === activeProjectId) ?? null;
  const activeRoutes =
    activeProjectId !== null ? (routesByProject[activeProjectId] ?? {}) : {};
  const model = routeSummary(activeRoutes);

  return (
    <div className="flex h-full min-h-0 flex-col justify-between p-2">
      <div className="min-h-0 space-y-4 overflow-y-auto">
        <div>
          <div className="flex items-center justify-between pb-2">
            <span className="text-[11px] font-semibold uppercase tracking-wider text-muted">
              PROJECTS
            </span>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => void select(null)}
              aria-label="New project"
            >
              New project
            </Button>
          </div>

          <ul className="space-y-1" aria-label="Projects">
            {projects.map((proj) => {
              const isActive = proj.id === activeProjectId;
              const run = byProject[proj.id];
              const badge = selectBadge(run);
              const needsApproval = proj.onboarding_status === "pending_approval";

              return (
                <li key={proj.id}>
                  <button
                    type="button"
                    onClick={() => void select(proj.id)}
                    aria-label={proj.name}
                    aria-current={isActive ? "true" : undefined}
                    className={`flex w-full flex-col gap-0.5 rounded px-2 py-1.5 text-left text-xs transition-colors ${
                      isActive
                        ? "bg-primary font-medium text-primary-fg"
                        : "text-foreground hover:bg-muted-bg"
                    }`}
                  >
                    <span className="flex w-full items-center justify-between gap-2">
                      <span className="truncate">{collapsed ? proj.name.slice(0, 2) : proj.name}</span>
                      {!collapsed && (
                        <span className="flex shrink-0 items-center gap-1">
                          {needsApproval && <Badge tone="warning">Needs approval</Badge>}
                          <Badge tone={badge.tone}>{badge.label}</Badge>
                        </span>
                      )}
                    </span>
                    {!collapsed && (
                      <span className="truncate text-[10px] font-normal text-muted">
                        {folderBasename(proj.repo_path)}
                      </span>
                    )}
                  </button>
                </li>
              );
            })}
          </ul>
        </div>

        {activeProject && !collapsed && (
          <div
            data-testid="sidebar-project-details"
            className="space-y-2 rounded border border-border bg-raised p-2 text-xs"
          >
            <div className="text-[11px] font-semibold uppercase tracking-wider text-muted">
              Active project
            </div>
            <div
              data-testid="sidebar-folder-path"
              className="truncate font-mono text-[11px] text-foreground"
              title={activeProject.repo_path}
            >
              {activeProject.repo_path}
            </div>
            <div className="flex items-center justify-between text-[11px] text-muted">
              <span>Branch</span>
              <span data-testid="sidebar-branch" className="font-mono text-foreground">
                {activeProject.base_branch}
              </span>
            </div>
            <div className="space-y-1">
              <div className="text-[11px] text-muted">Model</div>
              <div
                data-testid="sidebar-model-summary"
                className="truncate font-mono text-[11px] text-foreground"
                title={model.label}
              >
                {model.label}
              </div>
            </div>
            <Button
              size="sm"
              variant="secondary"
              onClick={() => onOpenSettings?.("models")}
            >
              Configure models...
            </Button>
          </div>
        )}
      </div>

    </div>
  );
}

// ============================================================================
// TopBar Component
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
  onCommandResult?: (message: string) => void;
  onOpenSettings?: ((tab?: ShellSettingsTab) => void) | undefined;
}

export function TopBar({ onCommandResult, onOpenSettings }: TopBarProps): ReactElement {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const byProject = useRunStore((s) => s.byProject);
  const activeRun = activeProjectId ? byProject[activeProjectId] : null;
  const runState = activeRun?.runState ?? "IDLE";
  const badge = selectBadge(activeRun);

  const routesByProject = useSettingsStore((s) => s.routesByProject);
  const activeRoutes =
    activeProjectId !== null ? (routesByProject[activeProjectId] ?? {}) : {};
  const model = routeSummary(activeRoutes);

  const [loadingCommand, setLoadingCommand] = useState<string | null>(null);
  const [toastMessage, setToastMessage] = useState<string | null>(null);

  const currentModule = activeRun?.currentModuleId
    ? activeRun.modules.find((m) => m.id === activeRun.currentModuleId)
    : null;
  const moduleTitle = currentModule?.title ?? "No active module";

  const sendCommand = async (cmd: string, body?: Record<string, unknown>): Promise<void> => {
    if (!activeProjectId) return;
    setLoadingCommand(cmd);
    try {
      const res = await controlApi.send(activeProjectId, cmd, body);
      setToastMessage(res.message);
      onCommandResult?.(res.message);
    } finally {
      setLoadingCommand(null);
    }
  };

  const isStartResumeEnabled =
    runState === "IDLE" || runState === "PAUSED" || runState === "BLOCKED_INFRA";
  const isApproveEnabled = runState === "AWAITING_APPROVAL";
  const runningStates = new Set([
    "INCEPTION",
    "PREPARING",
    "DISPATCHED",
    "WORKING",
    "VERIFYING",
    "DIAGNOSING",
  ]);
  const isPauseEnabled = runningStates.has(runState);
  const isStopEnabled = runState !== "COMPLETED" && runState !== "ABORTED";

  const handleStartResume = (): void => {
    if (runState === "IDLE") {
      void sendCommand("start");
    } else {
      void sendCommand("resume");
    }
  };

  const handleToggleAutoPilot = (): void => {
    const nextState = !activeRun?.autoPilot;
    if (nextState) {
      void sendCommand("toggle_auto_pilot", { enabled: true, confirm: true });
    } else {
      void sendCommand("toggle_auto_pilot", { enabled: false });
    }
  };

  return (
    <div
      data-tauri-drag-region=""
      className="agy-titlebar-drag flex h-full min-w-0 items-center justify-between gap-1.5 bg-gradient-to-r from-primary/[0.06] via-transparent to-transparent px-2"
    >
      <div
        data-tauri-drag-region=""
        className="flex min-w-0 flex-1 items-center gap-1.5"
      >
        <span
          aria-hidden="true"
          title="Gladron Core"
          className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded border border-primary/50 bg-primary/15 text-[10px] font-bold tracking-tight text-primary shadow-[0_0_8px_var(--accent-glow)]"
        >
          G
        </span>
        <Badge tone={badge.tone} className="shrink-0 whitespace-nowrap">
          {badge.label}
        </Badge>
        <span
          className="min-w-0 max-w-[160px] truncate text-xs font-semibold text-foreground"
          title={moduleTitle}
        >
          {moduleTitle}
        </span>
      </div>

      <div className="flex shrink-0 items-center gap-1.5">
        <button
          type="button"
          data-testid="model-pill"
          aria-label="Configure models"
          title="Configure models in Settings"
          onClick={() => onOpenSettings?.("models")}
          className="agy-titlebar-nodrag max-w-[180px] shrink-0 cursor-pointer truncate whitespace-nowrap rounded border border-border bg-muted-bg px-2 py-0.5 font-mono text-[11px] text-foreground transition-colors hover:border-primary focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          {model.label}
        </button>

        <div
          title="Autonomy mode is set during project inception"
          className="hidden shrink-0 cursor-help whitespace-nowrap rounded border border-border bg-muted-bg px-2 py-0.5 text-[11px] text-muted 2xl:inline-block"
        >
          Autonomy: Collaborative Partner
        </div>

        <Button
          size="sm"
          variant={activeRun?.autoPilot ? "primary" : "secondary"}
          role="switch"
          aria-checked={Boolean(activeRun?.autoPilot)}
          confirm={
            !activeRun?.autoPilot
              ? {
                  title: "Enable Auto-Pilot",
                  body: "Auto-pilot continues to the next module automatically after each pass. It never continues past a halted module or a failed gate. Enable?",
                }
              : undefined
          }
          onClick={handleToggleAutoPilot}
          className="agy-titlebar-nodrag shrink-0 whitespace-nowrap px-2! py-0.5! gap-1! text-[11px]!"
        >
          Auto-pilot
        </Button>
      </div>

      <div className="flex shrink-0 items-center gap-1.5">
        <Button
          size="sm"
          variant="primary"
          icon={<Play size={12} aria-hidden="true" />}
          disabled={!isStartResumeEnabled}
          loading={loadingCommand === "start" || loadingCommand === "resume"}
          onClick={handleStartResume}
          className="agy-titlebar-nodrag shrink-0 whitespace-nowrap px-2! py-0.5! gap-1! text-[11px]!"
        >
          Start / Resume
        </Button>

        <Button
          size="sm"
          variant="secondary"
          icon={<SkipForward size={12} aria-hidden="true" />}
          disabled={!isApproveEnabled}
          loading={loadingCommand === "approve"}
          onClick={() => void sendCommand("approve")}
          className="agy-titlebar-nodrag shrink-0 whitespace-nowrap px-2! py-0.5! gap-1! text-[11px]!"
        >
          Approve & next
        </Button>

        <Button
          size="sm"
          variant="secondary"
          icon={<Pause size={12} aria-hidden="true" />}
          disabled={!isPauseEnabled}
          loading={loadingCommand === "pause"}
          onClick={() => void sendCommand("pause")}
          className="agy-titlebar-nodrag shrink-0 whitespace-nowrap px-2! py-0.5! gap-1! text-[11px]!"
        >
          Pause
        </Button>

        <Button
          size="sm"
          variant="danger"
          icon={<OctagonX size={12} aria-hidden="true" />}
          disabled={!isStopEnabled}
          loading={loadingCommand === "abort"}
          confirm={{
            title: "Emergency Stop",
            body: "Are you sure you want to abort the current run?",
          }}
          onClick={() => void sendCommand("abort")}
          className="agy-titlebar-nodrag shrink-0 whitespace-nowrap px-2! py-0.5! gap-1! text-[11px]!"
        >
          Emergency stop
        </Button>

        <div
          role="status"
          aria-live="polite"
          className={
            toastMessage
              ? "max-w-[120px] shrink-0 truncate px-1 text-[11px] font-medium text-primary"
              : "sr-only"
          }
        >
          {toastMessage}
        </div>

        <div
          data-testid="window-controls"
          className="agy-titlebar-nodrag ml-0.5 flex shrink-0 items-center gap-0.5 border-l border-border pl-1.5"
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
    </div>
  );
}

// ============================================================================
// StatusBar Component
// ============================================================================

export function StatusBar(): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const activeProject = projects.find((project) => project.id === activeProjectId) ?? null;
  const activeRun = useRunStore((s) =>
    activeProjectId ? s.byProject[activeProjectId] : null,
  );
  const routesByProject = useSettingsStore((s) => s.routesByProject);
  const catalog = useSettingsStore((s) => s.catalog);
  const sessionStatus = useSessionStore((s) => s.status);
  const wsStatus = useSessionStore((s) => s.wsStatus);

  const activeRoutes =
    activeProjectId !== null ? (routesByProject[activeProjectId] ?? {}) : {};
  const model = routeSummary(activeRoutes);
  const primaryRoute = activeRoutes["chat"] ?? Object.values(activeRoutes)[0];
  const providerId = primaryRoute?.provider ?? null;
  const providerBrand = catalog?.brands.find((brand) => brand.id === providerId);
  const remoteProvider =
    providerId !== null && providerId !== "ollama" && providerBrand?.local !== true
      ? (providerBrand?.label ?? providerId)
      : null;

  const connection =
    sessionStatus !== "ready"
      ? sessionStatus.replaceAll("_", " ")
      : wsStatus === "open"
        ? "Connected"
        : wsStatus === "connecting"
          ? "Connecting"
          : "Disconnected";

  return (
    <div className="flex h-full items-center gap-4 px-3 text-[11px] text-muted">
      <span data-testid="status-project" className="font-medium text-foreground">
        {activeProject?.name ?? "No project"}
      </span>
      <span data-testid="status-branch" className="font-mono">
        {activeProject?.base_branch ?? "\u2014"}
      </span>
      <span data-testid="status-run-state">
        {activeRun?.runState ?? "IDLE"}
      </span>
      <span data-testid="status-model" className="truncate font-mono">
        {model.label}
      </span>
      <span className="ml-auto flex items-center gap-3">
        <span data-testid="status-local">Local backend</span>
        {remoteProvider && (
          <span data-testid="status-remote">Remote LLM: {remoteProvider}</span>
        )}
        <span
          data-testid="status-connection"
          className={connection === "Connected" ? "text-success" : "text-muted"}
        >
          Backend: {connection}
        </span>
      </span>
    </div>
  );
}

