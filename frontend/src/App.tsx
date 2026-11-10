/**
 * Main application component bootstrapping the session and rendering Layout with screen tabs,
 * bottom telemetry dock, triage overlay, override banner, settings modal, and onboarding.
 */

import { useEffect, useState, type ReactElement } from "react";

import { control as controlApi } from "./api/endpoints";
import { BrainView } from "./components/brain/BrainView";
import { ChatPane } from "./components/chat/ChatPane";
import { PlanReview } from "./components/chat/PlanReview";
import { InceptionWizard } from "./components/inception/InceptionWizard";
import { CodeMapView, CostView, RadarView } from "./components/insight/InsightView";
import { Inspector } from "./components/inspector/Inspector";
import { PipelineView } from "./components/pipeline/PipelineView";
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
import { CommandPalette, Tabs, type CommandItem } from "./components/ui/primitives2";
import { useProjectsStore } from "./store/projects";
import { useRunStore } from "./store/run";
import { useSessionStore } from "./store/session";
import { useSettingsStore } from "./store/settings";

export type TabId = "chat" | "pipeline" | "brain" | "codemap" | "radar" | "cost";

export function App(): ReactElement {
  const isMini = typeof window !== "undefined" && window.location.pathname === "/mini";

  const { status, bootstrap, connectStream } = useSessionStore();
  const { projects, activeProjectId, select } = useProjectsStore();
  const byProject = useRunStore((s) => s.byProject);

  const [activeTab, setActiveTab] = useState<TabId>("chat");
  const [activeView, setActiveView] = useState<ActivityView>("chat");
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
    setSettingsTab(tab ?? "providers");
    setSettingsOpen(true);
  };

  const handleSelectView = (view: ActivityView): void => {
    setActiveView(view);
    if (view === "explorer") {
      setSidebarCollapsed(false);
      return;
    }
    setActiveTab(view);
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
      run: () => setActiveTab("chat"),
      keywords: ["chat", "conversation", "inception", "plan"],
    },
    {
      id: "switch-pipeline",
      title: "Switch to Pipeline",
      hint: "Screen",
      run: () => setActiveTab("pipeline"),
      keywords: ["pipeline", "gates", "verification", "dag"],
    },
    {
      id: "switch-brain",
      title: "Switch to Brain",
      hint: "Screen",
      run: () => setActiveTab("brain"),
      keywords: ["brain", "rules", "decisions", "adr", "proposals"],
    },
    {
      id: "switch-codemap",
      title: "Switch to Codemap",
      hint: "Screen",
      run: () => setActiveTab("codemap"),
      keywords: ["codemap", "graph", "symbols"],
    },
    {
      id: "switch-radar",
      title: "Switch to Radar",
      hint: "Screen",
      run: () => setActiveTab("radar"),
      keywords: ["radar", "dependencies", "tech-lock"],
    },
    {
      id: "switch-cost",
      title: "Switch to Cost",
      hint: "Screen",
      run: () => setActiveTab("cost"),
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

  const appTabs = [
    { id: "chat", label: "Chat" },
    { id: "pipeline", label: "Pipeline" },
    { id: "brain", label: "Brain" },
    { id: "codemap", label: "Codemap" },
    { id: "radar", label: "Radar" },
    { id: "cost", label: "Cost" },
  ];

  // Check if onboarding is applicable: no vault keys set and no projects yet
  const showOnboarding = Boolean(isOnboardingActive && !onboardingDismissed);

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
        ) : (
          <Tabs
            tabs={appTabs}
            activeId={activeTab}
            onChange={(id) => setActiveTab(id as TabId)}
          >
            {activeTab === "chat" && (
              <ErrorBoundary>
                <div className="space-y-6 p-4">
                  <h2 className="sr-only">Chat Screen</h2>
                  <ChatPane
                    projectId={activeProjectId}
                    onNavigateTab={(tab) => setActiveTab(tab as TabId)}
                  />
                  <PlanReview projectId={activeProjectId} />
                  <InceptionWizard projectId={activeProjectId} />
                </div>
              </ErrorBoundary>
            )}

            {activeTab === "pipeline" && (
              <ErrorBoundary>
                <div className="space-y-6 p-4">
                  <h2 className="sr-only">Pipeline Screen</h2>
                  <PipelineView
                    projectId={activeProjectId ?? undefined}
                    onOpenInspector={(modId) => setInspectorModuleId(modId)}
                  />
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
                      <Inspector
                        projectId={activeProjectId ?? "default"}
                        moduleId={inspectorModuleId}
                      />
                    </div>
                  )}
                </div>
              </ErrorBoundary>
            )}

            {activeTab === "brain" && (
              <ErrorBoundary>
                <div className="p-4">
                  <h2 className="sr-only">Brain Screen</h2>
                  <BrainView projectId={activeProjectId ?? "default"} />
                </div>
              </ErrorBoundary>
            )}

            {activeTab === "codemap" && (
              <ErrorBoundary>
                <div className="p-4">
                  <h2 className="sr-only">Codemap Screen</h2>
                  <CodeMapView projectId={activeProjectId ?? "default"} />
                </div>
              </ErrorBoundary>
            )}

            {activeTab === "radar" && (
              <ErrorBoundary>
                <div className="p-4">
                  <h2 className="sr-only">Radar Screen</h2>
                  <RadarView projectId={activeProjectId ?? "default"} />
                </div>
              </ErrorBoundary>
            )}

            {activeTab === "cost" && (
              <ErrorBoundary>
                <div className="p-4">
                  <h2 className="sr-only">Cost Screen</h2>
                  <CostView projectId={activeProjectId ?? "default"} />
                </div>
              </ErrorBoundary>
            )}
          </Tabs>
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
        onClose={() => setSettingsOpen(false)}
        projectId={activeProjectId ?? undefined}
        defaultTab={settingsTab}
      />

      <CommandPalette commands={paletteCommands} />
    </>
  );
}
