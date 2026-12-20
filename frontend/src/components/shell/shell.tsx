/**
 * Gladron v2 desktop workbench shell:
 * minimal top bar, clean project-list sidebar (zero coding chats), and slide-over drawer.
 */

import {
  useEffect,
  useState,
  type ReactElement,
  type ReactNode,
} from "react";

import {
  Folder,
  FolderOpen,
  PanelLeft,
  PanelLeftClose,
  Plus,
  Settings as SettingsIcon,
  Stethoscope,
  Trash2,
  X,
} from "lucide-react";

import { isSelfUpdateProject, useProjectsStore } from "../../store/projects";
import { ProjectHub } from "../project/ProjectHub";
import { GladronLogo } from "../ui/BrandIcon";
import { Button } from "../ui/primitives";
import { Modal } from "../ui/primitives2";

export type ShellSettingsTab = "providers" | "models" | "workers" | "doctor";
export type WorkspaceView = "brain" | "codemap" | "radar" | "doctor" | "inspector";
export type ProjectStatusDotTone = "working" | "attention" | "idle";

export function getProjectStatusDotTone(
  runState: string | undefined,
  onboardingStatus?: string,
): ProjectStatusDotTone {
  const normalized = (runState ?? "IDLE").toUpperCase();
  if (normalized === "RUNNING" || normalized === "VERIFYING") {
    return "working";
  }
  if (
    normalized === "PAUSED" ||
    normalized === "ABORTED" ||
    onboardingStatus === "error"
  ) {
    return "attention";
  }
  return "idle";
}

export interface LayoutProps {
  topBar?: ReactNode | undefined;
  sidebar?: ReactNode | undefined;
  sidebarCollapsed?: boolean | undefined;
  children: ReactNode;
  bottomPanel?: ReactNode | undefined;
}

export function Layout({
  topBar,
  sidebar,
  sidebarCollapsed = false,
  children,
  bottomPanel,
}: LayoutProps): ReactElement {
  return (
    <div
      data-testid="app-layout"
      className="flex h-screen w-screen flex-col overflow-hidden bg-background text-foreground"
    >
      {topBar && (
        <header className="h-[38px] shrink-0 border-b border-border bg-surface/90">
          {topBar}
        </header>
      )}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {sidebar && !sidebarCollapsed && (
          <aside className="w-[248px] shrink-0 border-r border-border bg-surface/70">
            {sidebar}
          </aside>
        )}
        <main className="flex min-w-0 flex-1 flex-col overflow-hidden">
          <div className="min-h-0 flex-1 overflow-auto">{children}</div>
          {bottomPanel}
        </main>
      </div>
    </div>
  );
}

export interface TopBarProps {
  sidebarCollapsed?: boolean | undefined;
  onToggleSidebar?: (() => void) | undefined;
}

async function triggerWindowControl(
  method: "minimize" | "maximize" | "close",
): Promise<void> {
  const win = window as unknown as {
    __TAURI__?: {
      window?: {
        getCurrentWindow?: () => Record<string, (() => Promise<void>) | undefined>;
      };
    };
  };
  const fn = win.__TAURI__?.window?.getCurrentWindow?.()?.[
    method === "maximize" ? "toggleMaximize" : method
  ];
  if (typeof fn === "function") {
    await fn();
  } else if (method === "close") {
    window.close();
  }
}

