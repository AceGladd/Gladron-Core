import { useEffect, useRef, useState, type ReactElement } from "react";
import { Ban, Check, ChevronDown, CircleCheck, Clipboard, RefreshCw, Terminal, TriangleAlert } from "lucide-react";
import { Button } from "../../components/ui/primitives";
import type { BrainJobState, JobEvent, ProjectHealthLedger } from "../../api/brainApi";

const STAGES: readonly { key: string; label: string }[] = [
  { key: "phase_a", label: "Phase A Scan" },
  { key: "phase_b", label: "Phase B Audit" },
  { key: "sync", label: "Integrate & Wire" },
  { key: "verify", label: "Live Verify" },
];

interface LivePipelineBannerProps {
  ledger?: ProjectHealthLedger | undefined;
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

function severity(message: string): string {
  if (/\b(error|fail(?:ed)?|blocked|fatal)\b/i.test(message)) return "error";
  if (/\b(warn(?:ing)?|action.required|skipped)\b/i.test(message)) return "warn";
  if (/\b(passed|green|verified)\b/i.test(message)) return "pass";
  return "info";
}

function Stream({ logs }: { logs: JobEvent[] }): ReactElement {
  const consoleRef = useRef<HTMLDivElement>(null);
  const [feedback, setFeedback] = useState("");
  useEffect(() => {
    const el = consoleRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [logs]);
  const copy = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(logs.map((ev) => `[${ev.stage}] ${ev.message}`).join("\n"));
      setFeedback("Copied");
    } catch {
      setFeedback("Copy unavailable");
    }
  };
  return (
    <div className="console" data-testid="pipeline-log-drawer">
      <div className="flex items-center justify-between border-b border-border px-3 py-1">
        <span className="micro">Live stream console</span>
        <span className="ml-auto text-xs text-muted" role="status">{feedback}</span>
        <Button variant="ghost" size="sm" icon={<Clipboard size={13} />} disabled={!logs.length}
          onClick={() => void copy()}>Copy</Button>
      </div>
      <div ref={consoleRef} role="log" className="max-h-44 overflow-auto p-3 font-mono text-xs leading-6" data-selectable="true">
        {!logs.length && <p className="text-muted">Waiting for events…</p>}
        {logs.map((ev, index) => (
          <div key={`${ev.seq}-${index}`} className="wrap-anywhere">
            <span data-level={severity(ev.message)}>[{severity(ev.message).toUpperCase()}]</span>{" "}
            <span className="text-muted">[{ev.stage}]</span> {ev.message}
          </div>
        ))}
      </div>
    </div>
  );
}

export function LivePipelineBanner({
  job, logs, onCancel, onRetry, ledger,
}: LivePipelineBannerProps): ReactElement | null {
  const [elapsedSec, setElapsedSec] = useState(0);
  const [logsOpen, setLogsOpen] = useState(false);
  const running = job?.awaiting_green && (job.status === "queued" || job.status === "running");
  const started = job?.started_at;

  useEffect(() => {
    if (!running || !started) return;
    const start = Date.parse(started) || Date.now();
    const tick = (): void => setElapsedSec(Math.max(0, Math.floor((Date.now() - start) / 1000)));
    tick();
    const id = window.setInterval(tick, 1000);
    return () => window.clearInterval(id);
  }, [started, running]);

  if (!job) return null;
  const green = job.status === "completed";
  const action = job.status === "action_required";
  const status = running ? "running" : green ? "success" : action ? "warning" : "danger";
  const Icon = green ? CircleCheck : action ? TriangleAlert : running ? RefreshCw : Ban;
  const stageIndex = STAGES.findIndex((s) => s.key === job.stage);
  const active = stageIndex < 0 && running ? 0 : stageIndex;
  const flags = ledger?.components.filter((c) => c.status === "ACTION_REQUIRED" || c.status === "FAIL") ?? [];
  const finished = job.finished_at ? Date.parse(job.finished_at) - Date.parse(job.started_at) : 0;
  const elapsed = finished > 0 ? Math.floor(finished / 1000) : elapsedSec;
  return (
    <section data-testid="live-pipeline-banner" className={`glass pipeline ${status}`} aria-label="Live verification">
      {running && <div className="progress-line" role="progressbar" aria-label="Pipeline running" />}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-1 items-center gap-3">
          <span className="beacon"><Icon size={19} className={running ? "motion-safe:animate-spin" : ""} /></span>
          <div>
            <h2 key={status} role="status" className="text-sm" data-testid="pipeline-status-text">
              {running ? <>Deep analysis, integration &amp; live verification in progress <span>— please wait until all checks turn GREEN</span></>
                : green ? "ALL CHECKS GREEN" : action ? "ACTION REQUIRED" : `BLOCKED (${job.status})`}
            </h2>
            {!running && (
              <p className="mt-1 font-mono text-[11px] text-muted">
                {green && ledger && `${ledger.components.filter((c) => c.status === "GREEN").length} checks passed · `}
                {logs.length} {logs.length === 1 ? "event" : "events"} · {job.repair_cycle} repair {job.repair_cycle === 1 ? "cycle" : "cycles"}
              </p>
            )}
          </div>
        </div>
        <time className="font-mono text-base">{formatElapsed(elapsed)}</time>
        <Button size="sm" variant="secondary" icon={<Terminal size={14} />} aria-expanded={logsOpen}
          aria-label={logsOpen ? "Hide Logs" : `Logs (${logs.length})`} onClick={() => setLogsOpen((v) => !v)}>
          {logsOpen ? "Hide Logs" : `Logs (${logs.length})`} <ChevronDown size={13} className={logsOpen ? "rotate-180" : ""} />
        </Button>
        {running ? (
          <Button size="sm" variant="danger" data-testid="pipeline-cancel-btn" onClick={onCancel}>Cancel</Button>
        ) : (
          <Button size="sm" variant={green ? "secondary" : "primary"} onClick={onRetry}>Retry Verify</Button>
        )}
      </div>
      <ol className="stepper">
        {STAGES.map((st, idx) => {
          const skipped = st.key === "phase_b" && !logs.some((ev) => ev.stage === st.key)
            && (green || active > idx);
          const done = !skipped && (green || idx < active);
          const current = running && active === idx;
          return (
            <li key={st.key} aria-current={current ? "step" : undefined} className={done ? "passed" : ""}>
              <span>{done ? <Check size={14} /> : idx + 1}</span>{st.label}{skipped && " · Skipped"}
            </li>
          );
        })}
      </ol>
      {!running && !green && (
        <ul className="mt-3 space-y-1 text-xs">
          {job.error && <li>{job.error}</li>}
          {flags.map((c) => <li key={c.id}><strong>{c.label}</strong> · {c.action_hint || c.detail}</li>)}
          {!flags.length && !job.error && <li>Review the event log and retry verification.</li>}
        </ul>
      )}
      {logsOpen && <Stream logs={logs} />}
    </section>
  );
}
