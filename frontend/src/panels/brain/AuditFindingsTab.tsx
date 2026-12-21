import { ChevronDown, FileDiff, FileSearch } from "lucide-react";
import { Button, displayFile, EmptyState } from "../../components/ui/primitives";
import { useState } from "react";
import type { ReactElement } from "react";

import type { AuditFinding, PhaseBReport } from "../../api/brainApi";

const SEVERITIES: readonly string[] = ["all", "critical", "high", "medium", "low", "info"];

interface AuditFindingsTabProps {
  findings: AuditFinding[];
  report?: PhaseBReport | null;
  onReviewDiff: (finding: AuditFinding) => void;
}

export function AuditFindingsTab({
  findings,
  report,
  onReviewDiff,
}: AuditFindingsTabProps): ReactElement {
  const [severityFilter, setSeverityFilter] = useState("all");
  const filtered = findings.filter(
    (f) => severityFilter === "all" || f.severity === severityFilter,
  );

  return (
    <section data-testid="audit-findings-tab" className="space-y-3" aria-label="Audit findings">
      {report && (
        <div className="tile flex flex-wrap items-center gap-2 text-xs" data-testid="phase-b-status-bar">
          <span className={`chip ${report.ai_executed && !report.ai_error ? "success" : report.ai_error ? "warning" : "neutral"}`}>
            {report.ai_executed ? `AI Audited · ${report.model_used}` : `Deterministic · ${report.model_used}`}
          </span>
          {report.skeptic_model && (
            <span className="chip success" data-testid="cross-model-badge">
              Cross-Model Verified · {report.skeptic_model}
            </span>
          )}
          {!!report.filtered_false_positives && report.filtered_false_positives > 0 && (
            <span className="chip font-mono">
              {report.filtered_false_positives} FP filtered
            </span>
          )}
          {report.synthesis_applied && <span className="chip success">Brain Synthesis Merged</span>}
          {!!(report.tokens_in || report.tokens_out) && (
            <span className="chip font-mono">{report.tokens_in ?? 0} in / {report.tokens_out ?? 0} out tok</span>
          )}
          {report.ai_error && <span className="text-warning">{report.ai_error}</span>}
        </div>
      )}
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
          description={findings.length ? "Try a different severity." : "Run Deep Analyze, AI Synthesize & Integrate to inspect findings and proposed patches."}
          action={findings.length ? <Button variant="secondary" onClick={() => setSeverityFilter("all")}>Show all</Button> : undefined} />
      )}
      {filtered.map((f) => (
        <article key={f.id} data-testid={`finding-card-${f.id}`} className="tile flex flex-wrap items-start gap-4">
          <details className="group min-w-0 flex-1" open>
            <summary className="flex flex-wrap items-center gap-2">
              <ChevronDown size={15} className="-rotate-90 group-open:rotate-0" />
              <span className="chip uppercase" data-severity={f.severity}>{f.severity}</span>
              <span className="chip">{f.category}</span>
              {typeof f.risk_score === "number" && f.risk_score > 0 && (
                <span
                  data-testid={`risk-score-${f.id}`}
                  className={`chip font-mono ${f.risk_score >= 70 ? "danger" : f.risk_score >= 40 ? "warning" : "neutral"}`}
                >
                  Risk {f.risk_score}/100
                </span>
              )}
              {f.cross_model_verified && <span className="chip success">Cross-Model Verified</span>}
              <strong className="text-sm">{f.title}</strong>
              {f.applied && <span className="chip success">Applied</span>}
            </summary>
            <div className="mt-2 space-y-1.5 pl-6">
              {f.file_path && (
                <code className="chip">
                  {displayFile(f.file_path)}{f.line_range && ` · ${f.line_range}`}{f.span_id && ` · ${f.span_id}`}
                </code>
              )}
              <p className="text-muted">{f.explanation}</p>
              {f.invariant && (
                <p className="text-xs"><strong>Invariant:</strong> <span className="text-muted">{f.invariant}</span></p>
              )}
              {f.counterevidence && (
                <p className="text-xs"><strong>Skeptic / Counterevidence:</strong> <span className="text-muted">{f.counterevidence}</span></p>
              )}
              {f.verification && (
                <p className="text-xs"><strong>Verification:</strong> <code className="font-mono text-muted">{f.verification}</code></p>
              )}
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
