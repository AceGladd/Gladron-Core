/**
 * Inline V5 Verified Update result card showing verification status,
 * touched files, collapsible unified diff, and 1-click Apply / Rollback actions.
 * Intentionally omits any token, cost, or savings counters.
 */

import { useState, type ReactElement } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileCode2,
  RotateCcw,
  ShieldCheck,
  TriangleAlert,
  X,
} from "lucide-react";

import type { HarnessUpdateResponse } from "../../api/types";
import { Badge, Button } from "../ui/primitives";

export type StagedLifecycleStatus = "staged" | "applied" | "rolled_back";

export interface HarnessStagedCardProps {
  promptText: string;
  response: HarnessUpdateResponse;
  stageStatus: StagedLifecycleStatus;
  busy: boolean;
  actionError: string | null;
  onApply: (stageId: string) => void;
  onRollback: (stageId: string) => void;
  onDismiss: () => void;
}

export function HarnessStagedCard({
  promptText,
  response,
  stageStatus,
  busy,
  actionError,
  onApply,
  onRollback,
  onDismiss,
}: HarnessStagedCardProps): ReactElement {
  const [diffExpanded, setDiffExpanded] = useState(true);

  const change = response.change_result;
  const accepted = change?.accepted ?? false;
  const files = change?.files_touched ?? [];
  const diffText = change?.unified_diff?.trim() ?? "";
  const review = change?.review_verdict ?? null;
  const stageId = response.stage_id;

  const summaryText =
    change?.assistant_summary?.trim() ||
    change?.verification_summary?.trim() ||
    response.ask_response?.answer?.trim() ||
    "Verification finished.";

  return (
    <div
      data-testid="harness-staged-card"
      className="mb-2 rounded-xl border border-border bg-card/95 p-3 text-xs shadow-lg"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          {accepted ? (
            <Badge tone="success">
              <span className="inline-flex items-center gap-1">
                <CheckCircle2 size={11} aria-hidden="true" />
                Verified Update
              </span>
            </Badge>
          ) : (
            <Badge tone="danger">
              <span className="inline-flex items-center gap-1">
                <TriangleAlert size={11} aria-hidden="true" />
                Needs Attention
              </span>
            </Badge>
          )}

          {review && review.approved && (
            <Badge tone="info">
              <span className="inline-flex items-center gap-1">
                <ShieldCheck size={11} aria-hidden="true" />
                {review.cross_family ? "Cross-Model Reviewed" : "Diff Reviewed"}
              </span>
            </Badge>
          )}

          {stageStatus === "applied" && <Badge tone="success">Applied</Badge>}
          {stageStatus === "rolled_back" && <Badge tone="neutral">Rolled Back</Badge>}
        </div>

        <button
          type="button"
          aria-label="Dismiss verified update card"
          data-testid="harness-staged-dismiss"
          onClick={onDismiss}
          className="inline-flex h-5 w-5 cursor-pointer items-center justify-center rounded text-muted hover:bg-raised hover:text-foreground"
        >
          <X size={12} aria-hidden="true" />
        </button>
      </div>

      <p className="mt-1.5 truncate text-[0.6875rem] text-muted" title={promptText}>
        {promptText}
      </p>

      <p className="mt-1.5 whitespace-pre-wrap text-xs text-foreground select-text">
        {summaryText}
      </p>

      {change?.halt_report && (
        <div
          role="alert"
          className="mt-2 rounded-lg border border-danger/40 bg-danger/10 p-2 text-[0.6875rem] text-danger select-text"
        >
          {change.halt_report}
        </div>
      )}

      {files.length > 0 && (
        <div className="mt-2 flex flex-wrap items-center gap-1.5">
          {files.map((filePath) => (
            <span
              key={filePath}
              className="inline-flex items-center gap-1 rounded-md border border-border bg-raised px-2 py-0.5 font-mono text-[0.6875rem] text-foreground"
            >
              <FileCode2 size={11} className="text-muted" aria-hidden="true" />
              {filePath}
            </span>
          ))}
        </div>
      )}

      {diffText.length > 0 && (
        <div className="mt-2 rounded-lg border border-border bg-bg/70">
          <button
            type="button"
            data-testid="harness-diff-toggle"
            onClick={() => setDiffExpanded((prev) => !prev)}
            className="flex w-full cursor-pointer items-center gap-1.5 px-2.5 py-1.5 text-left text-[0.6875rem] font-medium text-muted hover:text-foreground"
          >
            {diffExpanded ? (
              <ChevronDown size={12} aria-hidden="true" />
            ) : (
              <ChevronRight size={12} aria-hidden="true" />
            )}
            <span>Unified Diff</span>
          </button>

          {diffExpanded && (
            <pre
              data-testid="harness-diff-content"
              className="max-h-56 overflow-auto border-t border-border/60 p-2.5 font-mono text-[0.6875rem] leading-relaxed select-text"
            >
              {diffText.split("\n").map((line, index) => {
                let lineClass = "text-muted";
                if (line.startsWith("+") && !line.startsWith("+++")) {
                  lineClass = "text-success";
                } else if (line.startsWith("-") && !line.startsWith("---")) {
                  lineClass = "text-danger";
                } else if (line.startsWith("@@")) {
                  lineClass = "text-info";
                }
                return (
                  <div key={index} className={lineClass}>
                    {line || " "}
                  </div>
                );
              })}
            </pre>
          )}
        </div>
      )}

      {actionError && (
        <p role="alert" className="mt-2 text-[0.6875rem] text-danger">
          {actionError}
        </p>
      )}

      {stageId && stageStatus === "staged" && accepted && (
        <div className="mt-2.5 flex flex-wrap items-center justify-end gap-2">
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            data-testid="harness-rollback-btn"
            onClick={() => onRollback(stageId)}
          >
            <span className="inline-flex items-center gap-1">
              <RotateCcw size={12} aria-hidden="true" />
              Rollback
            </span>
          </Button>
          <Button
            size="sm"
            variant="primary"
            disabled={busy}
            data-testid="harness-apply-btn"
            onClick={() => onApply(stageId)}
          >
            <span className="inline-flex items-center gap-1">
              <CheckCircle2 size={12} aria-hidden="true" />
              {busy ? "Applying…" : "Apply to Workspace"}
            </span>
          </Button>
        </div>
      )}
    </div>
  );
}
