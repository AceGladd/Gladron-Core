import { ChevronDown, FileDiff, FileSearch } from "lucide-react";
import { Button, displayFile, EmptyState } from "../../components/ui/primitives";
import { useState } from "react";
import type { ReactElement } from "react";

import type { AuditFinding } from "../../api/brainApi";

const SEVERITIES: readonly string[] = ["all", "critical", "high", "medium", "low", "info"];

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
    <section data-testid="audit-findings-tab" className="space-y-3" aria-label="Audit findings">
      <div className="flex flex-wrap gap-1.5">
        {SEVERITIES.map((sev) => (
          <button key={sev} type="button" data-testid={`severity-filter-${sev}`}
            onClick={() => setSeverityFilter(sev)} aria-pressed={severityFilter === sev}
            className="filter capitalize" data-severity={sev}>
            {sev} <span className="font-mono">{findings.filter((f) => sev === "all" || sev === f.severity).length}</span>
          </button>
        ))}
      </div>
      {!filtered.length && (
        <EmptyState title="No findings match this filter." icon={<FileSearch size={22} />}
          description={findings.length ? "Try a different severity." : "Include Phase B in your next run to inspect proposed changes."}
          action={findings.length ? <Button variant="secondary" onClick={() => setSeverityFilter("all")}>Show all</Button> : undefined} />
      )}
      {filtered.map((f) => (
        <article key={f.id} data-testid={`finding-card-${f.id}`} className="tile flex flex-wrap items-start gap-4">
          <details className="group min-w-0 flex-1" open>
            <summary className="flex flex-wrap items-center gap-2">
              <ChevronDown size={15} className="-rotate-90 group-open:rotate-0" />
              <span className="chip uppercase" data-severity={f.severity}>{f.severity}</span>
              <span className="chip">{f.category}</span>
              <strong className="text-sm">{f.title}</strong>
              {f.applied && <span className="chip success">Applied</span>}
            </summary>
            <div className="mt-2 pl-6">
              {f.file_path && <code className="chip">{displayFile(f.file_path)}{f.line_range && ` · ${f.line_range}`}</code>}
              <p className="mt-2 text-muted">{f.explanation}</p>
            </div>
          </details>
          <Button data-testid={`review-diff-${f.id}`} onClick={() => onReviewDiff(f)} icon={<FileDiff size={15} />}>
            Review Patch
          </Button>
        </article>
      ))}
    </section>
  );
}
