/**
 * Core application shell components: Layout with draggable splitter, Sidebar with project & chat list,
 * TopBar with action command matrix, model selector, and toast notifications.
 */

import {
  useRef,
  useState,
  type KeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactElement,
  type ReactNode,
} from "react";

import { control as controlApi } from "../../api/endpoints";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { selectBadge, useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import { Badge, Button } from "../ui/primitives";
import { Modal } from "../ui/primitives2";

// ============================================================================
// Layout Component
// ============================================================================

export interface LayoutProps {
  sidebar: ReactNode;
  topBar: ReactNode;
  children: ReactNode;
  dock?: ReactNode;
  sidebarCollapsed?: boolean;
  onToggleSidebar?: () => void;
}

export function Layout({
  sidebar,
  topBar,
  children,
  dock,
  sidebarCollapsed = false,
  onToggleSidebar,
}: LayoutProps): ReactElement {
  const [dockHeight, setDockHeight] = useState<number>(200);
  const isDraggingRef = useRef<boolean>(false);
  const startYRef = useRef<number>(0);
  const startHeightRef = useRef<number>(200);

  const minDockHeight = 60;
  const maxDockHeight = 600;

  const handlePointerDown = (e: ReactPointerEvent<HTMLDivElement>): void => {
    isDraggingRef.current = true;
    startYRef.current = e.clientY;
    startHeightRef.current = dockHeight;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  };

  const handlePointerMove = (e: ReactPointerEvent<HTMLDivElement>): void => {
    if (!isDraggingRef.current) return;
    const deltaY = startYRef.current - e.clientY;
    const nextHeight = Math.max(
      minDockHeight,
      Math.min(maxDockHeight, startHeightRef.current + deltaY),
    );
    setDockHeight(nextHeight);
  };

  const handlePointerUp = (e: ReactPointerEvent<HTMLDivElement>): void => {
    if (isDraggingRef.current) {
      isDraggingRef.current = false;
      try {
        (e.currentTarget as HTMLElement).releasePointerCapture(e.pointerId);
      } catch {
        // Pointer capture release fallback
      }
    }
  };

  const handleSplitterKeyDown = (e: KeyboardEvent<HTMLDivElement>): void => {
    if (e.key === "ArrowUp") {
      e.preventDefault();
      setDockHeight((prev) => Math.min(maxDockHeight, prev + 20));
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      setDockHeight((prev) => Math.max(minDockHeight, prev - 20));
    }
  };

  const sidebarWidth = sidebarCollapsed ? "56px" : "260px";

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-background text-foreground">
      {/* Skip to Content link for keyboard accessibility */}
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-50 focus:rounded focus:bg-primary focus:px-4 focus:py-2 focus:text-white focus:outline-none"
      >
        Skip to content
      </a>

      {/* Sidebar Column */}
      <aside
        style={{ width: sidebarWidth }}
        className="flex flex-col border-r border-border bg-card transition-all duration-150 ease-in-out"
        aria-label="Application Sidebar"
      >
        <div className="flex h-12 items-center justify-between border-b border-border px-3">
          {!sidebarCollapsed && (
            <h1 className="text-sm font-bold tracking-tight text-foreground truncate">
              Gladron Core
            </h1>
          )}
          <button
            type="button"
            onClick={onToggleSidebar}
            aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
            className="flex h-8 w-8 items-center justify-center rounded text-muted hover:bg-muted-bg hover:text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
          >
            {sidebarCollapsed ? "»" : "«"}
          </button>
        </div>
        <div className="flex-1 overflow-y-auto">{sidebar}</div>
      </aside>

      {/* Main Column */}
      <div className="flex flex-1 flex-col overflow-hidden">
        {/* Top Header */}
        <header className="border-b border-border bg-card">{topBar}</header>

        {/* Tab Content Area */}
        <main
          id="main-content"
          role="main"
          tabIndex={-1}
          className="flex-1 overflow-y-auto p-4 focus:outline-none"
        >
          {children}
        </main>

        {/* Bottom Dock with Draggable Splitter */}
        {dock && (
          <section
            style={{ height: `${dockHeight}px` }}
            className="flex flex-col border-t border-border bg-card"
            aria-label="Bottom dock panel"
          >
            {/* eslint-disable jsx-a11y/no-noninteractive-element-interactions, jsx-a11y/no-noninteractive-tabindex */}
            <div
              role="separator"
              tabIndex={0}
              aria-orientation="horizontal"
              aria-label="Resize dock"
              aria-valuenow={dockHeight}
              aria-valuemin={minDockHeight}
              aria-valuemax={maxDockHeight}
              onPointerDown={handlePointerDown}
              onPointerMove={handlePointerMove}
              onPointerUp={handlePointerUp}
              onPointerCancel={handlePointerUp}
              onKeyDown={handleSplitterKeyDown}
              className="h-2 w-full cursor-row-resize bg-muted-bg transition-colors hover:bg-primary focus:bg-primary focus:outline-none"
            />
            {/* eslint-enable jsx-a11y/no-noninteractive-element-interactions, jsx-a11y/no-noninteractive-tabindex */}
            <div className="flex-1 overflow-auto p-2">{dock}</div>
          </section>
        )}
      </div>
    </div>
  );
}

