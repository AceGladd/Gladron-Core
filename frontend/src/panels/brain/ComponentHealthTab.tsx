import { useState, type ReactElement } from "react";
import { Activity, ArchiveRestore, BookOpen, Boxes, Clock3, Cpu, Database, RefreshCw, ShieldCheck, Terminal } from "lucide-react";
import type { ProjectHealthLedger } from "../../api/brainApi";
import { Button, EmptyState } from "../../components/ui/primitives";

interface ComponentHealthTabProps {
  ledger: ProjectHealthLedger | null;
  onReverify: () => void;
  onRollback: () => void;
  onUpgrade?: () => Promise<void>;
}

function healthIcon(id: string): typeof Activity {
  if (/edge/i.test(id)) return Cpu;
  if (/sqlite|fts|wal/i.test(id)) return Database;
  if (/guard|pii|git/i.test(id)) return ShieldCheck;
  if (/memory|devbrain/i.test(id)) return BookOpen;
  if (/skill|mcp/i.test(id)) return Boxes;
  return Terminal;
}

export function ComponentHealthTab({
  ledger, onReverify, onRollback, onUpgrade,
}: ComponentHealthTabProps): ReactElement {
  const [upgrading, setUpgrading] = useState(false);
  const [failed, setFailed] = useState(false);
  const upgrade = (): void => {
    if (!onUpgrade) return;
    setUpgrading(true);
    setFailed(false);
    void onUpgrade().catch(() => setFailed(true)).finally(() => setUpgrading(false));
  };

  return (
    <section data-testid="component-health-tab" className="space-y-3" aria-label="Component health">
      <div className="flex flex-wrap items-center justify-between gap-3">
        {ledger ? (
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted">
            <span className="chip" data-status={ledger.overall_status}><span className="dot" />{ledger.overall_status}</span>
            Last verified <time className="font-mono">{ledger.checked_at}</time>
          </div>
        ) : <h2 className="text-base">Component health</h2>}
        <div className="flex gap-2">
          <Button variant="ghost" size="sm" data-testid="rollback-backup-btn" icon={<ArchiveRestore size={14} />}
            onClick={onRollback}>Rollback Backup</Button>
          <Button variant="secondary" size="sm" data-testid="reverify-all-btn" icon={<RefreshCw size={13} />}
            onClick={onReverify}>Re-Verify All</Button>
        </div>
      </div>
      {failed && <p role="alert" className="text-danger">Fleet upgrade failed. Check the project health reports.</p>}
      {!ledger?.components.length ? (
        <EmptyState title="No checks recorded" icon={<Activity size={22} />}
          description="Run the analysis above or verify the current installation."
          action={<Button variant="brand" onClick={onReverify}>Verify installation</Button>} />
      ) : (
        <div className="health-grid">
          {ledger.components.map((comp) => {
            const Icon = healthIcon(comp.id);
            return (
              <article key={comp.id} data-testid={`health-card-${comp.id}`} className="tile health-card">
                <div className="flex items-center gap-2.5">
                  <span className="symbol"><Icon size={17} /></span>
                  <h3 className="min-w-0 flex-1 text-sm">{comp.label}</h3>
                  <span className="chip" data-status={comp.status}>
                    <span className="dot" />{comp.status === "ACTION_REQUIRED" ? "ACTION" : comp.status}
                  </span>
                </div>
                <p className="my-3 text-xs leading-relaxed text-muted">{comp.detail}</p>
                {comp.action_hint && <p className="mb-3 text-xs text-warning">{comp.action_hint}</p>}
                <footer className="mt-auto flex flex-wrap items-center gap-1 border-t border-border pt-2">
                  <span className="mr-auto inline-flex items-center gap-1 font-mono text-[11px] text-muted">
                    <Clock3 size={12} />{comp.latency_ms} ms
                  </span>
                  <Button variant="ghost" size="sm" title="Re-verify all project components" onClick={onReverify}>Re-Verify</Button>
                  {onUpgrade && (
                    <Button variant="ghost" size="sm" title="Upgrade all projects" onClick={upgrade} disabled={upgrading}
                      confirm={{ title: "Upgrade the entire fleet?", body: "This updates integrations across all attached projects." }}>
                      Upgrade
                    </Button>
                  )}
                  <Button variant="ghost" size="sm" title="Roll back project backup" onClick={onRollback}
                    confirm={{ title: "Restore the project backup?", body: "This rolls back the entire project integration." }}>
                    Rollback
                  </Button>
                </footer>
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
