/**
 * Gladron Core v2 application shell.
 *
 * Mounts the lean knowledge, audit, diagnostics, and telemetry workbench
 * without legacy autonomous chat/orchestrator/pipeline panels.
 */

import { Component, Suspense, lazy, useCallback, useEffect, useState } from "react";
import type { ErrorInfo, ReactElement, ReactNode } from "react";

import { DeepScanPanel } from "./components/doctor/DeepScanPanel";
import { ProjectHub } from "./components/project/ProjectHub";
import { MiniWidget, SettingsModal } from "./components/settings/SettingsModal";
import type { SettingsTabId } from "./components/settings/SettingsModal";
import { Layout, Sidebar, TopBar } from "./components/shell/shell";
import type { ShellSettingsTab, WorkspaceView } from "./components/shell/shell";
import { TelemetryDock } from "./components/telemetry/telemetry";
import { TriageConsole } from "./components/triage/TriageConsole";
import { StartupSplash } from "./components/ui/StartupSplash";
import { useProjectsStore } from "./store/projects";
import { useSessionStore } from "./store/session";
import { useSettingsStore } from "./store/settings";

const LazyBrainView = lazy(async () => {
  const mod = await import("./components/brain/BrainView");
  return { default: mod.BrainView };
});

const LazyInsightView = lazy(async () => {
  const mod = await import("./components/insight/InsightView");
  return { default: mod.InsightView };
});

const LazyInspector = lazy(async () => {
  const mod = await import("./components/inspector/Inspector");
  return { default: mod.Inspector };
});

interface BoundaryState {
  hasError: boolean;
  message: string;
}

class PanelErrorBoundary extends Component<
  { fallbackTitle: string; children: ReactNode },
  BoundaryState
> {
  override state: BoundaryState = { hasError: false, message: "" };

  static getDerivedStateFromError(error: Error): BoundaryState {
    return { hasError: true, message: error.message };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    void error;
    void info;
  }

  override render(): ReactNode {
    if (this.state.hasError) {
      return (
        <div
          role="alert"
          className="m-4 rounded-md border border-danger/50 bg-danger/10 p-4 text-xs text-foreground"
        >
          <div className="font-semibold">{this.props.fallbackTitle}</div>
          <div className="mt-1 text-muted">{this.state.message}</div>
          <button
            type="button"
            className="mt-3 rounded border border-border px-2.5 py-1 text-xs"
            onClick={() => this.setState({ hasError: false, message: "" })}
          >
            Retry
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

function ViewFallback(): ReactElement {
  return (
    <div className="p-6 text-xs text-muted" data-testid="view-loading">
      Loading view…
    </div>
  );
}

export function App(): ReactElement {
  const sessionStatus = useSessionStore((s) => s.status);
  const connectStream = useSessionStore((s) => s.connectStream);
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const loadProjects = useProjectsStore((s) => s.load);
  const theme = useSettingsStore((s) => s.theme);

  const [splashDismissed, setSplashDismissed] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [activeView, setActiveView] = useState<WorkspaceView>("brain");
  const [newProjectOpen, setNewProjectOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<SettingsTabId>("providers");
  const [showTriage, setShowTriage] = useState(false);

  const isMiniRoute =
    typeof window !== "undefined" && window.location.pathname === "/mini";

  useEffect(() => {
    document.documentElement.dataset["theme"] = theme;
  }, [theme]);

  useEffect(() => {
    if (isMiniRoute) return;
    void connectStream().catch(() => undefined);
    void loadProjects().catch(() => undefined);
  }, [isMiniRoute, connectStream, loadProjects]);

  const handleOpenSettings = useCallback((tab?: ShellSettingsTab): void => {
    setSettingsTab(tab ?? "providers");
    setSettingsOpen(true);
  }, []);

  if (isMiniRoute) {
    return <MiniWidget projectId={activeProjectId ?? "default"} />;
  }

  const activeProject = projects.find((p) => p.id === activeProjectId) ?? projects[0] ?? null;
  const workspaceReady = sessionStatus === "ready";

  const renderMainContent = (): ReactElement => {
    if (!activeProject) {
      return (
        <div className="h-full overflow-y-auto p-4">
          <ProjectHub onProjectCreated={() => setActiveView("brain")} />
        </div>
      );
    }
    if (activeView === "doctor") {
      return (
        <div className="h-full overflow-y-auto p-4">
          <DeepScanPanel projectId={activeProject.id} />
        </div>
      );
    }
    if (activeView === "codemap" || activeView === "radar") {
      return (
        <Suspense fallback={<ViewFallback />}>
          <LazyInsightView
            projectId={activeProject.id}
            defaultTab={activeView === "radar" ? "radar" : "codemap"}
          />
        </Suspense>
      );
    }
    if (activeView === "inspector") {
      return (
        <Suspense fallback={<ViewFallback />}>
          <LazyInspector projectId={activeProject.id} moduleId="workspace" />
        </Suspense>
      );
    }
    return (
      <Suspense fallback={<ViewFallback />}>
        <LazyBrainView projectId={activeProject.id} />
      </Suspense>
    );
  };

  return (
    <>
      {!splashDismissed && (
        <StartupSplash ready={workspaceReady} onDismiss={() => setSplashDismissed(true)} />
      )}
      <Layout
        sidebarCollapsed={sidebarCollapsed}
        topBar={
          <TopBar
            sidebarCollapsed={sidebarCollapsed}
            onToggleSidebar={() => setSidebarCollapsed((c) => !c)}
          />
        }
        sidebar={
          <Sidebar
            collapsed={sidebarCollapsed}
            activeWorkspaceView={activeView}
            onSelectWorkspaceView={(view) => {
              setShowTriage(false);
              setActiveView(view);
            }}
            onNewProject={() => setNewProjectOpen(true)}
            onOpenSettings={handleOpenSettings}
          />
        }
        bottomPanel={<TelemetryDock projectId={activeProject?.id ?? null} />}
      >
        <div className="flex h-full min-h-0 flex-col">
          <div className="min-h-0 flex-1 overflow-auto">
            <PanelErrorBoundary fallbackTitle="Workspace view failed to render">
              {showTriage && activeProject ? (
                <TriageConsole projectId={activeProject.id} />
              ) : (
                renderMainContent()
              )}
            </PanelErrorBoundary>
          </div>
        </div>
      </Layout>

      {newProjectOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <div className="max-h-[90vh] w-full max-w-3xl overflow-y-auto rounded-lg border border-border bg-[var(--color-surface)] p-4">
            <ProjectHub
              inModal
              onProjectCreated={() => {
                setNewProjectOpen(false);
                setActiveView("brain");
              }}
            />
            <div className="mt-3 flex justify-end">
              <button
                type="button"
                className="rounded border border-border px-3 py-1 text-xs"
                onClick={() => setNewProjectOpen(false)}
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}

      <PanelErrorBoundary fallbackTitle="Settings modal failed to render">
        <SettingsModal
          open={settingsOpen}
          onClose={() => setSettingsOpen(false)}
          projectId={activeProject?.id}
          defaultTab={settingsTab}
        />
      </PanelErrorBoundary>
    </>
  );
}