// ============================================================================
// Sidebar Component
// ============================================================================

export interface ChatSession {
  id: string;
  projectId: string;
  title: string;
  provider: string;
  model: string;
}

export interface SidebarProps {
  collapsed?: boolean;
}

export function Sidebar({ collapsed = false }: SidebarProps): ReactElement {
  const { projects, activeProjectId, select, create } = useProjectsStore();
  const byProject = useRunStore((s) => s.byProject);
  const startInception = usePlanningStore((s) => s.startInception);

  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardName, setWizardName] = useState("");
  const [wizardRepoPath, setWizardRepoPath] = useState("");
  const [wizardBranch, setWizardBranch] = useState("master");
  const [wizardSubmitting, setWizardSubmitting] = useState(false);

  // In-memory chat sessions per project with visible note per specification
  const [chatSessions, setChatSessions] = useState<ChatSession[]>([
    {
      id: "session-1",
      projectId: "default",
      title: "Main Thread",
      provider: "anthropic",
      model: "claude-3-5-sonnet",
    },
  ]);
  const [activeSessionId, setActiveSessionId] = useState("session-1");

  const handleCreateProject = async (): Promise<void> => {
    if (!wizardName || !wizardRepoPath) return;
    setWizardSubmitting(true);
    try {
      const created = await create({
        name: wizardName,
        repo_path: wizardRepoPath,
        base_branch: wizardBranch || "master",
      });
      await startInception(created.id, { spec: wizardName });
      setWizardOpen(false);
      setWizardName("");
      setWizardRepoPath("");
    } finally {
      setWizardSubmitting(false);
    }
  };

  const handleAddSession = (): void => {
    const id = `session-${Date.now()}`;
    const newSession: ChatSession = {
      id,
      projectId: activeProjectId ?? "default",
      title: `Session ${chatSessions.length + 1}`,
      provider: "anthropic",
      model: "claude-3-5-sonnet",
    };
    setChatSessions((prev) => [...prev, newSession]);
    setActiveSessionId(id);
  };

  const projectSessions = chatSessions.filter(
    (s) => s.projectId === (activeProjectId ?? "default") || s.projectId === "default",
  );

  return (
    <div className="flex h-full flex-col justify-between p-2">
      {/* Project Selection List */}
      <div className="space-y-4">
        <div>
          <div className="flex items-center justify-between pb-2">
            {!collapsed && (
              <span className="text-xs font-semibold text-muted uppercase tracking-wider">
                Projects
              </span>
            )}
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setWizardOpen(true)}
              aria-label="New project"
            >
              +
            </Button>
          </div>

          <ul className="space-y-1" aria-label="Projects">
            {projects.map((proj) => {
              const isActive = proj.id === activeProjectId;
              const run = byProject[proj.id];
              const badge = selectBadge(run);

              return (
                <li key={proj.id}>
                  <button
                    type="button"
                    onClick={() => void select(proj.id)}
                    aria-current={isActive ? "true" : undefined}
                    className={`flex w-full items-center justify-between rounded px-2 py-1.5 text-xs text-left transition-colors ${
                      isActive
                        ? "bg-primary text-white font-medium"
                        : "hover:bg-muted-bg text-foreground"
                    }`}
                  >
                    <span className="truncate">{collapsed ? proj.name.slice(0, 2) : proj.name}</span>
                    {!collapsed && <Badge tone={badge.tone}>{badge.label}</Badge>}
                  </button>
                </li>
              );
            })}
          </ul>
        </div>

        {/* Chat Sessions List */}
        <div>
          <div className="flex items-center justify-between pb-2">
            {!collapsed && (
              <span className="text-xs font-semibold text-muted uppercase tracking-wider">
                Chat Sessions
              </span>
            )}
            <Button
              size="sm"
              variant="ghost"
              onClick={handleAddSession}
              aria-label="New chat session"
            >
              +
            </Button>
          </div>

          {!collapsed && (
            <div className="mb-2 rounded bg-muted-bg px-2 py-1 text-[11px] text-muted">
              sessions are not persisted yet
            </div>
          )}

          <ul className="space-y-1" aria-label="Chat sessions">
            {projectSessions.map((session) => {
              const isSessionActive = session.id === activeSessionId;
              return (
                <li key={session.id}>
                  <button
                    type="button"
                    onClick={() => setActiveSessionId(session.id)}
                    aria-current={isSessionActive ? "true" : undefined}
                    className={`flex w-full flex-col rounded px-2 py-1 text-xs text-left transition-colors ${
                      isSessionActive
                        ? "bg-muted-bg font-semibold text-foreground"
                        : "hover:bg-muted-bg/50 text-muted"
                    }`}
                  >
                    <span className="truncate">{session.title}</span>
                    {!collapsed && (
                      <span className="text-[10px] text-muted">
                        {session.provider} / {session.model}
                      </span>
                    )}
                  </button>
                </li>
              );
            })}
          </ul>
        </div>
      </div>

      {/* New Project Wizard Modal */}
      <Modal
        open={wizardOpen}
        title="Create New Project"
        onClose={() => setWizardOpen(false)}
        footer={
          <div className="flex justify-end gap-2">
            <Button variant="secondary" onClick={() => setWizardOpen(false)}>
              Cancel
            </Button>
            <Button
              variant="primary"
              loading={wizardSubmitting}
              onClick={() => void handleCreateProject()}
            >
              Create & Start
            </Button>
          </div>
        }
      >
        <div className="space-y-3 p-1">
          <div>
            <label htmlFor="wizard-name" className="block text-xs font-medium text-foreground pb-1">
              Project Name
            </label>
            <input
              id="wizard-name"
              name="name"
              type="text"
              value={wizardName}
              onChange={(e) => setWizardName(e.target.value)}
              className="w-full rounded border border-border bg-card px-2 py-1 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
              placeholder="e.g. Acme Web"
              required
            />
          </div>
          <div>
            <label htmlFor="wizard-repo-path" className="block text-xs font-medium text-foreground pb-1">
              Repository Path
            </label>
            <input
              id="wizard-repo-path"
              name="repo_path"
              type="text"
              value={wizardRepoPath}
              onChange={(e) => setWizardRepoPath(e.target.value)}
              className="w-full rounded border border-border bg-card px-2 py-1 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
              placeholder="e.g. C:/repos/acme"
              required
            />
          </div>
          <div>
            <label htmlFor="wizard-branch" className="block text-xs font-medium text-foreground pb-1">
              Base Branch
            </label>
            <input
              id="wizard-branch"
              name="base_branch"
              type="text"
              value={wizardBranch}
              onChange={(e) => setWizardBranch(e.target.value)}
              className="w-full rounded border border-border bg-card px-2 py-1 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
              placeholder="master"
            />
          </div>
        </div>
      </Modal>
    </div>
  );
}

