import { useState } from "react";
import type { ReactElement } from "react";

import { pickFolder } from "../../api/brainApi";
import type { FleetProject, IdeName } from "../../api/brainApi";

interface FleetSidebarProps {
  projects: FleetProject[];
  selectedId: string | null;
  selectedIdes: IdeName[];
  companionEnabled: boolean;
  onSelect: (id: string) => void;
  onAttach: (repoRoot: string, ides: IdeName[], companion: boolean) => Promise<void>;
  onUpgradeAll: () => Promise<void>;
}

function dotColor(status: string): string {
  if (status === "GREEN") return "bg-emerald-500";
  if (status === "ACTION_REQUIRED") return "bg-amber-400";
  if (status === "FAIL") return "bg-rose-500";
  return "bg-muted";
}

export function FleetSidebar({
  projects,
  selectedId,
  selectedIdes,
  companionEnabled,
  onSelect,
  onAttach,
  onUpgradeAll,
}: FleetSidebarProps): ReactElement {
  const [manualPath, setManualPath] = useState("");
  const [busy, setBusy] = useState(false);

  const handleBrowse = (): void => {
    void pickFolder()
      .then((res) => {
        if (res.path) {
          setManualPath(res.path);
        }
      })
      .catch(() => undefined);
  };

  const handleAttach = (): void => {
    const trimmed = manualPath.trim();
    if (!trimmed) return;
    setBusy(true);
    void onAttach(trimmed, selectedIdes, companionEnabled)
      .then(() => setManualPath(""))
      .finally(() => setBusy(false));
  };

  return (
    <aside
      data-testid="fleet-sidebar"
      className="flex w-64 shrink-0 flex-col border-r border-border bg-surface p-3"
    >
      <div className="mb-2 flex items-center justify-between">
        <span className="text-xs font-semibold uppercase tracking-wide text-muted">
          Project Fleet
        </span>
        <button
          type="button"
          data-testid="fleet-upgrade-all-btn"
          onClick={() => void onUpgradeAll()}
          className="rounded border border-border px-2 py-0.5 text-[10px] hover:bg-muted/20"
        >
          Upgrade All
        </button>
      </div>

      <div className="flex-1 space-y-1 overflow-y-auto">
        {projects.length === 0 && (
          <div className="rounded border border-dashed border-border p-3 text-xs text-muted">
            No projects attached yet.
          </div>
        )}
        {projects.map((p) => {
          const active = p.id === selectedId;
          return (
            <button
              key={p.id}
              type="button"
              data-testid={`fleet-project-${p.id}`}
              onClick={() => onSelect(p.id)}
              className={`flex w-full items-center gap-2 rounded-md border px-2.5 py-2 text-left text-xs ${
                active
                  ? "border-accent bg-accent/10 text-foreground"
                  : "border-transparent hover:bg-muted/10 text-foreground"
              }`}
            >
              <span className={`h-2 w-2 shrink-0 rounded-full ${dotColor(p.last_health_status)}`} />
              <div className="min-w-0 flex-1">
                <div className="truncate font-medium">{p.name}</div>
                <div className="truncate text-[10px] text-muted">{p.last_health_status}</div>
              </div>
            </button>
          );
        })}
      </div>

      <div className="mt-3 space-y-1.5 border-t border-border pt-3">
        <input
          type="text"
          data-testid="attach-repo-input"
          value={manualPath}
          onChange={(e) => setManualPath(e.target.value)}
          aria-label="Repository path"
          className="w-full rounded border border-border bg-background px-2 py-1 text-xs text-foreground"
        />
        <div className="flex gap-1.5">
          <button
            type="button"
            onClick={handleBrowse}
            className="flex-1 rounded border border-border px-2 py-1 text-[11px] hover:bg-muted/20"
          >
            Browse
          </button>
          <button
            type="button"
            data-testid="attach-project-btn"
            disabled={busy || !manualPath.trim()}
            onClick={handleAttach}
            className="flex-1 rounded bg-accent px-2 py-1 text-[11px] font-medium text-white disabled:opacity-50"
          >
            + Attach
          </button>
        </div>
      </div>
    </aside>
  );
}
