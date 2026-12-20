import type { ReactElement } from "react";

import type { ProjectHealthLedger } from "../../api/brainApi";

interface ComponentHealthTabProps {
  ledger: ProjectHealthLedger | null;
  onReverify: () => void;
  onRollback: () => void;
}

function badgeClass(status: string): string {
  if (status === "GREEN") return "bg-emerald-600/20 text-emerald-400";
  if (status === "ACTION_REQUIRED") return "bg-amber-500/20 text-amber-300";
  if (status === "FAIL") return "bg-rose-500/20 text-rose-300";
  return "bg-muted/20 text-muted";
}

export function ComponentHealthTab({
  ledger,
  onReverify,
  onRollback,
}: ComponentHealthTabProps): ReactElement {
  return (
    <div data-testid="component-health-tab" className="space-y-3">
      <div className="flex items-center justify-between">
        <div className="text-xs text-muted">
          {ledger
            ? `Last verified: ${ledger.checked_at} · Overall: ${ledger.overall_status}`
            : "Run Deep Analyze, Integrate & Verify to populate live component health."}
        </div>
        <div className="flex gap-2">
          <button
            type="button"
            data-testid="reverify-all-btn"
            onClick={onReverify}
            className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
          >
            Re-Verify All
          </button>
          <button
            type="button"
            data-testid="rollback-backup-btn"
            onClick={onRollback}
            className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
          >
            Rollback Backup
          </button>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-2 md:grid-cols-2 lg:grid-cols-3">
        {(ledger?.components ?? []).map((comp) => (
          <div
            key={comp.id}
            data-testid={`health-card-${comp.id}`}
            className="rounded-lg border border-border bg-surface p-3 text-xs"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="font-semibold">{comp.label}</span>
              <span className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${badgeClass(comp.status)}`}>
                {comp.status}
              </span>
            </div>
            <div className="mt-1 text-muted">{comp.detail}</div>
            {comp.latency_ms > 0 && (
              <div className="mt-1 font-mono text-[10px] text-muted">{comp.latency_ms} ms</div>
            )}
            {comp.action_hint && (
              <div className="mt-1.5 rounded bg-amber-500/10 px-2 py-1 text-[10px] text-amber-300">
                {comp.action_hint}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
