/**
 * Main application component bootstrapping the session and rendering Layout with screen tabs,
 * bottom telemetry dock, triage overlay, override banner, settings modal, and onboarding.
 */

import { lazy, Suspense, useEffect, useState, type ReactElement } from "react";

import { control as controlApi } from "./api/endpoints";
import { logUiEvent } from "./api/uiLogger";
import { ChatPane } from "./components/chat/ChatPane";
import { PlanReview } from "./components/chat/PlanReview";
import { InceptionWizard } from "./components/inception/InceptionWizard";
import { ProjectHub } from "./components/project/ProjectHub";
import { MiniWidget, Onboarding, SettingsModal } from "./components/settings/SettingsModal";
import {
  ActivityBar,
  Layout,
  Sidebar,
  StatusBar,
  TopBar,
  type ActivityView,
  type ShellSettingsTab,
} from "./components/shell/shell";
import { TelemetryDock } from "./components/telemetry/telemetry";
import { isHaltedState, OverrideBanner, TriageConsole } from "./components/triage/TriageConsole";
import { Card, ErrorBoundary } from "./components/ui/primitives";
import { CommandPalette, type CommandItem } from "./components/ui/primitives2";
import { useChatsStore } from "./store/chats";
import { useProjectsStore } from "./store/projects";
import { useRunStore } from "./store/run";
import { useSessionStore } from "./store/session";
import { useSettingsStore } from "./store/settings";

const Inspector = lazy(() =>
  import("./components/inspector/Inspector").then((module) => ({
    default: module.Inspector,
  })),
);
const BrainView = lazy(() =>
  import("./components/brain/BrainView").then((module) => ({
    default: module.BrainView,
  })),
);
const CodeMapView = lazy(() =>
  import("./components/insight/InsightView").then((module) => ({
    default: module.CodeMapView,
  })),
);
const RadarView = lazy(() =>
  import("./components/insight/InsightView").then((module) => ({
    default: module.RadarView,
  })),
);
const CostView = lazy(() =>
  import("./components/insight/InsightView").then((module) => ({
    default: module.CostView,
  })),
);
const PipelineView = lazy(() =>
  import("./components/pipeline/PipelineView").then((module) => ({
    default: module.PipelineView,
  })),
);

function ViewSkeleton(): ReactElement {
  return (
    <div
      data-testid="view-skeleton"
      role="status"
      className="animate-pulse p-4 text-xs text-muted"
    >
      Loading view…
    </div>
  );
}

export type TabId = "chat" | "pipeline" | "brain" | "codemap" | "radar" | "cost";

