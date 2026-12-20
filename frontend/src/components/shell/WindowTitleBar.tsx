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
}

export function WindowTitleBar({
  title,
  version = "v2.0",
  actions,
}: WindowTitleBarProps): ReactElement {
  return (
    <header
      data-testid="window-titlebar"
      data-tauri-drag-region=""
      className="agy-titlebar-drag flex h-10 shrink-0 select-none items-center justify-between border-b border-border bg-surface px-3"
    >
      <div className="flex min-w-0 items-center gap-2 text-xs font-semibold text-foreground">
        <img src="/gladron_core_logo.png" alt="" width={22} height={16} />
        <span className="truncate">{title}</span>
        {version && (
          <span className="rounded bg-accent/20 px-1.5 py-0.5 text-[10px] font-medium text-accent">
            {version}
          </span>
        )}
      </div>

      <div
        data-tauri-drag-region=""
        className="h-full min-w-4 flex-1"
      />

      <div className="agy-titlebar-nodrag flex shrink-0 items-center gap-2">
        {actions}

        <div
          data-testid="window-controls"
          className="agy-titlebar-nodrag ml-1 flex shrink-0 items-center gap-0.5 border-l border-border pl-2"
        >
          <button
            type="button"
            data-testid="window-minimize"
            aria-label="Minimize window"
            title="Minimize window"
            onClick={() => invokeWindowCommand("plugin:window|minimize")}
            className="agy-titlebar-nodrag inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded text-muted transition-colors hover:bg-muted/20 hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            <svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none">
              <path d="M2.5 6.5H9.5" stroke="currentColor" strokeWidth="1.25" strokeLinecap="round" />
            </svg>
          </button>

          <button
            type="button"
            data-testid="window-maximize"
            aria-label="Maximize window"
            title="Maximize window"
            onClick={() => invokeWindowCommand("plugin:window|toggle_maximize")}
            className="agy-titlebar-nodrag inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded text-muted transition-colors hover:bg-muted/20 hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            <svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none">
              <rect x="2.5" y="2.5" width="7" height="7" rx="0.75" stroke="currentColor" strokeWidth="1.2" />
            </svg>
          </button>

          <button
            type="button"
            data-testid="window-close"
            aria-label="Close window"
            title="Close window"
            onClick={() => invokeWindowCommand("plugin:window|close")}
            className="agy-titlebar-nodrag inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded text-muted transition-colors hover:bg-[#e11d48] hover:text-white focus:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            <svg aria-hidden="true" width="12" height="12" viewBox="0 0 12 12" fill="none">
              <path d="M3 3L9 9M9 3L3 9" stroke="currentColor" strokeWidth="1.25" strokeLinecap="round" />
            </svg>
          </button>
        </div>
      </div>
    </header>
  );
}
