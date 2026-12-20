import { useEffect, useState } from "react";
import type { ReactElement } from "react";

import { WindowTitleBar } from "../../components/shell/WindowTitleBar";
import { useBrainFleetStore } from "../../store/useBrainFleetStore";
import { useCoreStore } from "../../store/useCoreStore";
import { useSessionStore } from "../../store/session";

interface ClassicCoreAppProps {
  onGoHome?: () => void;
  onSwitchToBrain: () => void;
  onOpenSettings: () => void;
}

export function ClassicCoreApp({
  onGoHome,
  onSwitchToBrain,
  onOpenSettings,
}: ClassicCoreAppProps): ReactElement {
  const [section, setSection] = useState<"memory" | "hooks" | "mcp">("memory");
  const sessionStatus = useSessionStore((s) => s.status);
  const projects = useBrainFleetStore((s) => s.projects);
  const selectedId = useBrainFleetStore((s) => s.selectedId);
  const loadFleet = useBrainFleetStore((s) => s.loadFleet);

  const memoryFiles = useCoreStore((s) => s.memoryFiles);
  const hookLogs = useCoreStore((s) => s.hookLogs);
  const mcpInspect = useCoreStore((s) => s.mcpInspect);
  const loadAll = useCoreStore((s) => s.loadAll);

  useEffect(() => {
    void loadFleet();
  }, [loadFleet, sessionStatus]);

  useEffect(() => {
    const pid = selectedId ?? projects[0]?.id;
    if (pid) {
      void loadAll(pid);
    }
  }, [selectedId, projects, loadAll]);

  return (
    <div data-testid="classic-core-app" className="flex h-screen flex-col bg-background text-foreground">
      <WindowTitleBar
        title="Gladron Core Inspector"
        version="v2.0"
        actions={
          <>
            {onGoHome && (
              <button
                type="button"
                data-testid="core-go-home-btn"
                onClick={onGoHome}
                className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
              >
                Home
              </button>
            )}
            <button
              type="button"
              data-testid="switch-to-brain-btn"
              onClick={onSwitchToBrain}
              className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
            >
              Brain ⇄ Core
            </button>
            <button
              type="button"
              data-testid="core-open-settings-btn"
              onClick={onOpenSettings}
              className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
            >
              Settings
            </button>
          </>
        }
      />

      <div className="flex gap-2 border-b border-border bg-surface px-4 py-1.5 text-xs">
        {(
          [
            ["memory", ".devbrain/ Inspector"],
            ["hooks", "Hook JSONL Log"],
            ["mcp", "MCP & SEP-2640 Skills"],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            onClick={() => setSection(key)}
            className={`rounded px-2.5 py-1 ${
              section === key ? "bg-accent/15 text-foreground font-medium" : "text-muted"
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      <main className="flex-1 overflow-auto p-4 text-xs">
        {section === "memory" && (
          <div className="space-y-3">
            {Object.keys(memoryFiles).length === 0 ? (
              <div className="text-muted">No `.devbrain/` files loaded.</div>
            ) : (
              Object.entries(memoryFiles).map(([name, text]) => (
                <div key={name} className="rounded border border-border bg-surface p-3">
                  <div className="mb-1 font-mono font-semibold">{name}</div>
                  <pre className="max-h-48 overflow-auto bg-background p-2 font-mono text-[11px]">
                    {text}
                  </pre>
                </div>
              ))
            )}
          </div>
        )}

        {section === "hooks" && (
          <pre className="rounded border border-border bg-surface p-3 font-mono text-[11px]">
            {hookLogs.length === 0
              ? "No hook decisions recorded yet."
              : hookLogs.map((l) => JSON.stringify(l)).join("\n")}
          </pre>
        )}

        {section === "mcp" && (
          <pre className="rounded border border-border bg-surface p-3 font-mono text-[11px]">
            {mcpInspect ? JSON.stringify(mcpInspect, null, 2) : "MCP inspector idle."}
          </pre>
        )}
      </main>
    </div>
  );
}
