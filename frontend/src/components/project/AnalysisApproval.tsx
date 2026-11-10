/**
 * Brownfield analysis approval: explain the side effects, collect git options,
 * show progress, retry failures, and reveal the finished project analysis.
 */

import { useEffect, useState, type ReactElement } from "react";

import { useProjectsStore } from "../../store/projects";
import { SafeMarkdown } from "../SafeMarkdown";
import { Badge, Button } from "../ui/primitives";

export interface AnalysisApprovalProps {
  projectId: string;
  onOpenChat?: ((projectId: string) => void) | undefined;
  onNotNow?: (() => void) | undefined;
}

export function AnalysisApproval({
  projectId,
  onOpenChat,
  onNotNow,
}: AnalysisApprovalProps): ReactElement {
  const analysis = useProjectsStore((s) => s.analysis[projectId]);
  const loadAnalysis = useProjectsStore((s) => s.loadAnalysis);
  const approveAnalysis = useProjectsStore((s) => s.approveAnalysis);
  const stopAnalysisPolling = useProjectsStore((s) => s.stopAnalysisPolling);

  const [initGit, setInitGit] = useState(false);
  const [initialCommit, setInitialCommit] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (!useProjectsStore.getState().analysis[projectId]) {
      void loadAnalysis(projectId).catch(() => undefined);
    }
    return () => {
      stopAnalysisPolling();
    };
  }, [projectId, loadAnalysis, stopAnalysisPolling]);

  const inspection = analysis?.inspection ?? null;
  const status = analysis?.status ?? "pending_approval";
  const canInitGit = inspection !== null && !inspection.has_git;

  const runApproval = async (): Promise<void> => {
    setSubmitting(true);
    setActionError(null);
    try {
      await approveAnalysis(projectId, {
        init_git: canInitGit && initGit,
        initial_commit: canInitGit && initGit && initialCommit,
      });
    } catch (err: unknown) {
      setActionError(
        err instanceof Error ? err.message : "Failed to start analysis",
      );
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      data-testid="analysis-approval"
      className="mx-auto w-full max-w-3xl space-y-4 p-4"
    >
      <div className="flex items-center gap-2">
        <h2 className="text-sm font-bold text-foreground">Project analysis</h2>
        <Badge tone={status === "failed" ? "danger" : status === "ready" ? "success" : "info"}>
          {status.replaceAll("_", " ")}
        </Badge>
      </div>

      {analysis === undefined && (
        <p role="status" className="text-xs text-muted">
          Loading analysis…
        </p>
      )}

      {analysis !== undefined && status === "pending_approval" && (
        <div className="space-y-3 rounded-lg border border-border bg-card p-4">
          <p className="text-xs leading-relaxed text-foreground">
            Analysis creates <code className="font-mono">.gladron_brain</code> in the
            folder, builds the code map, and writes{" "}
            <code className="font-mono">PROJECT_ANALYSIS.md</code>; your files are not
            modified.
          </p>

          {canInitGit && (
            <div className="space-y-2">
              <label className="flex items-center gap-2 text-xs text-foreground">
                <input
                  type="checkbox"
                  checked={initGit}
                  onChange={(event) => {
                    setInitGit(event.target.checked);
                    if (!event.target.checked) {
                      setInitialCommit(false);
                    }
                  }}
                />
                Initialize git repository
              </label>
              {initGit && (
                <label className="ml-6 flex items-center gap-2 text-xs text-foreground">
                  <input
                    type="checkbox"
                    checked={initialCommit}
                    onChange={(event) => setInitialCommit(event.target.checked)}
                  />
                  Create initial commit
                </label>
              )}
            </div>
          )}

          {actionError && (
            <p role="alert" className="text-xs text-danger">
              {actionError}
            </p>
          )}

          <div className="flex items-center justify-end gap-2">
            <Button variant="secondary" onClick={() => onNotNow?.()}>
              Not now
            </Button>
            <Button
              variant="primary"
              loading={submitting}
              data-testid="approve-analysis"
              onClick={() => void runApproval()}
            >
              Approve &amp; analyze
            </Button>
          </div>
        </div>
      )}

      {analysis !== undefined && status === "analyzing" && (
        <div
          data-testid="analysis-progress"
          role="status"
          className="space-y-2 rounded-lg border border-border bg-card p-4"
        >
          <p className="text-xs font-medium text-foreground">Analyzing project…</p>
          <p className="text-xs text-muted">
            Building the code map and writing PROJECT_ANALYSIS.md. This can take a few
            minutes; the progress is checked automatically.
          </p>
        </div>
      )}

      {analysis !== undefined && status === "failed" && (
        <div
          data-testid="analysis-error"
          role="alert"
          className="space-y-3 rounded-lg border border-danger bg-card p-4"
        >
          <p className="text-xs font-medium text-danger">
            Analysis failed{analysis.error_code ? ` (${analysis.error_code})` : ""}.
          </p>
          <div className="flex justify-end">
            <Button
              variant="primary"
              data-testid="retry-analysis"
              loading={submitting}
              onClick={() => void runApproval()}
            >
              Retry analysis
            </Button>
          </div>
        </div>
      )}

      {analysis !== undefined && status === "ready" && (
        <div className="space-y-3">
          <div
            data-testid="analysis-summary"
            className="rounded-lg border border-border bg-card p-4 text-xs"
          >
            {analysis.summary_markdown ? (
              <SafeMarkdown source={analysis.summary_markdown} />
            ) : (
              <p className="text-muted">Analysis finished.</p>
            )}
          </div>
          <div className="flex justify-end">
            <Button
              variant="primary"
              data-testid="open-chat"
              onClick={() => onOpenChat?.(projectId)}
            >
              Open chat
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
