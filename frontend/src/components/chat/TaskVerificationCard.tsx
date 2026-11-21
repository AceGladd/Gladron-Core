/**
 * V6 Gladron Brain Execution & Independent Verification Card for Chat messages.
 */

import { useState, type ReactElement } from "react";

import type { TaskLoopSummary } from "../../api/types";
import { Badge } from "../ui/primitives";

export interface TaskVerificationCardProps {
  verification: TaskLoopSummary;
}

function formatTokens(n: number): string {
  if (n >= 1_000) {
    return `${(n / 1_000).toFixed(1)}K`;
  }
  return String(n);
}

export function TaskVerificationCard({
  verification,
}: TaskVerificationCardProps): ReactElement {
  const [showDiff, setShowDiff] = useState(false);
  const [selectedError, setSelectedError] = useState<string | null>(null);

  const isPassed = verification.status === "verified_passed";
  const isAutoFixed = isPassed && verification.attempts > 1;
  const statusLabel = isAutoFixed
    ? `AUTO-FIXED (${verification.attempts}/${verification.max_attempts})`
    : isPassed
      ? `VERIFIED PASSED (${verification.attempts}/${verification.max_attempts})`
      : `HALTED (${verification.status})`;

  const statusTone = isPassed ? "success" : "danger";

  const logSavingsPct =
    verification.raw_log_tokens > 0 &&
    verification.raw_log_tokens > verification.sliced_log_tokens
      ? Math.round(
          ((verification.raw_log_tokens - verification.sliced_log_tokens) /
            verification.raw_log_tokens) *
            100,
        )
      : null;

  return (
    <div
      data-testid="task-verification-card"
      className="mt-2 rounded-lg border border-border/80 bg-background/60 p-3 text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span data-testid="verification-status-badge">
            <Badge tone={statusTone}>{statusLabel}</Badge>
          </span>
          <span className="font-mono text-[11px] text-muted">
            worker: {verification.worker_tool}
          </span>
          {verification.gear_used && (
            <span data-testid="verification-gear-badge">
              <Badge tone="info">
                {verification.gear_used === "tier0"
                  ? "Tier-0 Auto-Fixed (0 tok)"
                  : verification.gear_used === "gear1_direct"
                    ? "Gear 1 Direct"
                    : verification.gear_used === "gear2_cli"
                      ? "Gear 2 CLI"
                      : verification.gear_used}
              </Badge>
            </span>
          )}
          {typeof verification.diff_coverage_pct === "number" && (
            <span className="text-[11px] text-emerald-300" data-testid="verification-diff-cov">
              · Diff Cov: {Math.round(verification.diff_coverage_pct)}%
            </span>
          )}
          {typeof verification.flakes_quarantined === "number" &&
            verification.flakes_quarantined > 0 && (
              <span className="text-[11px] text-amber-300" data-testid="verification-flakes">
                · Flakes Quarantined: {verification.flakes_quarantined}
              </span>
            )}
          {verification.files_changed.length > 0 && (
            <span className="text-[11px] text-muted">
              · {verification.files_changed.length} file
              {verification.files_changed.length === 1 ? "" : "s"}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2 text-[11px] text-muted">
          {verification.prompt_tokens_estimated > 0 && (
            <span>Prompt: {formatTokens(verification.prompt_tokens_estimated)} tok</span>
          )}
          {logSavingsPct !== null && <span>· Log Slice: {logSavingsPct}% saved</span>}
          {verification.brain_updated && (
            <span className="font-medium text-emerald-400">· Brain Updated ✓</span>
          )}
        </div>
      </div>

      {verification.gate_results.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-1.5" data-testid="verification-gate-pills">
          {verification.gate_results.map((gate, idx) => (
            <button
              key={`${gate.stage}-${gate.tool}-${idx}`}
              type="button"
              onClick={() =>
                setSelectedError(
                  gate.error_excerpt
                    ? selectedError === gate.error_excerpt
                      ? null
                      : gate.error_excerpt
                    : null,
                )
              }
              className={`rounded border px-2 py-0.5 font-mono text-[11px] transition ${
                gate.passed
                  ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
                  : "border-rose-500/50 bg-rose-500/10 text-rose-300 hover:bg-rose-500/20"
              }`}
              title={gate.error_excerpt ?? `${gate.stage} (${gate.duration_ms}ms)`}
            >
              {gate.tool} {gate.passed ? "✓" : "✗"}
            </button>
          ))}
        </div>
      )}

      {selectedError && (
        <pre
          data-testid="verification-gate-excerpt"
          className="mt-2 max-h-40 overflow-auto rounded border border-rose-500/40 bg-black/50 p-2 font-mono text-[11px] text-rose-200"
        >
          {selectedError}
        </pre>
      )}

      {verification.halt_reason && (
        <p className="mt-2 text-[11px] text-rose-300" data-testid="verification-halt-reason">
          {verification.halt_reason}
        </p>
      )}

      {verification.unified_diff && (
        <div className="mt-2 border-t border-border/60 pt-2">
          <button
            type="button"
            data-testid="toggle-verification-diff"
            onClick={() => setShowDiff((prev) => !prev)}
            className="text-[11px] font-medium text-primary hover:underline"
          >
            {showDiff ? "Hide unified diff" : "Inspect verified git diff"} (
            {verification.files_changed.join(", ")})
          </button>
          {showDiff && (
            <pre
              data-testid="verification-diff-view"
              className="mt-2 max-h-64 overflow-auto rounded border border-border bg-black/60 p-2 font-mono text-[11px] text-foreground/90"
            >
              {verification.unified_diff}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}
