/**
 * V8-P7 Exhaustive 5-Tier Full-System Deep Scan Dashboard UI.
 *
 * Displays live unlimited-time scan progress, summary filter pills,
 * expandable evidence drawers (Input Sent, Output Received, Error Detail,
 * Source File, Fix Hint), clipboard Fix Prompt export, safe 0-token auto-fixes,
 * and explicit-confirmation repair chat dispatch (never auto-dispatches!).
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactElement } from "react";

import { doctor as doctorApi } from "../../api/endpoints";
import type {
  DeepScanItemResult,
  DeepScanItemStatus,
  DeepScanRunView,
  DeepScanTier,
} from "../../api/types";
import { Badge, Button } from "../ui/primitives";

type StatusFilter = "ALL" | "FAIL" | "WARN" | "PASS" | "SKIPPED";

const TIER_LABELS: Record<DeepScanTier, string> = {
  T1_WIRING: "T1 Wiring",
  T2_SUBSYSTEMS: "T2 Subsystems",
  T3_LIBRARIES_TOOLS: "T3 Libs & Tools",
  T4_CLI_HOOKS: "T4 CLI & Hooks",
  T5_LIVE_MODELS: "T5 Live Models",
};

function formatElapsed(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const mins = Math.floor(totalSeconds / 60);
  const secs = totalSeconds % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function statusBadgeTone(
  status: DeepScanItemStatus,
): "success" | "warning" | "danger" | "neutral" {
  if (status === "PASS") return "success";
  if (status === "FAIL") return "danger";
  if (status === "WARN") return "warning";
  return "neutral";
}

export interface DeepScanPanelProps {
  projectId?: string | null | undefined;
  autoStartTrigger?: number | undefined;
  onSendFixPromptToChat?: ((fixPromptMarkdown: string) => Promise<void>) | undefined;
  onScanUpdate?: ((view: DeepScanRunView | null) => void) | undefined;
  compact?: boolean | undefined;
}

export function DeepScanPanel({
  projectId,
  autoStartTrigger,
  onSendFixPromptToChat,
  onScanUpdate,
  compact = false,
}: DeepScanPanelProps): ReactElement {
  const [scan, setScan] = useState<DeepScanRunView | null>(null);
  const [includeLiveModels, setIncludeLiveModels] = useState(false);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("ALL");
  const [tierFilter, setTierFilter] = useState<DeepScanTier | "ALL">("ALL");
  const [searchQuery, setSearchQuery] = useState("");
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [starting, setStarting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [fixingSafe, setFixingSafe] = useState(false);
  const [sendingToChat, setSendingToChat] = useState(false);
  const [confirmChatOpen, setConfirmChatOpen] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const pollTimerRef = useRef<number | null>(null);
  const autoSelectedBrokenRef = useRef<string | null>(null);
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
      if (
        view &&
        view.status !== "running" &&
        view.counts.fail > 0 &&
        autoSelectedBrokenRef.current !== view.scan_id
      ) {
        autoSelectedBrokenRef.current = view.scan_id;
        setStatusFilter("FAIL");
      }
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
    setNotice(null);
    setConfirmChatOpen(false);
    try {
      const started = await doctorApi.startDeepScan({
        project_id: projectId ?? null,
        include_live_models: includeLiveModels,
      });
      setStatusFilter("ALL");
      setScan({
        scan_id: started.scan_id,
        status: "running",
        started_at: new Date().toISOString(),
        finished_at: null,
        elapsed_ms: 0,
        completed_count: 0,
        total_count: started.total_planned,
        current_item: "Starting 5-Tier Deep Scan...",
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
  }, [includeLiveModels, pollScan, projectId]);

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
      setNotice("Cancellation requested. Stopping cleanly between probes...");
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to cancel scan");
    } finally {
      setCancelling(false);
    }
  };

  const handleApplySafeFixes = async (): Promise<void> => {
    if (!scan) return;
    setFixingSafe(true);
    setError(null);
    setNotice(null);
    try {
      const res = await doctorApi.fixSafeDeepScan(scan.scan_id);
      setNotice(
        res.applied.length > 0
          ? `Applied ${res.applied.length} safe 0-token fix(es). Re-running verification scan...`
          : "No safe auto-fixes needed. Re-running verification scan...",
      );
      if (res.rerun_scan_id) {
        pollScan(res.rerun_scan_id);
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to apply safe fixes");
    } finally {
      setFixingSafe(false);
    }
  };

  const handleCopyPrompt = async (): Promise<void> => {
    if (!scan?.fix_prompt_markdown) return;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(scan.fix_prompt_markdown);
      }
      setNotice("Copied broken/warned items fix prompt to clipboard.");
    } catch {
      setError("Clipboard unavailable — select and copy the fix prompt manually.");
    }
  };

  const handleConfirmSendToChat = async (): Promise<void> => {
    if (!scan?.fix_prompt_markdown || !onSendFixPromptToChat) return;
    setSendingToChat(true);
    setError(null);
    try {
      await onSendFixPromptToChat(scan.fix_prompt_markdown);
      setConfirmChatOpen(false);
      setNotice("Dispatched broken items fix prompt to Repair Chat.");
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to dispatch to Repair Chat");
    } finally {
      setSendingToChat(false);
    }
  };

  const toggleExpand = (itemId: string): void => {
    setExpandedIds((prev) => ({ ...prev, [itemId]: !prev[itemId] }));
  };

  const filteredResults = useMemo((): DeepScanItemResult[] => {
    if (!scan) return [];
    const q = searchQuery.trim().toLowerCase();
    return scan.results.filter((item) => {
      if (statusFilter !== "ALL" && item.status !== statusFilter) return false;
      if (tierFilter !== "ALL" && item.tier !== tierFilter) return false;
      if (q) {
        const hay = `${item.id} ${item.title} ${item.category} ${item.source_file ?? ""} ${item.error_detail ?? ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [scan, searchQuery, statusFilter, tierFilter]);

  const isRunning = scan?.status === "running";
  const counts = scan?.counts ?? { pass: 0, warn: 0, fail: 0, skipped: 0 };
  const totalItems = scan?.results.length ?? 0;
  const hasBrokenOrWarn = counts.fail > 0 || counts.warn > 0;
  const pct =
    scan && scan.total_count > 0
      ? Math.min(100, Math.round((scan.completed_count / scan.total_count) * 100))
      : 0;

  return (
    <div
      data-testid="deep-scan-panel"
      className={`flex flex-col gap-3 rounded-xl border border-border bg-card/70 ${compact ? "p-3" : "p-4"}`}
    >
      {/* Control Header */}
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border/70 pb-3">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-semibold text-foreground">
              Exhaustive 5-Tier Full-System Deep Scan
            </h3>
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
                {scan.status.toUpperCase()}
              </Badge>
            )}
          </div>
          <label className="inline-flex cursor-pointer items-center gap-2 text-[11px] text-muted">
            <input
              type="checkbox"
              data-testid="deep-scan-live-models-toggle"
              checked={includeLiveModels}
              disabled={isRunning || starting}
              onChange={(e) => setIncludeLiveModels(e.target.checked)}
              className="h-3.5 w-3.5"
            />
            <span>
              Probe Every Model Live (1-token canary per model — may take longer)
            </span>
          </label>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="primary"
            size="sm"
            data-testid="deep-scan-start-btn"
            loading={starting || isRunning}
            disabled={starting || isRunning}
            onClick={() => void handleStartScan()}
          >
            {includeLiveModels
              ? "Run Full Deep Scan (+ Live Models)"
              : "Run Full Deep Scan (0 Tokens)"}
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
              Cancel Scan
            </Button>
          )}

          {scan && !isRunning && (
            <>
              <Button
                variant="secondary"
                size="sm"
                data-testid="deep-scan-fix-safe-btn"
                loading={fixingSafe}
                disabled={fixingSafe}
                onClick={() => void handleApplySafeFixes()}
              >
                Apply Safe Auto-Fixes (0 Tokens)
              </Button>
              <Button
                variant="secondary"
                size="sm"
                data-testid="deep-scan-copy-prompt-btn"
                disabled={!scan.fix_prompt_markdown}
                onClick={() => void handleCopyPrompt()}
              >
                Copy Broken Items Fix Prompt
              </Button>
              {onSendFixPromptToChat && hasBrokenOrWarn && (
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="deep-scan-send-chat-btn"
                  disabled={sendingToChat}
                  onClick={() => setConfirmChatOpen((prev) => !prev)}
                >
                  Send Broken Items to Repair Chat (Confirm)
                </Button>
              )}
            </>
          )}
        </div>
      </div>

      {/* Explicit Confirmation Bar for AI Repair Dispatch */}
      {confirmChatOpen && scan && (
        <div
          data-testid="deep-scan-confirm-chat-bar"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/50 bg-amber-500/10 px-3 py-2 text-xs text-foreground"
        >
          <span>
            Confirm dispatching {counts.fail} FAIL and {counts.warn} WARN item(s) to AI Repair Chat?
            (Uses LLM tokens)
          </span>
          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setConfirmChatOpen(false)}
            >
              Cancel
            </Button>
            <Button
              variant="primary"
              size="sm"
              data-testid="deep-scan-confirm-chat-yes-btn"
              loading={sendingToChat}
              onClick={() => void handleConfirmSendToChat()}
            >
              Confirm &amp; Send
            </Button>
          </div>
        </div>
      )}

      {/* Notices & Errors */}
      {notice && (
        <div
          role="status"
          data-testid="deep-scan-notice"
          className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3 py-1.5 text-xs text-emerald-200"
        >
          {notice}
        </div>
      )}
      {error && (
        <div
          role="alert"
          data-testid="deep-scan-error"
          className="rounded-md border border-rose-500/40 bg-rose-500/10 px-3 py-1.5 text-xs text-rose-200"
        >
          {error}
        </div>
      )}

      {/* Live Progress Bar */}
      {scan && (
        <div
          data-testid="deep-scan-progress"
          className="space-y-1.5 rounded-lg border border-border/70 bg-background/50 p-2.5 text-xs"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted">
            <span>
              Completed <strong className="text-foreground">{scan.completed_count}</strong> /{" "}
              <strong className="text-foreground">{scan.total_count}</strong> checks · Elapsed{" "}
              <span className="font-mono text-foreground">{formatElapsed(scan.elapsed_ms)}</span>
              {isRunning && scan.current_item ? ` · Currently probing: ${scan.current_item}` : ""}
            </span>
            <span className="font-mono text-foreground">{pct}%</span>
          </div>
          <div className="h-1.5 w-full overflow-hidden rounded-full bg-border/60">
            <div
              className={`h-full transition-all duration-300 ${
                counts.fail > 0 ? "bg-rose-500" : isRunning ? "bg-primary" : "bg-emerald-500"
              }`}
              style={{ width: `${pct}%` }}
            />
          </div>
        </div>
      )}

      {/* Summary Filter Pills + Tier + Search */}
      {scan && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter deep scan results">
            {(
              [
                { id: "ALL", label: `All (${totalItems})` },
                { id: "FAIL", label: `Broken & Unwired (${counts.fail})` },
                { id: "WARN", label: `Warnings (${counts.warn})` },
                { id: "PASS", label: `Passed (${counts.pass})` },
                { id: "SKIPPED", label: `Skipped (${counts.skipped})` },
              ] as const
            ).map((pill) => (
              <button
                key={pill.id}
                type="button"
                data-testid={`deep-scan-filter-${pill.id.toLowerCase()}`}
                aria-pressed={statusFilter === pill.id}
                onClick={() => setStatusFilter(pill.id)}
                className={`cursor-pointer rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors ${
                  statusFilter === pill.id
                    ? "border-primary bg-primary/20 text-foreground"
                    : "border-border bg-background/60 text-muted hover:text-foreground"
                }`}
              >
                {pill.label}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="Filter by tier"
              data-testid="deep-scan-tier-select"
              value={tierFilter}
              onChange={(e) => setTierFilter(e.target.value as DeepScanTier | "ALL")}
              className="rounded border border-border bg-background px-2 py-1 text-[11px] text-foreground"
            >
              <option value="ALL">All Tiers</option>
              <option value="T1_WIRING">T1 Wiring &amp; Routes</option>
              <option value="T2_SUBSYSTEMS">T2 Subsystems (16)</option>
              <option value="T3_LIBRARIES_TOOLS">T3 Libraries &amp; Binaries</option>
              <option value="T4_CLI_HOOKS">T4 Antigravity CLI &amp; Hooks</option>
              <option value="T5_LIVE_MODELS">T5 Live Models</option>
            </select>
            <input
              type="search"
              aria-label="Search deep scan items"
              data-testid="deep-scan-search-input"
              placeholder="Filter checks..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="rounded border border-border bg-background px-2 py-1 text-[11px] text-foreground placeholder:text-muted"
            />
          </div>
        </div>
      )}

      {/* Expandable Evidence Table */}
      {scan && filteredResults.length > 0 ? (
        <div className="max-h-96 overflow-y-auto rounded-lg border border-border/80 bg-background/40">
          <div className="divide-y divide-border/60">
            {filteredResults.map((item) => {
              const isExpanded = Boolean(expandedIds[item.id]);
              return (
                <div key={item.id} data-testid={`deep-scan-row-${item.id}`} className="text-xs">
                  <button
                    type="button"
                    data-testid={`deep-scan-toggle-${item.id}`}
                    aria-expanded={isExpanded}
                    onClick={() => toggleExpand(item.id)}
                    className="flex w-full cursor-pointer items-center justify-between gap-2 px-3 py-2 text-left hover:bg-raised/60"
                  >
                    <div className="flex min-w-0 items-center gap-2">
                      <Badge tone={statusBadgeTone(item.status)}>{item.status}</Badge>
                      <span className="rounded bg-border/50 px-1.5 py-0.5 font-mono text-[10px] text-muted">
                        {TIER_LABELS[item.tier]}
                      </span>
                      <span className="truncate font-medium text-foreground">{item.title}</span>
                    </div>
                    <span className="shrink-0 font-mono text-[10px] text-muted">
                      {item.duration_ms}ms {isExpanded ? "▾" : "▸"}
                    </span>
                  </button>

                  {isExpanded && (
                    <div
                      data-testid={`deep-scan-evidence-${item.id}`}
                      className="space-y-1.5 border-t border-border/40 bg-background/80 px-4 py-2.5 text-[11px]"
                    >
                      <div>
                        <span className="font-semibold text-muted">Input Sent: </span>
                        <span className="font-mono text-foreground">{item.input_summary || "-"}</span>
                      </div>
                      <div>
                        <span className="font-semibold text-muted">Output Received: </span>
                        <span className="font-mono text-foreground">{item.output_summary || "-"}</span>
                      </div>
                      {item.error_detail && (
                        <div className="text-rose-300">
                          <span className="font-semibold">Error Detail: </span>
                          <span className="font-mono">{item.error_detail}</span>
                        </div>
                      )}
                      {item.source_file && (
                        <div>
                          <span className="font-semibold text-muted">Source File: </span>
                          <code className="font-mono text-primary">{item.source_file}</code>
                        </div>
                      )}
                      {item.fix_hint && (
                        <div>
                          <span className="font-semibold text-muted">Fix Hint: </span>
                          <span className="text-foreground">{item.fix_hint}</span>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      ) : scan ? (
        <div className="rounded-lg border border-border/70 bg-background/40 p-4 text-center text-xs text-muted">
          {isRunning
            ? "Probing subsystems and recording real input → output evidence..."
            : "No checks match the active filter."}
        </div>
      ) : (
        <div className="rounded-lg border border-border/70 bg-background/40 p-4 text-center text-xs text-muted">
          Run the 5-Tier Deep Scan (0 Tokens) to verify every wired module, subsystem, library, binary, and hook with real inputs and outputs.
        </div>
      )}
    </div>
  );
}
