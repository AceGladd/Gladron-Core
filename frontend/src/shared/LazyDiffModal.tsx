import { Suspense, lazy, useState } from "react";
import type { ReactElement } from "react";

import type { AuditFinding } from "../api/brainApi";

const LazyMonacoDiff = lazy(async () => {
  const mod = await import("@monaco-editor/react");
  return { default: mod.DiffEditor };
});

interface LazyDiffModalProps {
  finding: AuditFinding;
  onApprove: (replacementContent: string) => Promise<void>;
  onReject: () => void;
}

export function LazyDiffModal({
  finding,
  onApprove,
  onReject,
}: LazyDiffModalProps): ReactElement {
  const [replacement, setReplacement] = useState(
    finding.proposed_patch_diff ?? "",
  );
  const [busy, setBusy] = useState(false);

  const handleApprove = (): void => {
    setBusy(true);
    void onApprove(replacement).finally(() => setBusy(false));
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`Review diff for ${finding.title}`}
      data-testid="lazy-diff-modal"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4"
    >
      <div className="flex max-h-[90vh] w-full max-w-5xl flex-col rounded-lg border border-border bg-surface text-foreground shadow-2xl">
        <div className="flex items-center justify-between border-b border-border px-4 py-3">
          <div>
            <div className="text-sm font-semibold">{finding.title}</div>
            <div className="text-xs text-muted">
              {finding.severity.toUpperCase()} · {finding.category} ·{" "}
              {finding.file_path ?? "repo"}
            </div>
          </div>
          <button
            type="button"
            onClick={onReject}
            className="rounded border border-border px-2 py-1 text-xs text-muted hover:text-foreground"
          >
            Close
          </button>
        </div>

        <div className="border-b border-border px-4 py-2 text-xs text-muted">
          {finding.explanation}
        </div>

        <div className="h-72 w-full overflow-hidden border-b border-border bg-background">
          <Suspense
            fallback={
              <div className="flex h-full items-center justify-center text-xs text-muted">
                Loading Monaco diff viewer…
              </div>
            }
          >
            <LazyMonacoDiff
              height="100%"
              language="markdown"
              theme="vs-dark"
              original={finding.explanation}
              modified={replacement}
              options={{ readOnly: true, minimap: { enabled: false } }}
            />
          </Suspense>
        </div>

        <div className="px-4 py-2">
          <label className="mb-1 block text-xs font-medium text-muted" htmlFor="diff-replacement">
            Approved Replacement Content
          </label>
          <textarea
            id="diff-replacement"
            rows={4}
            value={replacement}
            onChange={(e) => setReplacement(e.target.value)}
            className="w-full rounded border border-border bg-background p-2 font-mono text-xs text-foreground"
          />
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-border px-4 py-3">
          <button
            type="button"
            data-testid="diff-reject-btn"
            onClick={onReject}
            className="rounded border border-border px-3 py-1.5 text-xs hover:bg-muted/20"
          >
            Reject
          </button>
          <button
            type="button"
            data-testid="diff-approve-btn"
            disabled={busy || !replacement.trim()}
            onClick={handleApprove}
            className="rounded bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50"
          >
            {busy ? "Applying…" : "Approve & Apply"}
          </button>
        </div>
      </div>
    </div>
  );
}
