/**
 * Minimal Chat Verification & Error Card.
 *
 * - Passing runs: sleek 1-line status with optional Diff toggle.
 * - Failed / Halted runs: clean crimson error box with copyable message only
 *   (no gate pill clutter, no amber confirmation box, no red diff links).
 */

import { useState, type ReactElement } from "react";

import type { RetryApprovalRequest, TaskLoopSummary } from "../../api/types";

export interface TaskVerificationCardProps {
  verification: TaskLoopSummary;
  onRetryApproval?: ((payload: RetryApprovalRequest) => Promise<void> | void) | undefined;
}

export function TaskVerificationCard({
  verification,
}: TaskVerificationCardProps): ReactElement {
  const [showDiff, setShowDiff] = useState(false);
  const [copied, setCopied] = useState(false);

  const isPassed = verification.status === "verified_passed";

  if (isPassed) {
    const fileCount = verification.files_changed.length;
    return (
      <div
        data-testid="task-verification-card"
        className="mt-1.5 rounded-lg border border-border bg-card/60 px-3 py-1.5 text-[11px] transition-colors duration-150"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5 font-mono text-[11px] text-muted">
            <span
              data-testid="verification-status-badge"
              className="font-medium text-emerald-400"
            >
              ✓ Verified
            </span>
            {fileCount > 0 && (
              <span>
                · {fileCount} file{fileCount === 1 ? "" : "s"}
              </span>
            )}
          </div>

          {verification.unified_diff && (
            <button
              type="button"
              data-testid="toggle-verification-diff"
              onClick={() => setShowDiff((prev) => !prev)}
              className="shrink-0 cursor-pointer rounded border border-transparent px-1.5 py-0.5 font-mono text-[10px] font-medium text-muted transition-colors duration-150 hover:border-border hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
            >
              {showDiff ? "Hide Diff" : "Diff"}
            </button>
          )}
        </div>

        {showDiff && verification.unified_diff && (
          <pre
            data-testid="verification-diff-view"
            className="mt-2 max-h-64 overflow-auto rounded-md border border-border bg-background/80 p-2 font-mono text-[11px] text-foreground/90"
          >
            {verification.unified_diff}
          </pre>
        )}
      </div>
    );
  }

  const failedGateExcerpt = verification.gate_results.find((g) => !g.passed)?.error_excerpt;
  const errorMessage =
    verification.halt_reason ||
    verification.retry_ticket?.error_output ||
    failedGateExcerpt ||
    `Verification failed (${verification.status})`;

  const handleCopyError = (): void => {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      void navigator.clipboard.writeText(errorMessage);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1_500);
    }
  };

  return (
    <div
      data-testid="task-verification-card"
      role="alert"
      className="mt-1.5 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-200"
    >
      <div className="flex items-start justify-between gap-2">
        <pre
          data-testid="verification-halt-reason"
          className="min-w-0 flex-1 whitespace-pre-wrap break-words font-mono text-[11px] leading-relaxed text-rose-200"
        >
          {errorMessage}
        </pre>
        <button
          type="button"
          data-testid="copy-verification-error"
          onClick={handleCopyError}
          className="shrink-0 cursor-pointer rounded border border-rose-500/30 bg-rose-500/10 px-2 py-0.5 font-mono text-[10px] text-rose-200 transition-colors hover:bg-rose-500/20"
        >
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
    </div>
  );
}
