/**
 * V6 Gladron Brain Execution & Independent Verification Card for Chat messages.
 */

import { useState, type ReactElement } from "react";

import type { RetryApprovalRequest, TaskLoopSummary } from "../../api/types";
import { Badge } from "../ui/primitives";

export interface TaskVerificationCardProps {
  verification: TaskLoopSummary;
  onRetryApproval?: ((payload: RetryApprovalRequest) => Promise<void> | void) | undefined;
}

function formatTokens(n: number): string {
  if (n >= 1_000) {
    return `${(n / 1_000).toFixed(1)}K`;
  }
  return String(n);
}

export function TaskVerificationCard({
  verification,
  onRetryApproval,
}: TaskVerificationCardProps): ReactElement {
  const [showDiff, setShowDiff] = useState(false);
  const [selectedError, setSelectedError] = useState<string | null>(null);
  const [showTicketOutput, setShowTicketOutput] = useState(false);
  const [guidance, setGuidance] = useState("");
  const [submittingDecision, setSubmittingDecision] = useState<"retry" | "abort" | null>(null);
  const [resolvedStatus, setResolvedStatus] = useState<"approved_retried" | "aborted" | null>(null);

  const retryTicket = verification.retry_ticket ?? null;
  const effectiveTicketStatus = resolvedStatus ?? retryTicket?.status ?? null;
  const isAwaitingApproval =
    verification.status === "halted_awaiting_retry_approval" &&
    retryTicket !== null &&
    effectiveTicketStatus === "pending";

  const isPassed = verification.status === "verified_passed";
  const isAutoFixed = isPassed && verification.attempts > 1;
  const statusLabel =
    effectiveTicketStatus === "aborted"
      ? "ABORTED BY USER (0 extra tok)"
      : effectiveTicketStatus === "approved_retried"
        ? "RETRY APPROVED"
        : isAwaitingApproval
          ? "HALTED — CONFIRMATION REQUIRED"
          : isAutoFixed
            ? `AUTO-FIXED (${verification.attempts}/${verification.max_attempts})`
            : isPassed
              ? `VERIFIED PASSED (${verification.attempts}/${verification.max_attempts})`
              : `HALTED (${verification.status})`;

  const statusTone = isPassed
    ? "success"
    : isAwaitingApproval
      ? "warning"
      : "danger";

  async function handleDecision(decision: "retry" | "abort"): Promise<void> {
    if (!retryTicket || !onRetryApproval || submittingDecision !== null) {
      return;
    }
    setSubmittingDecision(decision);
    try {
      await onRetryApproval({
        ticket_id: retryTicket.ticket_id,
        decision,
        additional_guidance:
          decision === "retry" && guidance.trim() ? guidance.trim() : undefined,
      });
      setResolvedStatus(decision === "retry" ? "approved_retried" : "aborted");
    } finally {
      setSubmittingDecision(null);
    }
  }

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

      {retryTicket && (
        <div
          data-testid="retry-approval-panel"
          className="mt-2.5 rounded-lg border border-amber-500/50 bg-amber-500/10 p-2.5 text-xs"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold text-amber-200">
              Halted — Confirmation Required (0 extra tokens spent)
            </span>
            <span className="font-mono text-[11px] text-amber-200/80">
              stage: {retryTicket.failed_stage} · code: {retryTicket.error_code} · spent:{" "}
              {formatTokens(retryTicket.tokens_in_so_far)} in /{" "}
              {formatTokens(retryTicket.tokens_out_so_far)} out
            </span>
          </div>
          {retryTicket.suggested_action && (
            <p className="mt-1 text-[11px] text-amber-100/90">
              {retryTicket.suggested_action}
            </p>
          )}
          {retryTicket.error_output && (
            <div className="mt-1.5">
              <button
                type="button"
                data-testid="toggle-retry-ticket-error"
                onClick={() => setShowTicketOutput((prev) => !prev)}
                className="text-[11px] font-medium text-amber-300 hover:underline"
              >
                {showTicketOutput ? "Hide error output" : "Show error output"}
              </button>
              {showTicketOutput && (
                <pre
                  data-testid="retry-ticket-error-output"
                  className="mt-1 max-h-40 overflow-auto rounded border border-rose-500/40 bg-black/60 p-2 font-mono text-[11px] text-rose-200"
                >
                  {retryTicket.error_output}
                </pre>
              )}
            </div>
          )}

          {effectiveTicketStatus === "pending" && (
            <div className="mt-2 space-y-2">
              <input
                type="text"
                data-testid="retry-approval-guidance-input"
                value={guidance}
                onChange={(e) => setGuidance(e.target.value)}
                disabled={submittingDecision !== null}
                placeholder="Optional hint for retry..."
                className="w-full rounded border border-border bg-background px-2.5 py-1 text-xs text-foreground placeholder-muted focus:outline-none focus:ring-1 focus:ring-amber-400"
              />
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  data-testid="retry-approval-confirm-btn"
                  disabled={submittingDecision !== null}
                  onClick={() => void handleDecision("retry")}
                  className="rounded border border-amber-400/60 bg-amber-500/20 px-2.5 py-1 font-medium text-amber-100 transition hover:bg-amber-500/30 disabled:opacity-50"
                >
                  {submittingDecision === "retry"
                    ? "Retrying once..."
                    : "Error Occurred — Retry Once?"}
                </button>
                <button
                  type="button"
                  data-testid="retry-approval-abort-btn"
                  disabled={submittingDecision !== null}
                  onClick={() => void handleDecision("abort")}
                  className="rounded border border-rose-500/50 bg-rose-500/15 px-2.5 py-1 font-medium text-rose-200 transition hover:bg-rose-500/25 disabled:opacity-50"
                >
                  {submittingDecision === "abort"
                    ? "Aborting..."
                    : "Abort & Keep Halted"}
                </button>
              </div>
            </div>
          )}
        </div>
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
