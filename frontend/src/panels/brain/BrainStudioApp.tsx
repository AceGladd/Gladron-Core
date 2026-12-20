import { useEffect, useState } from "react";
import type { ReactElement } from "react";

import { LazyDiffModal } from "../../shared/LazyDiffModal";
import { WindowTitleBar } from "../../components/shell/WindowTitleBar";
import { useAuditStore } from "../../store/useAuditStore";
import { useBrainFleetStore } from "../../store/useBrainFleetStore";
import { useSessionStore } from "../../store/session";
import { AuditFindingsTab } from "./AuditFindingsTab";
import { ComponentHealthTab } from "./ComponentHealthTab";
import { FleetSidebar } from "./FleetSidebar";
import { IntegrationControls } from "./IntegrationControls";
import { LivePipelineBanner } from "./LivePipelineBanner";
import { MemoryInspectorTab } from "./MemoryInspectorTab";
import { TechRadarTab } from "./TechRadarTab";

type BrainTab = "health" | "radar" | "findings" | "memory";

interface BrainStudioAppProps {
  onGoHome?: () => void;
  onSwitchToCore: () => void;
  onOpenSettings: () => void;
}

export function BrainStudioApp({
  onGoHome,
  onSwitchToCore,
  onOpenSettings,
}: BrainStudioAppProps): ReactElement {
  const [tab, setTab] = useState<BrainTab>("health");
  const sessionStatus = useSessionStore((s) => s.status);

  const projects = useBrainFleetStore((s) => s.projects);
  const selectedId = useBrainFleetStore((s) => s.selectedId);
  const healthByProject = useBrainFleetStore((s) => s.healthByProject);
  const activeJob = useBrainFleetStore((s) => s.activeJob);
  const jobLogs = useBrainFleetStore((s) => s.jobLogs);
  const loadFleet = useBrainFleetStore((s) => s.loadFleet);
  const selectProject = useBrainFleetStore((s) => s.selectProject);
  const attach = useBrainFleetStore((s) => s.attach);
  const startPipeline = useBrainFleetStore((s) => s.startPipeline);
  const cancelActiveJob = useBrainFleetStore((s) => s.cancelActiveJob);
  const reverify = useBrainFleetStore((s) => s.reverify);
  const rollback = useBrainFleetStore((s) => s.rollback);
  const upgradeAll = useBrainFleetStore((s) => s.upgradeAll);

  const selectedIdes = useAuditStore((s) => s.selectedIdes);
  const companionEnabled = useAuditStore((s) => s.companionEnabled);
  const includePhaseB = useAuditStore((s) => s.includePhaseB);
  const selectedModel = useAuditStore((s) => s.selectedModel);
  const effortTier = useAuditStore((s) => s.effortTier);
  const models = useAuditStore((s) => s.models);
  const techRadar = useAuditStore((s) => s.techRadar);
  const findingsReport = useAuditStore((s) => s.findingsReport);
  const diffModalFinding = useAuditStore((s) => s.diffModalFinding);
  const toggleIde = useAuditStore((s) => s.toggleIde);
  const setSelectedIdes = useAuditStore((s) => s.setSelectedIdes);
  const setCompanionEnabled = useAuditStore((s) => s.setCompanionEnabled);
  const setIncludePhaseB = useAuditStore((s) => s.setIncludePhaseB);
  const setSelectedModel = useAuditStore((s) => s.setSelectedModel);
  const setEffortTier = useAuditStore((s) => s.setEffortTier);
  const loadModels = useAuditStore((s) => s.loadModels);
  const loadTechRadar = useAuditStore((s) => s.loadTechRadar);
  const loadFindings = useAuditStore((s) => s.loadFindings);
  const openDiffModal = useAuditStore((s) => s.openDiffModal);
  const closeDiffModal = useAuditStore((s) => s.closeDiffModal);
  const approveAndApplyFinding = useAuditStore((s) => s.approveAndApplyFinding);

  useEffect(() => {
    void loadFleet();
    void loadModels();
  }, [loadFleet, loadModels, sessionStatus]);

  useEffect(() => {
    if (!selectedId) return;
    const proj = projects.find((p) => p.id === selectedId);
    if (proj) {
      setSelectedIdes(proj.selected_ides);
      setCompanionEnabled(proj.companion_enabled);
    }
    void loadTechRadar(selectedId, false);
    void loadFindings(selectedId);
  }, [selectedId, projects, setSelectedIdes, setCompanionEnabled, loadTechRadar, loadFindings]);

  const isRunning = Boolean(
    activeJob &&
      activeJob.project_id === selectedId &&
      activeJob.awaiting_green &&
      (activeJob.status === "queued" || activeJob.status === "running"),
  );

  const handleRun = (): void => {
    if (!selectedId) return;
    void startPipeline(selectedId, {
      runPhaseB: includePhaseB,
      selectedIdes,
      companionEnabled,
      modelId: selectedModel,
      effortTier,
    });
  };

  return (
    <div data-testid="brain-studio-app" className="flex h-screen flex-col bg-background text-foreground">
      <WindowTitleBar
        title="Gladron Brain Studio"
        version="v2.0"
        actions={
          <>
            {onGoHome && (
              <button
                type="button"
                data-testid="go-home-btn"
                onClick={onGoHome}
                className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
              >
                Home
              </button>
            )}
            <button
              type="button"
              data-testid="switch-to-core-btn"
              onClick={onSwitchToCore}
              className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
            >
              Brain ⇄ Core
            </button>
            <button
              type="button"
              data-testid="open-settings-btn"
              onClick={onOpenSettings}
              className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
            >
              Settings
            </button>
          </>
        }
      />

      <div className="flex min-h-0 flex-1">
        <FleetSidebar
          projects={projects}
          selectedId={selectedId}
          selectedIdes={selectedIdes}
          companionEnabled={companionEnabled}
          onSelect={selectProject}
          onAttach={attach}
          onUpgradeAll={upgradeAll}
        />

        <main className="flex min-w-0 flex-1 flex-col gap-3 overflow-y-auto p-4">
          <IntegrationControls
            selectedIdes={selectedIdes}
            companionEnabled={companionEnabled}
            includePhaseB={includePhaseB}
            selectedModel={selectedModel}
            effortTier={effortTier}
            models={models}
            disabled={!selectedId || isRunning}
            onToggleIde={toggleIde}
            onSelectAllIdes={() => setSelectedIdes(["antigravity", "codex", "claude", "gemini", "cursor", "opencode"])}
            onRefreshModels={() => void loadModels()}
            onToggleCompanion={setCompanionEnabled}
            onTogglePhaseB={setIncludePhaseB}
            onChangeModel={setSelectedModel}
            onChangeEffort={setEffortTier}
            onRunPipeline={handleRun}
          />

          <LivePipelineBanner
            job={activeJob}
            logs={jobLogs}
            onCancel={() => void cancelActiveJob()}
            onRetry={handleRun}
          />

          <div className="flex gap-2 border-b border-border pb-1 text-xs">
            {(
              [
                ["health", "Health"],
                ["radar", "Tech Radar"],
                ["findings", "Findings"],
                ["memory", "Memory"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                data-testid={`brain-tab-${key}`}
                onClick={() => setTab(key)}
                className={`rounded-t px-3 py-1 font-medium ${
                  tab === key
                    ? "border-b-2 border-accent text-foreground"
                    : "text-muted hover:text-foreground"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          {!selectedId ? (
            <div className="rounded border border-dashed border-border p-6 text-center text-xs text-muted">
              Attach a project from the sidebar to begin analysis and 6-IDE integration.
            </div>
          ) : tab === "health" ? (
            <ComponentHealthTab
              ledger={healthByProject[selectedId] ?? null}
              onReverify={() => void reverify(selectedId)}
              onRollback={() => void rollback(selectedId)}
            />
          ) : tab === "radar" ? (
            <TechRadarTab
              report={techRadar}
              onRefresh={() => void loadTechRadar(selectedId, true)}
            />
          ) : tab === "findings" ? (
            <AuditFindingsTab
              findings={findingsReport?.findings ?? []}
              onReviewDiff={openDiffModal}
            />
          ) : (
            <MemoryInspectorTab projectId={selectedId} />
          )}
        </main>
      </div>

      {diffModalFinding && selectedId && (
        <LazyDiffModal
          finding={diffModalFinding}
          onReject={closeDiffModal}
          onApprove={async (content) => {
            await approveAndApplyFinding(selectedId, diffModalFinding.id, content);
          }}
        />
      )}
    </div>
  );
}
