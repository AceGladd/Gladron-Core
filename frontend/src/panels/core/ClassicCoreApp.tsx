import { useEffect, useState } from "react";
import type { ReactElement } from "react";

import { useBrainFleetStore } from "../../store/useBrainFleetStore";
import { useCoreStore } from "../../store/useCoreStore";

interface ClassicCoreAppProps {
  onSwitchToBrain: () => void;
  onOpenSettings: () => void;
}

export function ClassicCoreApp({
  onSwitchToBrain,
  onOpenSettings,
}: ClassicCoreAppProps): ReactElement {
  const [section, setSection] = useState<"memory" | "hooks" | "mcp">("memory");
  const projects = useBrainFleetStore((s) => s.projects);
  const selectedId = useBrainFleetStore((s) => s.selectedId);
  const loadFleet = useBrainFleetStore((s) => s.loadFleet);

  const memoryFiles = useCoreStore((s) => s.memoryFiles);
  const hookLogs = useCoreStore((s) => s.hookLogs);
  const mcpInspect = useCoreStore((s) => s.mcpInspect);
  const loadAll = useCoreStore((s) => s.loadAll);

  useEffect(() => {
    void loadFleet();
  }, [loadFleet]);

  useEffect(() => {
    const pid = selectedId ?? projects[0]?.id;
    if (pid) {
      void loadAll(pid);
    }
  }, [selectedId, projects, loadAll]);

  return (
    <div data-testid="classic-core-app" className="flex h-screen flex-col bg-background text-foreground">
      <header className="flex h-11 shrink-0 items-center justify-between border-b border-border bg-surface px-4">
        <div className="flex items-center gap-2 text-sm font-semibold">
          <img src="/gladron_core_logo.png" alt="" width={24} height={18} />
          <span>Gladron Core Inspector</span>
        </div>
        <div className="flex items-center gap-2">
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
        </div>
      </header>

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
