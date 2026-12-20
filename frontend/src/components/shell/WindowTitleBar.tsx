import { BrainCircuit, ChevronRight, FolderGit2, House, Layers3, Minus, Settings2, Square, X } from "lucide-react";
import type { ComponentHealth } from "../../api/brainApi";
import type { ReactElement, ReactNode } from "react";

interface TauriInternalsBridge {
  invoke?: (command: string, args?: Record<string, unknown>) => unknown;
}

type TauriWindow = Window & {
  __TAURI_INTERNALS__?: TauriInternalsBridge;
};

function invokeWindowCommand(
  command: "plugin:window|minimize" | "plugin:window|toggle_maximize" | "plugin:window|close",
): void {
  if (typeof window === "undefined") {
    return;
  }
  const invoke = (window as TauriWindow).__TAURI_INTERNALS__?.invoke;
  if (typeof invoke === "function") {
    void Promise.resolve(invoke(command, { label: "main" })).catch(() => undefined);
    return;
  }
  if (command === "plugin:window|close") {
    window.close();
  }
}

export interface WindowTitleBarProps {
  title: string;
  version?: string;
  actions?: ReactNode;
  center?: ReactNode;
  project?: string | undefined;
}

export function WindowTitleBar({
  title, version = "v2.0", actions, center, project,
}: WindowTitleBarProps): ReactElement {
  return (
    <header data-testid="window-titlebar" data-tauri-drag-region="" className="chrome agy-titlebar-drag">
      <div data-tauri-drag-region="" className="chrome-brand">
        <img src="/gladron_core_logo.png" alt="" width={28} height={20} />
        <span className="truncate">{title}</span>
        {version && <span className="font-mono text-[11px] text-muted">{version}</span>}
        {project && (
          <span className="crumb">
            <ChevronRight size={14} /><FolderGit2 size={14} /><span className="truncate">{project}</span>
          </span>
        )}
      </div>
      {center}
      <div className="agy-titlebar-nodrag ml-auto flex shrink-0 items-center gap-1">
        {actions}
        <div data-testid="window-controls" className="agy-titlebar-nodrag ml-2 flex border-l border-border pl-2">
          <button type="button" data-testid="window-minimize" aria-label="Minimize window" title="Minimize window"
            onClick={() => invokeWindowCommand("plugin:window|minimize")} className="icon-btn">
            <Minus size={15} />
          </button>
          <button type="button" data-testid="window-maximize" aria-label="Maximize window" title="Maximize window"
            onClick={() => invokeWindowCommand("plugin:window|toggle_maximize")} className="icon-btn">
            <Square size={12} />
          </button>
          <button type="button" data-testid="window-close" aria-label="Close window" title="Close window"
            onClick={() => invokeWindowCommand("plugin:window|close")} className="icon-btn close">
            <X size={16} />
          </button>
        </div>
      </div>
    </header>
  );
}

interface StudioBarProps {
  mode: "brain" | "core";
  project: string | undefined;
  ready: boolean;
  components: ComponentHealth[] | undefined;
  onGoHome: (() => void) | undefined;
  onSwitch: () => void;
  onOpenSettings: () => void;
}

export function StudioBar({
  mode, project, ready, components, onGoHome, onSwitch, onOpenSettings,
}: StudioBarProps): ReactElement {
  const brain = mode === "brain";
  const edge = components?.find((c) => /edge_binary|gladron-edge/i.test(c.id + " " + c.label));
  const state = !ready ? "Connecting…" : edge?.status === "GREEN" ? `${edge.latency_ms}ms`
    : edge?.status === "FAIL" ? "Failed" : edge?.status === "ACTION_REQUIRED" ? "Action" : "Session ready";
  return (
    <WindowTitleBar
      title={brain ? "Gladron Brain Studio" : "Gladron Core Inspector"}
      version="" project={project}
      center={
        <nav aria-label="Workspace mode" className="mode-nav agy-titlebar-nodrag" data-mode={mode}>
          <button type="button" aria-pressed={brain} data-testid={brain ? undefined : "switch-to-brain-btn"}
            onClick={brain ? undefined : onSwitch}><BrainCircuit size={15} /> Brain</button>
          <button type="button" aria-pressed={!brain} data-testid={brain ? "switch-to-core-btn" : undefined}
            onClick={brain ? onSwitch : undefined}><Layers3 size={15} /> Core</button>
        </nav>
      }
      actions={
        <>
          <span className="edge-status" role="status" title="gladron-edge · Last verification latency">
            <span className="dot" data-status={ready ? edge?.status : undefined} /> edge · {state}
          </span>
          {onGoHome && (
            <button type="button" data-testid={brain ? "go-home-btn" : "core-go-home-btn"}
              onClick={onGoHome} aria-label="Home" title="Home" className="icon-btn"><House size={16} /></button>
          )}
          <button type="button" data-testid={brain ? "open-settings-btn" : "core-open-settings-btn"}
            onClick={onOpenSettings} aria-label="Settings" title="Settings" className="icon-btn"><Settings2 size={17} /></button>
        </>
      }
    />
  );
}
