/**
 * Main application component bootstrapping the session and rendering Layout with screen tabs.
 */

import { useEffect, useState, type ReactElement } from "react";

import { control as controlApi } from "./api/endpoints";
import { Layout, Sidebar, TopBar } from "./components/shell/shell";
import { Card, EmptyState } from "./components/ui/primitives";
import { CommandPalette, Tabs, type CommandItem } from "./components/ui/primitives2";
import { useProjectsStore } from "./store/projects";
import { useSessionStore } from "./store/session";

export type TabId = "chat" | "pipeline" | "brain" | "codemap" | "radar" | "cost";

export function App(): ReactElement {
  const { status, bootstrap, connectStream } = useSessionStore();
  const { projects, activeProjectId, select } = useProjectsStore();

  const [activeTab, setActiveTab] = useState<TabId>("chat");
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(false);

  // 1. Boot session on mount if booting
  useEffect(() => {
    if (useSessionStore.getState().status === "booting") {
      void bootstrap();
    }
  }, [bootstrap]);

  // 2. Connect streaming WebSocket once ready
  useEffect(() => {
    if (status === "ready") {
      void connectStream();
      void useProjectsStore.getState().load();
    }
  }, [status, connectStream]);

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
        <Card className="max-w-md p-6 text-center shadow-lg">
          <h1 className="text-xl font-bold text-foreground">Gladron Core</h1>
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
        <Card className="max-w-md p-6 text-center shadow-lg border-danger">
          <h1 className="text-xl font-bold text-danger">Gladron Core</h1>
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
        <Card className="max-w-md p-6 text-center shadow-lg border-warning">
          <h1 className="text-xl font-bold text-warning">Gladron Core</h1>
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
      keywords: ["chat", "conversation"],
    },
    {
      id: "switch-pipeline",
      title: "Switch to Pipeline",
      hint: "Screen",
      run: () => setActiveTab("pipeline"),
      keywords: ["pipeline", "gates", "verification"],
    },
    {
      id: "switch-brain",
      title: "Switch to Brain",
      hint: "Screen",
      run: () => setActiveTab("brain"),
      keywords: ["brain", "rules", "decisions", "adr"],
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

  return (
    <>
      <Layout
        sidebar={<Sidebar collapsed={sidebarCollapsed} />}
        topBar={<TopBar />}
        sidebarCollapsed={sidebarCollapsed}
        onToggleSidebar={() => setSidebarCollapsed((prev) => !prev)}
      >
        <Tabs
          tabs={appTabs}
          activeId={activeTab}
          onChange={(id) => setActiveTab(id as TabId)}
        >
          {activeTab === "chat" && (
            <EmptyState
              title="Chat Screen"
              description="Interactive agent conversation and command streaming"
            />
          )}
          {activeTab === "pipeline" && (
            <EmptyState
              title="Pipeline Screen"
              description="Verification gate results and module pipeline"
            />
          )}
          {activeTab === "brain" && (
            <EmptyState
              title="Brain Screen"
              description="Project decisions, rules, and architecture records"
            />
          )}
          {activeTab === "codemap" && (
            <EmptyState
              title="Codemap Screen"
              description="Graph dependency navigation and code symbol map"
            />
          )}
          {activeTab === "radar" && (
            <EmptyState
              title="Radar Screen"
              description="Dependency health, technology lock, and updates"
            />
          )}
          {activeTab === "cost" && (
            <EmptyState
              title="Cost Screen"
              description="Daily LLM token expenditures and budget tracker"
            />
          )}
        </Tabs>
      </Layout>

      <CommandPalette commands={paletteCommands} />
    </>
  );
}
