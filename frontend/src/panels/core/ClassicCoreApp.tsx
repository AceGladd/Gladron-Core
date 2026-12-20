import { Blocks, BookOpen, Braces, Network, RefreshCw } from "lucide-react";
import { Button, EmptyState, Skeleton } from "../../components/ui/primitives";
import { MemoryFiles } from "../brain/MemoryInspectorTab";
import { useEffect, useState } from "react";
import type { ReactElement } from "react";

import { StudioBar } from "../../components/shell/WindowTitleBar";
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

  const loading = useCoreStore((s) => s.loading);
  const healthByProject = useBrainFleetStore((s) => s.healthByProject);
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

  const project = projects.find((p) => p.id === selectedId) ?? projects[0];
  const sections = [
    ["memory", ".devbrain/ Inspector", BookOpen],
    ["hooks", "Hook JSONL Log", Braces],
    ["mcp", "MCP & SEP-2640 Skills", Network],
  ] as const;
  return (
    <div data-testid="classic-core-app" className="flex h-screen flex-col">
      <StudioBar mode="core" project={project?.name} ready={sessionStatus === "ready"}
        components={project ? healthByProject[project.id]?.components : undefined} onGoHome={onGoHome}
        onSwitch={onSwitchToBrain} onOpenSettings={onOpenSettings} />
      <div className="flex min-h-0 flex-1">
        <aside className="rail">
          <h2 className="micro">Core inspector</h2>
          <nav className="space-y-1" aria-label="Core inspector">
            {sections.map(([key, label, Icon]) => (
              <button key={key} type="button" onClick={() => setSection(key)} className="nav-link"
                aria-current={section === key ? "page" : undefined}>
                <Icon size={16} />{label}
              </button>
            ))}
          </nav>
        </aside>
        <main className="studio-main">
          <div className="workspace">
            <div className="flex items-center justify-between gap-3">
              <h1 className="text-[24px]">
                {section === "hooks" ? "Hook JSONL Decision Log" : section === "memory" ? "Project memory" : "MCP & SEP-2640 Skills"}
              </h1>
              {project && <Button variant="secondary" size="sm" icon={<RefreshCw size={13} />}
                disabled={loading} onClick={() => void loadAll(project.id)}>Refresh</Button>}
            </div>
            {loading ? <Skeleton label="Loading inspector…" /> : !project ? (
              <EmptyState title="No project attached" description="Attach a project in Brain to inspect its memory, hooks and tools."
                action={<Button onClick={onSwitchToBrain}>Open Brain</Button>} />
            ) : section === "memory" ? (
              <MemoryFiles key={project.id} files={memoryFiles} />
            ) : section === "hooks" ? (
              <HookTable logs={hookLogs} />
            ) : mcpInspect ? (
              <div className="grid gap-4 lg:grid-cols-2">
                <article className="tile lg:col-span-2">
                  <h2 className="mb-3 flex items-center gap-2 text-base"><Network size={17} />server/discover</h2>
                  <pre className="console max-h-60 overflow-auto p-3 text-xs">{JSON.stringify(mcpInspect.discover, null, 2)}</pre>
                </article>
                <InspectorList title="MCP tools" items={mcpInspect.tools} />
                <InspectorList title="SEP-2640 Skills" items={mcpInspect.skills} />
              </div>
            ) : <EmptyState title="MCP inspector idle." description="Refresh to request server discovery." />}
          </div>
        </main>
      </div>
    </div>
  );
}

type Entry = Record<string, unknown>;

function field(item: Entry, ...keys: string[]): string {
  for (const key of keys) {
    const value = item[key];
    if (typeof value === "string" || typeof value === "number") return String(value);
  }
  return "—";
}

function InspectorList({ title, items }: { title: string; items: Entry[] }): ReactElement {
  return (
    <section className="tile space-y-2">
      <h2 className="mb-3 flex items-center gap-2 text-base"><Blocks size={17} />{title} <span className="chip">{items.length}</span></h2>
      {!items.length && <p className="text-muted">No entries reported.</p>}
      {items.map((entry, i) => (
        <details key={i} className="console p-3 text-xs">
          <summary className="font-mono">{field(entry, "name", "id", "title")}</summary>
          <pre className="mt-2 text-muted">{JSON.stringify(entry, null, 2)}</pre>
        </details>
      ))}
    </section>
  );
}

function HookTable({ logs }: { logs: Entry[] }): ReactElement {
  if (!logs.length) return <EmptyState title="No hook decisions recorded yet." icon={<Braces size={20} />}
    description="Refresh after running a managed IDE hook." />;
  return (
    <div className="surface max-h-[75vh] overflow-auto">
      <table aria-label="Hook decisions" className="studio-table font-mono text-xs">
        <thead><tr><th>Time</th><th>Decision</th><th>Hook</th><th>Latency</th><th>Record</th></tr></thead>
        <tbody>
          {logs.map((entry, i) => {
            const decision = field(entry, "decision", "action", "verdict").toUpperCase();
            const latency = field(entry, "latency_ms", "duration_ms", "elapsed_ms");
            return (
              <tr key={i}>
                <td>{field(entry, "timestamp", "ts", "time")}</td>
                <td><span className={`chip ${decision === "ALLOW" ? "success" : decision === "DENY" ? "danger" : "neutral"}`}>
                  {decision}
                </span></td>
                <td>{field(entry, "hook", "event", "tool", "tool_name")}</td>
                <td>{latency}{latency !== "—" && " ms"}</td>
                <td><details><summary>JSONL</summary><pre className="mt-2 max-w-md">{JSON.stringify(entry)}</pre></details></td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