export function TopBar({
  sidebarCollapsed = false,
  onToggleSidebar,
}: TopBarProps): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const activeProject = projects.find((p) => p.id === activeProjectId);

  return (
    <div
      data-tauri-drag-region=""
      className="flex h-full min-w-0 items-center justify-between gap-2 px-2.5"
    >
      <div className="flex min-w-0 items-center gap-2">
        <button
          type="button"
          data-testid="sidebar-toggle-btn"
          aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
          aria-expanded={!sidebarCollapsed}
          onClick={onToggleSidebar}
          className="inline-flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-raised hover:text-foreground"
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
            Gladron Brain &amp; Core
          </span>
        </div>

        {activeProject && (
          <span className="ml-2 truncate rounded-full border border-border/70 bg-raised/70 px-2 py-0.5 text-[11px] font-medium text-foreground/90">
            {activeProject.name}
          </span>
        )}
      </div>

      <div data-tauri-drag-region="" className="h-full min-w-0 flex-1" />

      <div data-testid="window-controls" className="flex shrink-0 items-center gap-0.5">
        <button
          type="button"
          data-testid="window-minimize"
          aria-label="Minimize window"
          onClick={() => {
            void triggerWindowControl("minimize");
          }}
          className="inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded text-muted hover:bg-raised hover:text-foreground"
        >
          <span aria-hidden="true">–</span>
        </button>
        <button
          type="button"
          data-testid="window-maximize"
          aria-label="Maximize window"
          onClick={() => {
            void triggerWindowControl("maximize");
          }}
          className="inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded text-muted hover:bg-raised hover:text-foreground"
        >
          <span aria-hidden="true">□</span>
        </button>
        <button
          type="button"
          data-testid="window-close"
          aria-label="Close window"
          onClick={() => {
            void triggerWindowControl("close");
          }}
          className="inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded text-muted hover:bg-[#e11d48] hover:text-white"
        >
          <X size={13} aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}

export interface SidebarProps {
  collapsed?: boolean | undefined;
  activeWorkspaceView?: WorkspaceView | undefined;
  onSelectWorkspaceView?: ((view: WorkspaceView) => void) | undefined;
  onNewProject?: (() => void) | undefined;
  onOpenSettings?: ((tab?: ShellSettingsTab) => void) | undefined;
  unresolvedErrorCount?: number | undefined;
}

