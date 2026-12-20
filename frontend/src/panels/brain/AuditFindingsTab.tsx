import { useState } from "react";
import type { ReactElement } from "react";

import type { AuditFinding } from "../../api/brainApi";

const SEVERITIES: readonly string[] = ["all", "critical", "high", "medium", "low"];

interface AuditFindingsTabProps {
  findings: AuditFinding[];
  onReviewDiff: (finding: AuditFinding) => void;
}

export function AuditFindingsTab({
  findings,
  onReviewDiff,
}: AuditFindingsTabProps): ReactElement {
  const [severityFilter, setSeverityFilter] = useState("all");
  const filtered = findings.filter(
    (f) => severityFilter === "all" || f.severity === severityFilter,
  );

  return (
    <div data-testid="audit-findings-tab" className="space-y-3 text-xs">
      <div className="flex flex-wrap gap-1.5">
        {SEVERITIES.map((sev) => (
          <button
            key={sev}
            type="button"
            data-testid={`severity-filter-${sev}`}
            onClick={() => setSeverityFilter(sev)}
            className={`rounded border px-2 py-0.5 text-[10px] uppercase ${
              severityFilter === sev
                ? "border-accent bg-accent/15 text-foreground"
                : "border-border text-muted"
            }`}
          >
            {sev}
          </button>
        ))}
      </div>

      {filtered.length === 0 ? (
        <div className="rounded border border-dashed border-border p-4 text-muted">
          No findings match this filter.
        </div>
      ) : (
        <div className="space-y-2">
          {filtered.map((f) => (
            <div
              key={f.id}
              data-testid={`finding-card-${f.id}`}
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-surface p-3"
            >
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-amber-300">
                    {f.severity}
                  </span>
                  <span className="rounded bg-muted/20 px-1.5 py-0.5 text-[10px] text-muted">
                    {f.category}
                  </span>
                  <span className="font-semibold">{f.title}</span>
                </div>
                <div className="mt-1 text-muted">{f.explanation}</div>
                {f.file_path && (
                  <div className="mt-0.5 font-mono text-[10px] text-muted">{f.file_path}</div>
                )}
              </div>
              <button
                type="button"
                data-testid={`review-diff-${f.id}`}
                onClick={() => onReviewDiff(f)}
                className="rounded border border-accent px-2.5 py-1 text-xs font-medium text-accent hover:bg-accent/10"
              >
                Review Diff
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
