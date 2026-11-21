/**
 * Pre-Flight & Intelligence Setup gate: explain repository setup, run analysis,
 * poll every 1.5s until ready, surface failures for retry, and summarize results.
 */

import { useEffect, useRef, useState, type ReactElement } from "react";

import { useProjectsStore } from "../../store/projects";
import { SafeMarkdown } from "../SafeMarkdown";
import { GladronLogo } from "../ui/BrandIcon";
import { Badge, Button } from "../ui/primitives";

const PREFLIGHT_STEPS: readonly string[] = [
  "1. Stack, Monorepo & Verification Suites",
  "2. Graphify CodeMap & PageRank RepoMap",
  "3. Open-Source Quality & Security Tool Audit",
  "4. Deep Brain Synthesis (Core, Rules & Conventions)",
  "5. Self-Verification & Artifact Gate",
];

function toolBadgeTone(
  status: string,
): "success" | "warning" | "danger" | "info" | "neutral" {
  if (status === "passed") return "success";
  if (status === "repaired") return "info";
  if (status === "warnings") return "warning";
  if (status === "degraded") return "danger";
  return "neutral";
}

const POLL_INTERVAL_MS = 1_500;

export interface AnalysisApprovalProps {
  projectId: string;
  onOpenChat?: ((projectId: string) => void) | undefined;
  onNotNow?: (() => void) | undefined;
}