export function App(): ReactElement {
  const isMini = typeof window !== "undefined" && window.location.pathname === "/mini";

  const { status, bootstrap, connectStream } = useSessionStore();
  const { projects, activeProjectId, select } = useProjectsStore();
  const byProject = useRunStore((s) => s.byProject);

  const [activeView, setActiveView] = useState<ActivityView>("chat");
  const [chatSubTab, setChatSubTab] = useState<"conversation" | "plan" | "inception">(
    "conversation",
  );
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(false);
  const [settingsOpen, setSettingsOpen] = useState<boolean>(false);
  const [settingsTab, setSettingsTab] = useState<ShellSettingsTab>("providers");
  const [onboardingDismissed, setOnboardingDismissed] = useState<boolean>(false);
  const [isOnboardingActive, setIsOnboardingActive] = useState<boolean | null>(null);
  const [dismissedHaltedState, setDismissedHaltedState] = useState<string | null>(null);
  const [inspectorModuleId, setInspectorModuleId] = useState<string | null>(null);

  const activeRun = activeProjectId ? byProject[activeProjectId] : null;
  const runState = activeRun?.runState ?? "IDLE";

  const openSettings = (tab?: ShellSettingsTab): void => {
    const resolvedTab = tab ?? "providers";
    setSettingsTab(resolvedTab);
    setSettingsOpen(true);
    logUiEvent({
      category: "app.settings",
      level: "INFO",
      component: "App",
      message: `Opened settings modal (${resolvedTab})`,
      detail: { tab: resolvedTab, project_id: activeProjectId },
    });
  };

  const closeSettings = (): void => {
    setSettingsOpen(false);
    logUiEvent({
      category: "app.settings",
      level: "INFO",
      component: "App",
      message: `Closed settings modal (${settingsTab})`,
      detail: { tab: settingsTab, project_id: activeProjectId },
    });
  };

  const handleSelectChatSubTab = (
    subTab: "conversation" | "plan" | "inception",
  ): void => {
    setChatSubTab(subTab);
    logUiEvent({
      category: "app.subtab",
      level: "INFO",
      component: "App",
      message: `Switched chat workspace sub-tab to ${subTab}`,
      detail: { subtab: subTab, project_id: activeProjectId },
    });
  };

  const handleSelectView = (view: ActivityView): void => {
    if (view === "explorer") {
      setSidebarCollapsed(false);
    }
    setActiveView(view);
  };

  // 1. Boot session on mount if booting
  useEffect(() => {
    if (!isMini && useSessionStore.getState().status === "booting") {
      void bootstrap();
    }
  }, [bootstrap, isMini]);

  // 2. Connect streaming WebSocket and load initial project/vault data once ready
  useEffect(() => {
    if (!isMini && status === "ready") {
      void connectStream();
      void Promise.all([
        useProjectsStore.getState().load(),
        useSettingsStore.getState().loadVault(),
      ]).then(() => {
        const projs = useProjectsStore.getState().projects;
        const keys = useSettingsStore.getState().vaultKeys;
        const first = projs[0];
        if (first && !useProjectsStore.getState().activeProjectId) {
          void useProjectsStore.getState().select(first.id);
        }
        if (projs.length === 0 && !keys.some((k) => k.hasValue)) {
          setIsOnboardingActive(true);
        } else {
          setIsOnboardingActive(false);
        }
      });
    }
  }, [status, connectStream, isMini]);

  // 3. Per-project data: load routes, usage, chats, and analysis exactly once per switch.
  useEffect(() => {
    if (!activeProjectId) {
      return;
    }
    void useSettingsStore.getState().loadRoutes(activeProjectId);
    void useSettingsStore.getState().loadUsage(activeProjectId);
    void useChatsStore.getState().load(activeProjectId).catch(() => undefined);
    void useProjectsStore.getState().loadAnalysis(activeProjectId).catch(() => undefined);
  }, [activeProjectId]);

  // Render MiniWidget on /mini route before the shell
  if (isMini) {
    return <MiniWidget />;
  }

  // Full-Screen Authentication and Network States
  if (status === "booting") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background p-6">
        <h1 className="sr-only">Gladron Core</h1>
        <div role="status" aria-label="Loading session" className="text-sm font-medium text-muted">
          Connecting to Gladron Core...
        </div>
      </main>
    );
  }

  if (status === "needs_token") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background p-6">
        <h1 className="sr-only">Gladron Core</h1>
        <Card className="max-w-md p-6 text-center shadow-lg">
          <p className="text-xl font-bold text-foreground">Gladron Core</p>
          <p className="mt-3 text-sm text-muted">
            Start Gladron from the launcher; the panel receives its access token automatically.
          </p>
        </Card>
      </main>
    );
  }

  if (status === "unauthorized") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background p-6">
        <h1 className="sr-only">Gladron Core</h1>
        <Card className="max-w-md p-6 text-center shadow-lg border-danger">
          <p className="text-xl font-bold text-danger">Gladron Core</p>
          <p className="mt-2 text-sm font-semibold text-foreground">Access Token Unauthorized</p>
          <p className="mt-2 text-xs text-muted">
            The provided authentication token is invalid or has expired. Please restart the session.
          </p>
        </Card>
      </main>
    );
  }

  if (status === "offline") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background p-6">
        <h1 className="sr-only">Gladron Core</h1>
        <Card className="max-w-md p-6 text-center shadow-lg border-warning">
          <p className="text-xl font-bold text-warning">Gladron Core</p>
          <p className="mt-2 text-sm font-semibold text-foreground">Backend Service Offline</p>
          <p className="mt-2 text-xs text-muted">
            Unable to connect to the backend server. Verify the local daemon process is active.
          </p>
        </Card>
      </main>
    );
  }

  // Register command palette items
  const paletteCommands: CommandItem[] = [
    {
      id: "switch-chat",
      title: "Switch to Chat",
      hint: "Screen",
      run: () => setActiveView("chat"),
      keywords: ["chat", "conversation", "inception", "plan"],
    },
    {
      id: "switch-pipeline",
      title: "Switch to Pipeline",
      hint: "Screen",
      run: () => setActiveView("pipeline"),
      keywords: ["pipeline", "gates", "verification", "dag"],
    },
    {
      id: "switch-brain",
      title: "Switch to Brain",
      hint: "Screen",
      run: () => setActiveView("brain"),
      keywords: ["brain", "rules", "decisions", "adr", "proposals"],
    },
    {
      id: "switch-codemap",
      title: "Switch to Codemap",
      hint: "Screen",
      run: () => setActiveView("codemap"),
      keywords: ["codemap", "graph", "symbols"],
    },
    {
      id: "switch-radar",
      title: "Switch to Radar",
      hint: "Screen",
      run: () => setActiveView("radar"),
      keywords: ["radar", "dependencies", "tech-lock"],
    },
    {
      id: "switch-cost",
      title: "Switch to Cost",
      hint: "Screen",
      run: () => setActiveView("cost"),
      keywords: ["cost", "budget", "tokens"],
    },
    {
      id: "toggle-sidebar",
      title: "Toggle Sidebar",
      hint: "View",
      run: () => setSidebarCollapsed((prev) => !prev),
      keywords: ["sidebar", "collapse", "expand"],
    },
    {
      id: "open-settings",
      title: "Open Settings",
      hint: "Settings",
      run: () => openSettings(),
      keywords: ["settings", "preferences", "keys", "providers", "models"],
    },
    {
      id: "open-onboarding",
      title: "Open Onboarding",
      hint: "Wizard",
      run: () => {
        setOnboardingDismissed(false);
        setIsOnboardingActive(true);
      },
      keywords: ["onboarding", "wizard", "setup"],
    },
    {
      id: "start-resume",
      title: "Start / Resume Run",
      hint: "Control",
      run: () => {
        if (activeProjectId) {
          if (runState === "IDLE") {
            void controlApi.send(activeProjectId, "start");
          } else {
            void controlApi.send(activeProjectId, "resume");
          }
        }
      },
      keywords: ["start", "resume", "run"],
    },
    {
      id: "pause-run",
      title: "Pause Execution",
      hint: "Control",
      run: () => {
        if (activeProjectId) {
          void controlApi.send(activeProjectId, "pause");
        }
      },
      keywords: ["pause", "stop"],
    },
    {
      id: "approve-run",
      title: "Approve Module",
      hint: "Control",
      run: () => {
        if (activeProjectId) {
          void controlApi.send(activeProjectId, "approve");
        }
      },
      keywords: ["approve", "next"],
    },
    {
      id: "abort-run",
      title: "Emergency Stop",
      hint: "Control",
      run: () => {
        if (activeProjectId) {
          void controlApi.send(activeProjectId, "abort");
        }
      },
      keywords: ["abort", "emergency", "stop"],
    },
    {
      id: "new-project",
      title: "New Project",
      hint: "Project",
      run: () => {
        void useProjectsStore.getState().select(null);
        setActiveView("explorer");
      },
      keywords: ["new", "project", "create", "folder"],
    },
    {
      id: "new-chat",
      title: "New Chat",
      hint: "Chat",
      run: () => {
        const pid = useProjectsStore.getState().activeProjectId;
        if (pid) {
          void useChatsStore.getState().create(pid);
          setActiveView("chat");
          setChatSubTab("conversation");
        }
      },
      keywords: ["chat", "new", "conversation"],
    },
    {
      id: "sync-models",
      title: "Sync Models",
      hint: "Models",
      run: () => {
        void useSettingsStore.getState().syncModels();
      },
      keywords: ["models", "sync", "catalog"],
    },
    {
      id: "open-project-models",
      title: "Open Project Models",
      hint: "Settings",
      run: () => openSettings("models"),
      keywords: ["models", "routes", "fallback"],
    },
    ...projects.map((proj) => ({
      id: `select-proj-${proj.id}`,
      title: `Select Project: ${proj.name}`,
      hint: "Project",
      run: () => {
        void select(proj.id);
      },
      keywords: [proj.name, "project"],
    })),
  ];

  // Check if onboarding is applicable: no vault keys set and no projects yet
  const showOnboarding = Boolean(isOnboardingActive && !onboardingDismissed);
  const contentView: TabId = activeView === "explorer" ? "chat" : activeView;

  const showTriageOverlay =
    isHaltedState(runState) && dismissedHaltedState !== runState;

  return (
    <>
      <h1 className="sr-only">Gladron Core</h1>
      <Layout
        activityBar={
          <ActivityBar
            activeView={activeView}
            onSelect={handleSelectView}
            onOpenSettings={() => openSettings()}
            disableProjectViews={activeProjectId === null}
          />
        }
        sidebar={<Sidebar collapsed={sidebarCollapsed} onOpenSettings={openSettings} />}
        topBar={<TopBar onOpenSettings={openSettings} />}
        panel={<TelemetryDock projectId={activeProjectId} />}
        statusBar={<StatusBar />}
        sidebarCollapsed={sidebarCollapsed}
        onToggleSidebar={() => setSidebarCollapsed((prev) => !prev)}
      >
        {/* Override banner in top area */}
        <OverrideBanner
          projectId={activeProjectId ?? undefined}
          active={Boolean(activeRun?.pause && (activeRun.pause as { reason?: string }).reason === "manual_override")}
        />

        {showOnboarding ? (
          <div className="p-6 max-w-4xl mx-auto">
            <div className="flex justify-between items-center mb-4">
              <h2 className="text-lg font-bold text-foreground">Welcome to Gladron Core</h2>
              <button
                type="button"
                onClick={() => {
                  setIsOnboardingActive(false);
                  setOnboardingDismissed(true);
                }}
                className="text-xs text-muted hover:text-foreground underline"
              >
                Skip to Dashboard
              </button>
            </div>
            <Onboarding
              projectId={activeProjectId ?? undefined}
              onComplete={() => {
                setIsOnboardingActive(false);
                setOnboardingDismissed(true);
              }}
            />
          </div>
        ) : !activeProjectId ? (
          <ProjectHub />
        ) : (
          <div className="h-full">
            {contentView === "chat" && (
              <ErrorBoundary>
                <div className="flex h-full min-h-0 flex-col gap-3 p-3">
                  <h2 className="sr-only">Chat Screen</h2>
                  <div
                    role="tablist"
                    aria-label="Conversation workspace views"
                    data-testid="chat-workspace-subtabs"
                    className="flex shrink-0 items-center gap-1.5 border-b border-border pb-2"
                  >
                    {(
                      [
                        { id: "conversation", label: "Conversation" },
                        { id: "plan", label: "Plan Review" },
                        { id: "inception", label: "Project Inception" },
                      ] as const
                    ).map((sub) => {
                      const active = chatSubTab === sub.id;
                      return (
                        <button
                          key={sub.id}
                          type="button"
                          role="tab"
                          aria-selected={active}
                          data-testid={`subtab-${sub.id}`}
                          onClick={() => handleSelectChatSubTab(sub.id)}
                          className={`cursor-pointer rounded-md px-3 py-1.5 text-xs font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                            active
                              ? "border border-primary/50 bg-primary/15 text-foreground shadow-[0_0_8px_var(--accent-glow)]"
                              : "border border-transparent text-muted hover:bg-raised hover:text-foreground"
                          }`}
                        >
                          {sub.label}
                        </button>
                      );
                    })}
                  </div>

                  {chatSubTab === "conversation" && (
                    <ChatPane
                      projectId={activeProjectId}
                      onNavigateTab={(tab) => setActiveView(tab as ActivityView)}
                      onOpenSettings={openSettings}
                      className="flex-1 min-h-0"
                    />
                  )}
                  {chatSubTab === "plan" && (
                    <div className="flex-1 min-h-0 overflow-y-auto">
                      <PlanReview projectId={activeProjectId} />
                    </div>
                  )}
                  {chatSubTab === "inception" && (
                    <div className="flex-1 min-h-0 overflow-y-auto">
                      <InceptionWizard projectId={activeProjectId} />
                    </div>
                  )}
                </div>
              </ErrorBoundary>
            )}

            {contentView === "pipeline" && (
              <ErrorBoundary>
                <div className="space-y-6 p-4">
                  <h2 className="sr-only">Pipeline Screen</h2>
                  <Suspense fallback={<ViewSkeleton />}>
                    <PipelineView
                      projectId={activeProjectId}
                      onOpenInspector={(modId) => setInspectorModuleId(modId)}
                    />
                  </Suspense>
                  {inspectorModuleId && (
                    <div className="mt-4 rounded-lg border border-border bg-card p-4">
                      <div className="flex items-center justify-between pb-2 mb-2 border-b border-border">
                        <h3 className="text-sm font-semibold text-foreground">
                          Inspector: {inspectorModuleId}
                        </h3>
                        <button
                          type="button"
                          className="rounded border border-border px-2 py-1 text-xs text-foreground hover:bg-muted-bg"
                          onClick={() => setInspectorModuleId(null)}
                        >
                          Close Inspector
                        </button>
                      </div>
                      <Suspense fallback={<ViewSkeleton />}>
                        <Inspector
                          projectId={activeProjectId}
                          moduleId={inspectorModuleId}
                        />
                      </Suspense>
                    </div>
                  )}
                </div>
              </ErrorBoundary>
            )}

            {contentView === "brain" && (
              <ErrorBoundary>
                <div className="p-4">
                  <h2 className="sr-only">Brain Screen</h2>
                  <Suspense fallback={<ViewSkeleton />}>
                    <BrainView projectId={activeProjectId} />
                  </Suspense>
                </div>
              </ErrorBoundary>
            )}

            {contentView === "codemap" && (
              <ErrorBoundary>
                <div className="p-4">
                  <h2 className="sr-only">Codemap Screen</h2>
                  <Suspense fallback={<ViewSkeleton />}>
                    <CodeMapView projectId={activeProjectId} />
                  </Suspense>
                </div>
              </ErrorBoundary>
            )}

            {contentView === "radar" && (
              <ErrorBoundary>
                <div className="p-4">
                  <h2 className="sr-only">Radar Screen</h2>
                  <Suspense fallback={<ViewSkeleton />}>
                    <RadarView projectId={activeProjectId} />
                  </Suspense>
                </div>
              </ErrorBoundary>
            )}

            {contentView === "cost" && (
              <ErrorBoundary>
                <div className="p-4">
                  <h2 className="sr-only">Cost Screen</h2>
                  <Suspense fallback={<ViewSkeleton />}>
                    <CostView projectId={activeProjectId} />
                  </Suspense>
                </div>
              </ErrorBoundary>
            )}
          </div>
        )}
      </Layout>

      {/* Triage Console Modal-like Overlay when halted */}
      {showTriageOverlay && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Triage Console Overlay"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs overflow-y-auto"
        >
          <div className="w-full max-w-5xl rounded-lg bg-card p-6 shadow-xl border border-border max-h-[90vh] overflow-y-auto">
            <div className="flex justify-end pb-2">
              <button
                type="button"
                onClick={() => setDismissedHaltedState(runState)}
                className="rounded px-2 py-1 text-xs text-muted hover:text-foreground"
                aria-label="Dismiss Triage Console"
              >
                ✕ Dismiss
              </button>
            </div>
            <TriageConsole
              projectId={activeProjectId ?? "default"}
              moduleId={activeRun?.currentModuleId ?? undefined}
              runState={runState}
              onClose={() => setDismissedHaltedState(runState)}
            />
          </div>
        </div>
      )}

      {/* Settings Modal */}
      <SettingsModal
        key={settingsTab}
        open={settingsOpen}
        onClose={closeSettings}
        projectId={activeProjectId ?? undefined}
        defaultTab={settingsTab}
      />

      <CommandPalette commands={paletteCommands} />
    </>
  );
}
