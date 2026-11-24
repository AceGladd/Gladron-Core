/**
 * Unified Full-System Deep Scan Panel (Detect & Log Only).
 *
 * Runs a single comprehensive system scan (wiring, subsystems, tools, CLI/hooks,
 * and live model checks), persists an issues-only log (`logs/deep_scan_issues.log`),
 * and displays ONLY detected errors/warnings with zero auto-fix or passing noise.
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactElement } from "react";

import { doctor as doctorApi } from "../../api/endpoints";
import type { DeepScanItemResult, DeepScanRunView } from "../../api/types";
import { Badge, Button } from "../ui/primitives";

function formatElapsed(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const mins = Math.floor(totalSeconds / 60);
  const secs = totalSeconds % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function buildCompactIssuesLog(scan: DeepScanRunView, issues: DeepScanItemResult[]): string {
  const lines: string[] = [
    `[DEEP_SCAN] id=${scan.scan_id} status=${scan.status} fail=${scan.counts.fail} warn=${scan.counts.warn} elapsed=${formatElapsed(scan.elapsed_ms)}`,
  ];
  if (issues.length === 0) {
    lines.push("OK: No issues detected.");
    return lines.join("\n");
  }
  for (const item of issues) {
    const src = item.source_file ? ` (${item.source_file})` : "";
    lines.push(`[${item.status}] ${item.id} | ${item.title}${src}`);
    if (item.error_detail) lines.push(`  error: ${item.error_detail}`);
    if (item.output_summary) lines.push(`  output: ${item.output_summary}`);
    if (item.fix_hint) lines.push(`  hint: ${item.fix_hint}`);
  }
  return lines.join("\n");
}

export interface DeepScanPanelProps {
  projectId?: string | null | undefined;
  autoStartTrigger?: number | undefined;
  onScanUpdate?: ((view: DeepScanRunView | null) => void) | undefined;
  compact?: boolean | undefined;
}

export function DeepScanPanel({
  projectId,
  autoStartTrigger,
  onScanUpdate,
  compact = false,
}: DeepScanPanelProps): ReactElement {
  const [scan, setScan] = useState<DeepScanRunView | null>(null);
  const [starting, setStarting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const pollTimerRef = useRef<number | null>(null);
  const prevTriggerRef = useRef<number | undefined>(autoStartTrigger);

  const stopPolling = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const applyView = useCallback(
    (view: DeepScanRunView | null) => {
      setScan(view);
      onScanUpdate?.(view);
    },
    [onScanUpdate],
  );

  const pollScan = useCallback(
    (scanId: string) => {
      stopPolling();
      const tick = async (): Promise<void> => {
        try {
          const latest = await doctorApi.getDeepScan(scanId);
          applyView(latest);
          if (latest.status !== "running") {
            stopPolling();
          }
        } catch (err: unknown) {
          setError(err instanceof Error ? err.message : "Failed to poll deep scan");
          stopPolling();
        }
      };
      void tick();
      pollTimerRef.current = window.setInterval(() => {
        void tick();
      }, 1_000);
    },
    [applyView, stopPolling],
  );

  useEffect(() => {
    let active = true;
    void doctorApi
      .getLatestDeepScan()
      .then((latest) => {
        if (!active) return;
        applyView(latest);
        if (latest && latest.status === "running") {
          pollScan(latest.scan_id);
        }
      })
      .catch(() => undefined);
    return () => {
      active = false;
      stopPolling();
    };
  }, [applyView, pollScan, stopPolling]);

  const handleStartScan = useCallback(async (): Promise<void> => {
    setStarting(true);
    setError(null);
    setCopied(false);
    try {
      const started = await doctorApi.startDeepScan({
        project_id: projectId ?? null,
        include_live_models: true,
      });
      setScan({
        scan_id: started.scan_id,
        status: "running",
        started_at: new Date().toISOString(),
        finished_at: null,
        elapsed_ms: 0,
        completed_count: 0,
        total_count: started.total_planned,
        current_item: "Starting full system scan...",
        counts: { pass: 0, warn: 0, fail: 0, skipped: 0 },
        results: [],
        fix_prompt_markdown: "",
      });
      pollScan(started.scan_id);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to start deep scan");
    } finally {
      setStarting(false);
    }
  }, [pollScan, projectId]);

  useEffect(() => {
    if (
      autoStartTrigger !== undefined &&
      autoStartTrigger !== prevTriggerRef.current &&
      autoStartTrigger > 0
    ) {
      prevTriggerRef.current = autoStartTrigger;
      void handleStartScan();
    }
  }, [autoStartTrigger, handleStartScan]);

  const handleCancel = async (): Promise<void> => {
    if (!scan || scan.status !== "running") return;
    setCancelling(true);
    try {
      const updated = await doctorApi.cancelDeepScan(scan.scan_id);
      applyView(updated);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to cancel scan");
    } finally {
      setCancelling(false);
    }
  };

  const issues = useMemo((): DeepScanItemResult[] => {
    if (!scan) return [];
    return scan.results.filter((item) => item.status === "FAIL" || item.status === "WARN");
  }, [scan]);

  const compactLog = useMemo((): string => {
    if (!scan) return "";
    return buildCompactIssuesLog(scan, issues);
  }, [scan, issues]);

  const handleCopyLog = async (): Promise<void> => {
    if (!compactLog) return;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(compactLog);
      }
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2_000);
    } catch {
      setError("Clipboard unavailable.");
    }
  };

  const isRunning = scan?.status === "running";
  const counts = scan?.counts ?? { pass: 0, warn: 0, fail: 0, skipped: 0 };
  const pct =
    scan && scan.total_count > 0
      ? Math.min(100, Math.round((scan.completed_count / scan.total_count) * 100))
      : 0;

  return (
    <div
      data-testid="deep-scan-panel"
      className={`flex flex-col gap-3 rounded-xl border border-border bg-card/70 ${compact ? "p-3" : "p-4"}`}
    >
      {/* Single-Action Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 pb-2.5">
        <div className="flex items-center gap-2">
          <h3 className="text-sm font-semibold text-foreground">Deep Scan</h3>
          {scan && (
            <Badge
              tone={
                scan.status === "running"
                  ? "info"
                  : counts.fail > 0
                    ? "danger"
                    : counts.warn > 0
                      ? "warning"
                      : "success"
              }
              data-testid="deep-scan-status-badge"
            >
              {scan.status === "running"
                ? `${pct}%`
                : counts.fail > 0
                  ? `${counts.fail} FAIL`
                  : counts.warn > 0
                    ? `${counts.warn} WARN`
                    : "CLEAN"}
            </Badge>
          )}
        </div>

        <div className="flex items-center gap-2">
          <Button
            variant="primary"
            size="sm"
            data-testid="deep-scan-start-btn"
            loading={starting || isRunning}
            disabled={starting || isRunning}
            onClick={() => void handleStartScan()}
          >
            Run Deep Scan
          </Button>

          {isRunning && (
            <Button
              variant="secondary"
              size="sm"
              data-testid="deep-scan-cancel-btn"
              loading={cancelling}
              disabled={cancelling}
              onClick={() => void handleCancel()}
            >
              Cancel
            </Button>
          )}

          {scan && !isRunning && issues.length > 0 && (
            <Button
              variant="secondary"
              size="sm"
              data-testid="deep-scan-copy-log-btn"
              onClick={() => void handleCopyLog()}
            >
              {copied ? "Copied" : "Copy Log"}
            </Button>
          )}
        </div>
      </div>

      {error && (
        <div
          role="alert"
          data-testid="deep-scan-error"
          className="rounded-md border border-rose-500/40 bg-rose-500/10 px-3 py-1.5 text-xs text-rose-200"
        >
          {error}
        </div>
      )}

      {/* Progress Bar (shown while running) */}
      {isRunning && scan && (
        <div
          data-testid="deep-scan-progress"
          className="space-y-1.5 rounded-lg border border-border/70 bg-background/50 p-2.5 text-xs"
        >
          <div className="flex items-center justify-between gap-2 text-[11px] text-muted">
            <span className="truncate">
              {scan.completed_count}/{scan.total_count} · {formatElapsed(scan.elapsed_ms)}
              {scan.current_item ? ` · ${scan.current_item}` : ""}
            </span>
            <span className="font-mono text-foreground">{pct}%</span>
          </div>
          <div className="h-1.5 w-full overflow-hidden rounded-full bg-border/60">
            <div
              className="h-full bg-primary transition-all duration-300"
              style={{ width: `${pct}%` }}
            />
          </div>
        </div>
      )}

      {/* Issues-Only Log Output */}
      {scan && !isRunning ? (
        issues.length > 0 ? (
          <div className="space-y-2">
            <pre
              data-testid="deep-scan-issues-log"
              className="max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-rose-500/30 bg-background/80 p-3 font-mono text-[11px] leading-relaxed text-foreground"
            >
              {compactLog}
            </pre>
            <p className="font-mono text-[10px] text-muted">
              Log saved: logs/deep_scan_issues.log
            </p>
          </div>
        ) : (
          <div
            data-testid="deep-scan-clean"
            className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-2.5 text-xs text-emerald-200"
          >
            No issues detected ({formatElapsed(scan.elapsed_ms)}) · Log: logs/deep_scan_issues.log
          </div>
        )
      ) : !isRunning ? (
        <div className="rounded-lg border border-border/70 bg-background/40 p-3 text-center text-xs text-muted">
          Click Run Deep Scan to inspect the full system and write detected issues to logs/deep_scan_issues.log.
        </div>
      ) : null}
    </div>
  );
}