export function Sidebar({
  collapsed = false,
  activeWorkspaceView = "brain",
  onSelectWorkspaceView,
  onNewProject,
  onOpenSettings,
  unresolvedErrorCount = 0,
}: SidebarProps): ReactElement | null {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const selectProject = useProjectsStore((s) => s.select);
  const removeProject = useProjectsStore((s) => s.remove);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [newProjectModalOpen, setNewProjectModalOpen] = useState(false);

  if (collapsed) {
    return null;
  }

  const visibleProjects = projects.filter((proj) => !isSelfUpdateProject(proj));

  return (
    <div data-testid="sidebar" className="flex h-full flex-col justify-between p-2 text-xs">
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto">
        <div className="flex items-center justify-between px-1.5">
          <span className="text-[11px] font-semibold uppercase tracking-wider text-muted">
            Projects
          </span>
          <button
            type="button"
            data-testid="sidebar-new-project-btn"
            aria-label="Add project"
            onClick={() => {
              if (onNewProject) {
                onNewProject();
              } else {
                setNewProjectModalOpen(true);
              }
            }}
            className="inline-flex h-5 w-5 cursor-pointer items-center justify-center rounded text-muted hover:bg-raised hover:text-foreground"
          >
            <Plus size={13} aria-hidden="true" />
          </button>
        </div>

        <ul className="space-y-1">
          {visibleProjects.map((proj) => {
            const isActive = proj.id === activeProjectId;
            return (
              <li
                key={proj.id}
                className={`group flex items-center justify-between rounded-md px-2 py-1.5 ${
                  isActive
                    ? "bg-primary/15 text-foreground"
                    : "text-muted hover:bg-raised hover:text-foreground"
                }`}
              >
                <button
                  type="button"
                  onClick={() => {
                    void selectProject(proj.id);
                    onSelectWorkspaceView?.("brain");
                  }}
                  className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 text-left"
                >
                  {isActive ? (
                    <FolderOpen size={14} className="shrink-0" aria-hidden="true" />
                  ) : (
                    <Folder size={14} className="shrink-0" aria-hidden="true" />
                  )}
                  <span className="truncate font-medium">{proj.name}</span>
                </button>
                <button
                  type="button"
                  aria-label={`Remove ${proj.name}`}
                  onClick={() => setConfirmDeleteId(proj.id)}
                  className="ml-1 hidden h-5 w-5 cursor-pointer items-center justify-center rounded text-muted hover:text-danger group-hover:inline-flex"
                >
                  <Trash2 size={12} aria-hidden="true" />
                </button>
              </li>
            );
          })}
          {visibleProjects.length === 0 && (
            <li className="px-2 py-2 text-[11px] text-muted">
              No projects attached yet.
            </li>
          )}
        </ul>

        <div className="space-y-1 border-t border-border/60 pt-2">
          <div className="px-1.5 text-[11px] font-semibold uppercase tracking-wider text-muted">
            Views
          </div>
          {(
            [
              ["brain", "Gladron Brain"],
              ["codemap", "CodeMap"],
              ["radar", "Update Radar"],
              ["doctor", "Deep Scan"],
              ["inspector", "Inspector"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              data-testid={`nav-${id}`}
              onClick={() => onSelectWorkspaceView?.(id)}
              className={`flex w-full cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 text-left ${
                activeWorkspaceView === id
                  ? "bg-primary/15 font-medium text-foreground"
                  : "text-muted hover:bg-raised hover:text-foreground"
              }`}
            >
              {id === "doctor" && <Stethoscope size={13} aria-hidden="true" />}
              <span>{label}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="space-y-1 border-t border-border/60 pt-2">
        <button
          type="button"
          data-testid="sidebar-settings-btn"
          onClick={() => onOpenSettings?.("models")}
          className="flex w-full cursor-pointer items-center justify-between rounded-md px-2 py-1.5 text-muted hover:bg-raised hover:text-foreground"
        >
          <span className="flex items-center gap-2">
            <SettingsIcon size={14} aria-hidden="true" />
            <span>Settings</span>
          </span>
          {unresolvedErrorCount > 0 && (
            <span className="rounded-full bg-danger/20 px-1.5 py-0.5 text-[10px] font-semibold text-danger">
              {unresolvedErrorCount}
            </span>
          )}
        </button>
      </div>

      <Modal
        open={newProjectModalOpen}
        title="Attach Project"
        onClose={() => setNewProjectModalOpen(false)}
      >
        {newProjectModalOpen && (
          <ProjectHub onProjectCreated={() => setNewProjectModalOpen(false)} />
        )}
      </Modal>

      <Modal
        open={confirmDeleteId !== null}
        title="Remove Project"
        onClose={() => setConfirmDeleteId(null)}
        footer={
          <>
            <Button variant="secondary" size="sm" onClick={() => setConfirmDeleteId(null)}>
              Cancel
            </Button>
            <Button
              variant="danger"
              size="sm"
              onClick={() => {
                if (confirmDeleteId) {
                  void removeProject(confirmDeleteId).finally(() =>
                    setConfirmDeleteId(null),
                  );
                }
              }}
            >
              Remove
            </Button>
          </>
        }
      >
        <p className="text-xs text-muted">
          Remove this project registration from Gladron? Source files on disk are never deleted.
        </p>
      </Modal>
    </div>
  );
}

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
        className="fixed inset-0 z-40 h-screen w-screen cursor-default appearance-none border-0 bg-black/60 p-0"
      />
      <aside
        data-testid="project-slide-over-drawer"
        aria-label={`${title} drawer`}
        className={`fixed right-4 top-14 bottom-4 z-50 flex ${widthClass} max-h-[calc(100vh-4.5rem)] flex-col overflow-hidden rounded-2xl border border-border bg-card shadow-2xl`}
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
            className="inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded-md text-muted hover:bg-raised hover:text-foreground"
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-4">{children}</div>
      </aside>
    </>
  );
}
