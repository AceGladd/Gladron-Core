import { useEffect, useState } from "react";
import type { ReactElement } from "react";

import type { BrainJobState, JobEvent } from "../../api/brainApi";

const STAGES: readonly { key: string; label: string }[] = [
  { key: "phase_a", label: "Phase A Scan" },
  { key: "phase_b", label: "Phase B Deep Audit" },
  { key: "sync", label: "Integrate & Wire" },
  { key: "verify", label: "Live Verify" },
];

interface LivePipelineBannerProps {
  job: BrainJobState | null;
  logs: JobEvent[];
  onCancel: () => void;
  onRetry: () => void;
}

function formatElapsed(sec: number): string {
  const m = Math.floor(sec / 60)
    .toString()
    .padStart(2, "0");
  const s = (sec % 60).toString().padStart(2, "0");
  return `${m}:${s}`;
}

export function LivePipelineBanner({
  job,
  logs,
  onCancel,
  onRetry,
}: LivePipelineBannerProps): ReactElement | null {
  const [elapsedSec, setElapsedSec] = useState(0);
  const [logsOpen, setLogsOpen] = useState(false);

  useEffect(() => {
    if (!job || !job.awaiting_green) {
      return;
    }
    const start = Date.parse(job.started_at) || Date.now();
    const tick = (): void => setElapsedSec(Math.max(0, Math.floor((Date.now() - start) / 1000)));
    tick();
    const id = window.setInterval(tick, 1000);
    return () => window.clearInterval(id);
  }, [job]);

  if (!job) return null;

  const isRunning = job.awaiting_green && (job.status === "queued" || job.status === "running");
  const isGreen = job.status === "completed";
  const isAction = job.status === "action_required";

  const bannerCls = isGreen
    ? "border-emerald-500/50 bg-emerald-500/10"
    : isAction
      ? "border-amber-500/50 bg-amber-500/10"
      : isRunning
        ? "border-accent/60 bg-accent/10"
        : "border-rose-500/50 bg-rose-500/10";

  const activeIdx = STAGES.findIndex((s) => s.key === job.stage);

  return (
    <div data-testid="live-pipeline-banner" className={`rounded-lg border p-3 ${bannerCls}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-xs font-semibold">
          {isRunning && (
            <span
              aria-hidden="true"
              className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-accent border-t-transparent"
            />
          )}
          <span data-testid="pipeline-status-text">
            {isRunning &&
              "Deep analysis, integration & live verification in progress — please wait until all checks turn GREEN"}
            {isGreen && "ALL CHECKS GREEN"}
            {isAction && "ACTION REQUIRED — review flagged items below"}
            {!isRunning && !isGreen && !isAction && `BLOCKED (${job.status})`}
          </span>
        </div>

        <div className="flex items-center gap-2 text-xs">
          {isRunning && <span className="font-mono text-muted">{formatElapsed(elapsedSec)}</span>}
          <button
            type="button"
            onClick={() => setLogsOpen((v) => !v)}
            className="rounded border border-border px-2 py-0.5 text-[11px]"
          >
            {logsOpen ? "Hide Logs" : `Logs (${logs.length})`}
          </button>
          {isRunning ? (
            <button
              type="button"
              data-testid="pipeline-cancel-btn"
              onClick={onCancel}
              className="rounded border border-rose-500/50 px-2 py-0.5 text-[11px] text-rose-300"
            >
              Cancel
            </button>
          ) : (
            <button
              type="button"
              onClick={onRetry}
              className="rounded border border-border px-2 py-0.5 text-[11px]"
            >
              Retry Verify
            </button>
          )}
        </div>
      </div>

      <div className="mt-2 grid grid-cols-4 gap-2">
        {STAGES.map((st, idx) => {
          const done = isGreen || (activeIdx !== -1 && idx < activeIdx);
          const current = isRunning && st.key === job.stage;
          return (
            <div
              key={st.key}
              className={`rounded border px-2 py-1 text-[10px] ${
                done
                  ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                  : current
                    ? "border-accent bg-accent/20 text-foreground"
                    : "border-border text-muted"
              }`}
            >
              {st.label}
            </div>
          );
        })}
      </div>

      {logsOpen && (
        <div
          data-testid="pipeline-log-drawer"
          className="mt-2 max-h-36 overflow-y-auto rounded bg-background p-2 font-mono text-[10px] text-muted"
        >
          {logs.map((ev) => (
            <div key={ev.seq}>
              [{ev.stage}] {ev.message}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