function stepStateIcon(
  status: "pending_approval" | "analyzing" | "ready" | "failed",
): string {
  if (status === "ready") return "✓";
  if (status === "analyzing") return "◌";
  if (status === "failed") return "!";
  return "○";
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
  const storePollingRef = useRef(false);
  const prevStatusRef = useRef<string | undefined>(analysis?.status);

  useEffect(() => {
    if (!useProjectsStore.getState().analysis[projectId]) {
      void loadAnalysis(projectId).catch(() => undefined);
    }
    return () => {
      storePollingRef.current = false;
      stopAnalysisPolling();
    };
  }, [projectId, loadAnalysis, stopAnalysisPolling]);

  const inspection = analysis?.inspection ?? null;
  const status = analysis?.status ?? "pending_approval";
  const canInitGit = inspection !== null && !inspection.has_git;

  useEffect(() => {
    const prev = prevStatusRef.current;
    prevStatusRef.current = status;
    if (status === "ready" && prev === "analyzing") {
      storePollingRef.current = false;
      const store = useProjectsStore.getState();
      if (typeof store.load === "function") {
        void store.load().catch(() => undefined);
      }
    } else if (status !== "analyzing") {
      storePollingRef.current = false;
    }
  }, [status]);

  useEffect(() => {
    if (status !== "analyzing" || storePollingRef.current) {
      return;
    }
    const timer = window.setInterval(() => {
      void loadAnalysis(projectId).catch(() => undefined);
    }, POLL_INTERVAL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [status, projectId, loadAnalysis]);

  const runApproval = async (): Promise<void> => {
    setSubmitting(true);
    setActionError(null);
    storePollingRef.current = true;
    try {
      await approveAnalysis(projectId, {
        init_git: canInitGit && initGit,
        initial_commit: canInitGit && initGit && initialCommit,
      });
    } catch (err: unknown) {
      storePollingRef.current = false;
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
      className="mx-auto w-full max-w-2xl space-y-4 rounded-xl border border-border/90 bg-card/95 p-6 shadow-2xl"
    >
      <div className="flex items-start justify-between gap-4">
        <div className="flex items-center gap-3.5">
          <div className="flex h-16 w-16 shrink-0 items-center justify-center rounded-xl border border-border bg-background/70">
            <GladronLogo size={56} />
          </div>
          <div className="space-y-1">
            <h2 className="text-base font-bold tracking-tight text-foreground">
              Gladron Core — Project Pre-Flight &amp; Intelligence Setup
            </h2>
            <p className="text-xs text-muted">
              Prepare code map indexing, repository rules, and verification readiness before chat unlocks.
            </p>
          </div>
        </div>
        <Badge tone={status === "failed" ? "danger" : status === "ready" ? "success" : "info"}>
          {status.replaceAll("_", " ")}
        </Badge>
      </div>

      <ul
        data-testid="preflight-checklist"
        className="grid grid-cols-1 gap-2 rounded-lg border border-border/70 bg-background/50 p-3 text-xs sm:grid-cols-2"
      >
        {PREFLIGHT_STEPS.map((step) => (
          <li key={step} className="flex items-center gap-2 text-foreground">
            <span
              aria-hidden="true"
              className={`inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full border text-[0.625rem] font-semibold ${
                status === "ready"
                  ? "border-emerald-500/60 bg-emerald-500/15 text-emerald-400"
                  : status === "analyzing"
                    ? "animate-pulse border-primary/60 bg-primary/15 text-primary"
                    : status === "failed"
                      ? "border-danger/60 bg-danger/15 text-danger"
                      : "border-border text-muted"
              }`}
            >
              {stepStateIcon(status)}
            </span>
            <span>{step}</span>
          </li>
        ))}
      </ul>

      {analysis === undefined && (
        <p role="status" className="text-xs text-muted">
          Checking pre-flight status…
        </p>
      )}

      {analysis !== undefined && status === "pending_approval" && (
        <div className="space-y-3 rounded-lg border border-border bg-background/40 p-4">
          <p className="text-xs leading-relaxed text-foreground">
            Creates <code className="font-mono">.gladron_brain/PROJECT_ANALYSIS.md</code>, writes{" "}
            <code className="font-mono">.graphifyignore</code>, indexes Python / TS / Rust modules,
            and initializes <code className="font-mono">Rules.md</code> &amp;{" "}
            <code className="font-mono">CONVENTIONS.md</code> without editing your source files.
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
            {onNotNow && (
              <Button variant="secondary" onClick={() => onNotNow()}>
                Not now
              </Button>
            )}
            <Button
              variant="primary"
              loading={submitting}
              data-testid="approve-analysis"
              onClick={() => void runApproval()}
            >
              Analyze &amp; Prepare Project
            </Button>
          </div>
        </div>
      )}

      {analysis !== undefined && status === "analyzing" && (
        <div
          data-testid="analysis-progress"
          role="status"
          className="space-y-2 rounded-lg border border-primary/40 bg-primary/5 p-4"
        >
          <p className="text-xs font-semibold text-foreground">
            Gladron Core is preparing and mapping your project for autonomous development…
          </p>
          <p className="text-xs text-muted">
            This continues in the background even if you close the window.
          </p>
        </div>
      )}

      {analysis !== undefined && status === "failed" && (
        <div
          data-testid="analysis-error"
          role="alert"
          className="space-y-3 rounded-lg border border-danger bg-background/40 p-4"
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
          {(analysis.tool_checks?.length || analysis.brain_ready !== undefined) && (
            <div
              data-testid="deep-analysis-tool-matrix"
              className="space-y-2 rounded-lg border border-border bg-background/50 p-3 text-xs"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-semibold text-foreground">
                  Open-Source Tool Verification Matrix
                </span>
                <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted">
                  {typeof analysis.codemap_nodes === "number" && (
                    <span>
                      Graph: {analysis.codemap_nodes} nodes / {analysis.codemap_edges ?? 0} edges
                    </span>
                  )}
                  {typeof analysis.repomap_tokens === "number" && analysis.repomap_tokens > 0 && (
                    <span>· RepoMap: {analysis.repomap_tokens} tok</span>
                  )}
                  {typeof analysis.retrieval_indexed_files === "number" &&
                    analysis.retrieval_indexed_files > 0 && (
                      <span data-testid="rrf-index-stats">
                        · RRF: {analysis.retrieval_indexed_files} files
                        {typeof analysis.co_change_edges === "number" && analysis.co_change_edges > 0
                          ? ` / ${analysis.co_change_edges} co-change`
                          : ""}
                      </span>
                    )}
                  {analysis.brain_ready && (
                    <Badge tone="success" data-testid="brain-ready-badge">
                      {analysis.deepening_in_background ? "Fast-Start Ready ✓" : "Brain Ready ✓"}
                    </Badge>
                  )}
                  {analysis.deepening_in_background && (
                    <Badge tone="info" data-testid="deepening-badge">
                      Background deepening active…
                    </Badge>
                  )}
                </div>
              </div>
              {analysis.tool_checks && analysis.tool_checks.length > 0 && (
                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                  {analysis.tool_checks.map((chk) => (
                    <div
                      key={`${chk.category}-${chk.tool_id}`}
                      className="flex items-center justify-between gap-2 rounded border border-border/70 bg-card/60 px-2.5 py-1.5"
                    >
                      <div className="min-w-0 truncate">
                        <span className="font-mono text-[11px] font-medium text-foreground">
                          {chk.tool_id}
                        </span>
                        <p className="truncate text-[10px] text-muted" title={chk.repair_note ?? chk.summary}>
                          {chk.repair_note ?? chk.summary}
                        </p>
                      </div>
                      <Badge tone={toolBadgeTone(chk.status)}>{chk.status}</Badge>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
          <div
            data-testid="analysis-summary"
            className="max-h-60 overflow-y-auto rounded-lg border border-border bg-background/40 p-4 text-xs"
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
