import { useEffect } from "react";
import type { ReactElement } from "react";

import { WindowTitleBar } from "../shell/WindowTitleBar";

interface StartupSplashProps {
  ready: boolean;
  rememberChoice?: boolean;
  onToggleRemember?: (remember: boolean) => void;
  onSelectPanel?: (panel: "brain" | "core") => void;
  onDismiss?: () => void;
}

export function StartupSplash({
  ready,
  rememberChoice = false,
  onToggleRemember,
  onSelectPanel,
  onDismiss,
}: StartupSplashProps): ReactElement {
  const choose = (panel: "brain" | "core"): void => {
    if (onSelectPanel) {
      onSelectPanel(panel);
    } else if (onDismiss) {
      onDismiss();
    }
  };

  useEffect(() => {
    const onKey = (ev: KeyboardEvent): void => {
      if (ev.key === "1") {
        choose("brain");
      } else if (ev.key === "2") {
        choose("core");
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  return (
    <div
      className="flex h-screen flex-col bg-background text-foreground"
      data-testid="startup-splash"
    >
      <WindowTitleBar title="Gladron Core" version="v2.0" />
      <div className="flex flex-1 flex-col items-center justify-center p-6">
      <div className="mb-4 flex items-center gap-3">
        <img src="/gladron_core_logo.png" alt="Gladron logo" width={64} height={46} />
        <div>
          <h1 className="text-2xl font-bold tracking-tight">
            Gladron <span className="text-accent">v2.0</span>
          </h1>
          <div
            role="status"
            aria-label={ready ? "Session ready" : "Loading session"}
            className="text-xs text-muted"
            data-testid="splash-status"
          >
            {ready ? "Backend & Edge Connected" : "Connecting to Gladron Core..."}
          </div>
        </div>
      </div>

      <div className="mt-4 grid w-full max-w-3xl grid-cols-1 gap-4 md:grid-cols-2">
        <button
          type="button"
          data-testid="launch-brain-card"
          onClick={() => choose("brain")}
          className="flex flex-col items-start rounded-xl border border-accent/60 bg-surface p-5 text-left transition hover:border-accent hover:bg-surface/90"
        >
          <div className="mb-2 flex w-full items-center justify-between">
            <span className="rounded bg-emerald-600/20 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-emerald-400">
              Recommended · [1]
            </span>
          </div>
          <div className="text-lg font-semibold">Gladron Brain</div>
          <p className="mt-1 text-xs text-muted">
            Project Doctor, 6-IDE Multi-Adapter Integrator, Tech-Stack & Dependency Radar, and
            Blocking Verify-Until-GREEN Studio.
          </p>
        </button>

        <button
          type="button"
          data-testid="launch-core-card"
          onClick={() => choose("core")}
          className="flex flex-col items-start rounded-xl border border-border bg-surface p-5 text-left transition hover:border-accent/60"
        >
          <div className="mb-2 flex w-full items-center justify-between">
            <span className="rounded bg-muted/20 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-muted">
              Classic Inspector · [2]
            </span>
          </div>
          <div className="text-lg font-semibold">Gladron Core</div>
          <p className="mt-1 text-xs text-muted">
            Lean inspector for `.devbrain/` Markdown & `tasks.jsonl`, live Hook JSONL decision
            logs, and MCP `server/discover` / `SEP-2640` skills.
          </p>
        </button>
      </div>

      <label className="mt-6 flex cursor-pointer items-center gap-2 text-xs text-muted">
        <input
          type="checkbox"
          data-testid="remember-choice-checkbox"
          checked={rememberChoice}
          onChange={(e) => onToggleRemember?.(e.target.checked)}
        />
        Remember my choice on next launch
      </label>
      </div>
    </div>
  );
}
