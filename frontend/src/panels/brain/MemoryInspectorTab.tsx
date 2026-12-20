import { useEffect, useState } from "react";
import type { ReactElement } from "react";

import { fetchProjectMemory, recallProjectMemory } from "../../api/brainApi";

interface MemoryInspectorTabProps {
  projectId: string;
}

export function MemoryInspectorTab({ projectId }: MemoryInspectorTabProps): ReactElement {
  const [files, setFiles] = useState<Record<string, string>>({});
  const [selectedFile, setSelectedFile] = useState<string>("");
  const [query, setQuery] = useState("");
  const [recallResult, setRecallResult] = useState<string>("");

  useEffect(() => {
    void fetchProjectMemory(projectId)
      .then((res) => {
        setFiles(res.files);
        const first = Object.keys(res.files)[0] ?? "";
        setSelectedFile(first);
      })
      .catch(() => undefined);
  }, [projectId]);

  const handleRecall = (): void => {
    if (!query.trim()) return;
    void recallProjectMemory(projectId, { query: query.trim(), mode: "search" })
      .then((res) => setRecallResult(JSON.stringify(res.result, null, 2)))
      .catch((err) => setRecallResult(err instanceof Error ? err.message : String(err)));
  };

  return (
    <div data-testid="memory-inspector-tab" className="grid grid-cols-1 gap-3 text-xs lg:grid-cols-3">
      <div className="rounded border border-border bg-surface p-2">
        <div className="mb-1.5 font-semibold uppercase tracking-wide text-muted">
          .devbrain/ Files
        </div>
        <div className="space-y-1">
          {Object.keys(files).map((name) => (
            <button
              key={name}
              type="button"
              onClick={() => setSelectedFile(name)}
              className={`block w-full rounded px-2 py-1 text-left font-mono ${
                selectedFile === name ? "bg-accent/15 text-foreground" : "text-muted hover:text-foreground"
              }`}
            >
              {name}
            </button>
          ))}
        </div>
      </div>

      <div className="space-y-3 lg:col-span-2">
        <pre className="max-h-56 overflow-auto rounded border border-border bg-background p-3 font-mono text-[11px]">
          {selectedFile ? files[selectedFile] : "No portable memory files found yet."}
        </pre>

        <div className="rounded border border-border bg-surface p-3">
          <div className="mb-1.5 font-semibold uppercase tracking-wide text-muted">
            Live 3-Tier FTS5 Recall Tester
          </div>
          <div className="flex gap-2">
            <input
              type="text"
              data-testid="recall-query-input"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              aria-label="Recall query"
              className="flex-1 rounded border border-border bg-background px-2 py-1 text-xs"
            />
            <button
              type="button"
              data-testid="recall-run-btn"
              onClick={handleRecall}
              className="rounded bg-accent px-3 py-1 text-xs font-medium text-white"
            >
              Recall
            </button>
          </div>
          {recallResult && (
            <pre className="mt-2 max-h-40 overflow-auto rounded bg-background p-2 font-mono text-[10px]">
              {recallResult}
            </pre>
          )}
        </div>
      </div>
    </div>
  );
}