// ============================================================================
// TopBar Component
// ============================================================================

export interface TopBarProps {
  onCommandResult?: (message: string) => void;
}

export function TopBar({ onCommandResult }: TopBarProps): ReactElement {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const byProject = useRunStore((s) => s.byProject);
  const activeRun = activeProjectId ? byProject[activeProjectId] : null;
  const runState = activeRun?.runState ?? "IDLE";
  const badge = selectBadge(activeRun);

  const { models, loadModels } = useSettingsStore();
  const [selectedModel, setSelectedModel] = useState("claude-3-5-sonnet");
  const [loadingCommand, setLoadingCommand] = useState<string | null>(null);
  const [toastMessage, setToastMessage] = useState<string | null>(null);

  // Active module
  const currentModule = activeRun?.currentModuleId
    ? activeRun.modules.find((m) => m.id === activeRun.currentModuleId)
    : null;
  const moduleTitle = currentModule?.title ?? "No active module";

  // Check if model has privacy tag (free tier or models flagged with free_tier_may_train)
  const isFreeTierTraining =
    selectedModel.includes("free") ||
    selectedModel.includes("preview") ||
    selectedModel.includes("haiku") ||
    selectedModel.includes("train");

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

  // Button Enablement Matrix according to spec:
  // Start/Resume: enabled in IDLE (sends start) and PAUSED / BLOCKED_INFRA (sends resume)
  const isStartResumeEnabled =
    runState === "IDLE" || runState === "PAUSED" || runState === "BLOCKED_INFRA";

  // Approve & next: enabled ONLY in AWAITING_APPROVAL
  const isApproveEnabled = runState === "AWAITING_APPROVAL";

  // Pause: enabled in running states
  const runningStates = new Set([
    "INCEPTION",
    "PREPARING",
    "DISPATCHED",
    "WORKING",
    "VERIFYING",
    "DIAGNOSING",
  ]);
  const isPauseEnabled = runningStates.has(runState);

  // Emergency stop: enabled in any non-terminal state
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
      // Enabling requires confirm dialog per specification
      void sendCommand("toggle_auto_pilot", { enabled: true, confirm: true });
    } else {
      void sendCommand("toggle_auto_pilot", { enabled: false });
    }
  };

  return (
    <div className="flex h-12 items-center justify-between px-4">
      {/* Left: State Badge & Active Module */}
      <div className="flex items-center gap-3">
        <Badge tone={badge.tone}>{badge.label}</Badge>
        <span className="text-xs font-semibold text-foreground truncate max-w-[200px]" title={moduleTitle}>
          {moduleTitle}
        </span>
      </div>

      {/* Middle: Model Selector & Autonomy Mode */}
      <div className="flex items-center gap-3">
        {/* Model Selector */}
        <div className="flex items-center gap-1.5">
          <label htmlFor="model-selector" className="sr-only">
            Model & Provider
          </label>
          <select
            id="model-selector"
            aria-label="Model & Provider"
            value={selectedModel}
            onChange={(e) => setSelectedModel(e.target.value)}
            className="rounded border border-border bg-card px-2 py-1 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
          >
            <optgroup label="Anthropic">
              <option value="claude-3-5-sonnet">Claude 3.5 Sonnet</option>
              <option value="claude-3-haiku">Claude 3 Haiku (free_tier_may_train)</option>
            </optgroup>
            <optgroup label="OpenAI">
              <option value="gpt-4o">GPT-4o</option>
              <option value="gpt-4o-mini">GPT-4o Mini</option>
            </optgroup>
            {models.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => void loadModels()}
            aria-label="Refresh models"
            className="p-1 text-muted hover:text-foreground focus:outline-none"
          >
            ↻
          </button>
          {isFreeTierTraining && <Badge tone="warning">Training Opt-in</Badge>}
        </div>

        {/* Autonomy Mode Selector (Read-only with tooltip explaining inception configuration) */}
        <div
          title="Autonomy mode is set during project inception"
          className="rounded border border-border bg-muted-bg px-2 py-1 text-xs text-muted cursor-help"
        >
          Autonomy: Collaborative Partner
        </div>

        {/* Auto-Pilot Toggle Button */}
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
        >
          Auto-pilot
        </Button>
      </div>

      {/* Right: Execution Action Buttons & Toast */}
      <div className="flex items-center gap-2">
        <Button
          size="sm"
          variant="primary"
          disabled={!isStartResumeEnabled}
          loading={loadingCommand === "start" || loadingCommand === "resume"}
          onClick={handleStartResume}
        >
          ▶ Start / Resume
        </Button>

        <Button
          size="sm"
          variant="secondary"
          disabled={!isApproveEnabled}
          loading={loadingCommand === "approve"}
          onClick={() => void sendCommand("approve")}
        >
          ⏭ Approve & next
        </Button>

        <Button
          size="sm"
          variant="secondary"
          disabled={!isPauseEnabled}
          loading={loadingCommand === "pause"}
          onClick={() => void sendCommand("pause")}
        >
          ⏸ Pause
        </Button>

        <Button
          size="sm"
          variant="danger"
          disabled={!isStopEnabled}
          loading={loadingCommand === "abort"}
          confirm={{
            title: "Emergency Stop",
            body: "Are you sure you want to abort the current run?",
          }}
          onClick={() => void sendCommand("abort")}
        >
          🛑 Emergency stop
        </Button>

        {/* Toast Region */}
        <div
          role="status"
          aria-live="polite"
          className="text-xs font-medium text-primary px-2"
        >
          {toastMessage}
        </div>
      </div>
    </div>
  );
}
