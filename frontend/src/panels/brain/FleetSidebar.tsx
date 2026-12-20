import { FolderOpen, Layers3, Plus, RefreshCw } from "lucide-react";
import { Button, displayFile } from "../../components/ui/primitives";
import { useState } from "react";
import type { ReactElement } from "react";

import { pickFolder } from "../../api/brainApi";
import type { FleetProject, IdeName, ProjectHealthLedger } from "../../api/brainApi";

interface FleetSidebarProps {
  projects: FleetProject[];
  languages: string[];
  healthByProject: Record<string, ProjectHealthLedger>;
  selectedId: string | null;
  selectedIdes: IdeName[];
  companionEnabled: boolean;
  onSelect: (id: string) => void;
  onAttach: (repoRoot: string, ides: IdeName[], companion: boolean) => Promise<void>;
  onUpgradeAll: () => Promise<void>;
}

const abbreviations: Record<string, string> = { TypeScript: "TS", JavaScript: "JS", Python: "Py" };

export function FleetSidebar({
  projects, selectedId, selectedIdes, companionEnabled, languages, healthByProject, onSelect, onAttach, onUpgradeAll,
}: FleetSidebarProps): ReactElement {
  const [manualPath, setManualPath] = useState("");
  const [busy, setBusy] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [upgrading, setUpgrading] = useState(false);
  const [error, setError] = useState("");

  const handleBrowse = (): void => {
    if (browsing) return;
    setError("");
    setBrowsing(true);
    void pickFolder()
      .then((res) => {
        if (res.path) {
          setManualPath(res.path);
        }
      })
      .catch((err: unknown) => {
        const msg = err instanceof Error ? err.message : "";
        setError(msg || "Folder picker unavailable. Enter a repository path.");
      })
      .finally(() => setBrowsing(false));
  };

  const handleAttach = (): void => {
    const trimmed = manualPath.trim();
    if (!trimmed || busy) return;
    setError("");
    setBusy(true);
    void onAttach(trimmed, selectedIdes, companionEnabled)
      .then(() => setManualPath(""))
      .catch((err: unknown) => {
        const msg = err instanceof Error ? err.message : "";
        setError(msg || "Could not attach project. Check the repository path.");
      })
      .finally(() => setBusy(false));
  };

  const handleUpgrade = (): void => {
    setError("");
    setUpgrading(true);
    void onUpgradeAll()
      .catch(() => setError("Fleet upgrade failed. Check the project health reports."))
      .finally(() => setUpgrading(false));
  };

  return (
    <aside data-testid="fleet-sidebar" className="rail">
      <div className="flex items-center gap-2">
        <Layers3 size={16} className="text-muted" />
        <h2 className="micro">Project Fleet</h2>
        <span className="chip ml-auto font-mono">{projects.length}</span>
      </div>
      <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); handleAttach(); }}>
        <div className="flex items-center gap-1">
          <input type="text" id="attach-path" data-testid="attach-repo-input" autoComplete="off" spellCheck={false}
            value={manualPath} onChange={(e) => setManualPath(e.target.value)}
            aria-label="Repository path" placeholder="C:\path\to\repo (or click Browse)" className="field flex-1 font-mono" />
          <button type="button" data-testid="browse-repo-btn" onClick={handleBrowse} disabled={browsing}
            className="icon-btn" title="Browse folder" aria-label="Browse">
            <FolderOpen size={17} />
          </button>
        </div>
        <Button type="submit" variant="brand" data-testid="attach-project-btn" icon={<Plus size={16} />}
          className="w-full" loading={busy} disabled={!manualPath.trim()}
          title={!manualPath.trim() ? "Enter a repository path or click Browse first" : "Attach this project"}>
          Attach Project
        </Button>
      </form>
      {error && <p role="alert" className="text-xs text-danger">{error}</p>}
      <div className="min-h-0 flex-1 space-y-2 overflow-y-auto p-1">
        {projects.length === 0 && <p className="text-center text-xs text-muted">No projects attached yet.</p>}
        {projects.map((p) => {
          const active = p.id === selectedId;
          const status = healthByProject[p.id]?.overall_status ?? p.last_health_status;
          const stack = active && languages.length ? languages : p.selected_ides;
          return (
            <button key={p.id} type="button" data-testid={`fleet-project-${p.id}`} onClick={() => onSelect(p.id)}
              className="project-row" aria-current={active ? "page" : undefined}>
              <span className="flex items-center gap-2.5">
                <span className="dot" data-status={status} role="img" aria-label={status} title={status} />
                <strong className="truncate text-sm">{p.name}</strong>
              </span>
              <code className="my-1 block truncate text-[11px] text-muted">{displayFile(p.repo_root)}</code>
              <span className="mt-2 flex flex-wrap gap-1">
                {stack.slice(0, 3).map((item) => (
                  <span key={item} className="chip capitalize">{abbreviations[item] ?? item}</span>
                ))}
              </span>
            </button>
          );
        })}
      </div>
      <Button variant="secondary" data-testid="fleet-upgrade-all-btn" onClick={handleUpgrade}
        loading={upgrading} icon={<RefreshCw size={14} />}>Fleet Upgrade All</Button>
    </aside>
  );
}
