import { useEffect, useState, type ReactElement } from "react";
import { FileCode, Files, Search } from "lucide-react";
import { fetchProjectMemory, recallProjectMemory } from "../../api/brainApi";
import { Button, displayFile, EmptyState, Skeleton } from "../../components/ui/primitives";

interface MemoryInspectorTabProps {
  projectId: string;
}

const modes = ["search", "timeline", "get"] as const;

function recordStatus(line: string): ReactElement | null {
  let record: unknown;
  try {
    record = JSON.parse(line);
  } catch {
    return null;
  }
  if (!record || typeof record !== "object" || Array.isArray(record)) return null;
  const fields = Object.entries(record).filter(([key, value]) =>
    /^(status|valid_from|valid_to|tx_from|tx_to|recorded_at|superseded_at)$/.test(key)
      && (typeof value === "string" || value === null),
  );
  if (!fields.length) return null;
  return (
    <span className="mb-1 flex flex-wrap gap-1">
      {fields.map(([key, value]) => <span className="chip" key={key}>{key} · {value ?? "—"}</span>)}
    </span>
  );
}

export function MemoryFiles({ files }: { files: Record<string, string> }): ReactElement {
  const [chosen, setChosen] = useState("");
  const names = Object.keys(files);
  const selected = names.includes(chosen) ? chosen : names[0];
  if (!selected) return <EmptyState title="No portable memory files found yet." icon={<Files size={22} />}
    description="Integrate the project to create its .devbrain/ files." />;
  const content = files[selected] ?? "";
  return (
    <div className="memory-split surface">
      <nav aria-label="Memory files" className="space-y-1 p-3">
        <h2 className="micro mb-3">.devbrain/ Files</h2>
        {names.map((name) => (
          <button key={name} type="button" onClick={() => setChosen(name)}
            aria-current={selected === name ? "page" : undefined} className="nav-link font-mono">
            <FileCode size={14} /><span className="truncate">{displayFile(name)}</span>
          </button>
        ))}
      </nav>
      <div className="min-w-0">
        <h3 className="border-b border-border px-4 py-3 font-mono text-xs">{displayFile(selected)}</h3>
        <div className="memory-view" key={selected}>
          {selected.endsWith(".jsonl") ? content.split(/\r?\n/).filter(Boolean).map((line, i) => (
            <div key={i} className="mb-3">{recordStatus(line)}<pre>{line}</pre></div>
          )) : <pre>{content}</pre>}
        </div>
      </div>
    </div>
  );
}

export function MemoryInspectorTab({ projectId }: MemoryInspectorTabProps): ReactElement {
  const [files, setFiles] = useState<Record<string, string> | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<typeof modes[number]>("search");
  const [recallResult, setRecallResult] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    void fetchProjectMemory(projectId)
      .then((res) => { if (active) setFiles(res.files); })
      .catch(() => { if (active) setLoadError(true); });
    return () => { active = false; };
  }, [projectId]);

  const handleRecall = (): void => {
    if (!query.trim() || busy) return;
    setBusy(true);
    const ids = query.trim().split(/[\s,]+/).filter(Boolean);
    void recallProjectMemory(projectId, {
      query: query.trim(), mode, ...(mode === "search" ? {} : { ids }),
    })
      .then((res) => setRecallResult(JSON.stringify(res.result, null, 2)))
      .catch(() => setRecallResult("Recall failed. Check the query or record IDs."))
      .finally(() => setBusy(false));
  };

  return (
    <div data-testid="memory-inspector-tab" className="space-y-3">
      {loadError ? <p role="alert">Unable to load project memory.</p> : files
        ? <MemoryFiles files={files} /> : <Skeleton label="Loading project memory…" />}
      <section className="tile">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm">Live 3-Tier FTS5 Recall Tester</h2>
          <div className="segments" role="group" aria-label="Recall mode">
            {modes.map((item) => (
              <button type="button" key={item} className="capitalize" disabled={busy} aria-pressed={mode === item}
                onClick={() => { setMode(item); setRecallResult(""); }}>{item}</button>
            ))}
          </div>
        </div>
        <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); handleRecall(); }}>
          <input type="text" data-testid="recall-query-input" value={query} onChange={(e) => setQuery(e.target.value)}
            aria-label="Recall query" placeholder={mode === "search" ? "Search project memory" : "Comma-separated record IDs"}
            className="field flex-1 font-mono" />
          <Button type="submit" data-testid="recall-run-btn" icon={<Search size={14} />}
            loading={busy} disabled={!query.trim()}>Recall</Button>
        </form>
        {recallResult && <pre className="console mt-3 max-h-52 overflow-auto p-3 text-xs">{recallResult}</pre>}
      </section>
    </div>
  );
}
