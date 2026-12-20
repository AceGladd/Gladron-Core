import { Activity, Database, FileSearch, FolderPlus, Radar } from "lucide-react";
import { Button, EmptyState, Skeleton } from "../../components/ui/primitives";
import { useEffect, useState } from "react";
import type { ReactElement } from "react";

import { LazyDiffModal } from "../../shared/LazyDiffModal";
import { StudioBar } from "../../components/shell/WindowTitleBar";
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

  const loading = useBrainFleetStore((s) => s.loading);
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

  const project = projects.find((p) => p.id === selectedId);
  const ledger = selectedId ? healthByProject[selectedId] : undefined;
  const currentRadar = project && techRadar?.repo_root === project.repo_root ? techRadar : null;
  const openAttach = (): void => document.getElementById("attach-path")?.focus();

  return (
    <div data-testid="brain-studio-app" className="flex h-screen flex-col bg-background text-foreground">
      <StudioBar mode="brain" project={project?.name} ready={sessionStatus === "ready"}
        components={ledger?.components} onGoHome={onGoHome}
        onSwitch={onSwitchToCore} onOpenSettings={onOpenSettings} />

      <div className="flex min-h-0 flex-1">
        <FleetSidebar
          projects={projects}
          languages={currentRadar?.languages ?? []}
          healthByProject={healthByProject}
          selectedId={selectedId}
          selectedIdes={selectedIdes}
          companionEnabled={companionEnabled}
          onSelect={selectProject}
          onAttach={attach}
          onUpgradeAll={upgradeAll}
        />

        <main className="studio-main">
          <div className="workspace">
            <div className="flex items-center justify-between gap-3">
              <h1 className="text-[24px]">Project Doctor</h1>
              {project && <span className="micro">Strict hooks · {project.name}</span>}
            </div>
            <LivePipelineBanner
              job={activeJob}
              logs={jobLogs}
              onCancel={() => void cancelActiveJob()}
              onRetry={handleRun}
              ledger={healthByProject[activeJob?.project_id ?? ""]}
            />
            <IntegrationControls
              probes={currentRadar?.toolchains}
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

            <nav className="workspace-tabs" aria-label="Project Doctor">
              {([
                ["health", "Health", Activity],
                ["radar", "Tech Radar", Radar],
                ["findings", "Findings", FileSearch],
                ["memory", "Memory", Database],
              ] as const).map(([key, label, Icon]) => (
                <button key={key} type="button" data-testid={`brain-tab-${key}`}
                  aria-current={key === tab ? "page" : undefined} onClick={() => setTab(key)}>
                  <Icon size={16} /> {label}
                  {key === "findings" && findingsReport && <span className="chip">{findingsReport.findings.length}</span>}
                </button>
              ))}
            </nav>
            <div className="tab-page" key={tab}>
              {!selectedId ? (
                loading ? <Skeleton label="Loading projects…" /> : (
                  <EmptyState title="Attach your first project" icon={<FolderPlus size={22} />}
                    description="Choose a repository to scan its stack and verify your integrations."
                    action={<Button variant="brand" onClick={openAttach}>Choose repository</Button>} />
                )
              ) : tab === "health" ? (
                <ComponentHealthTab
                  ledger={ledger ?? null}
                  onUpgrade={upgradeAll}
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
                <MemoryInspectorTab key={selectedId} projectId={selectedId} />
              )}
            </div>
          </div>
        </main>
      </div>

      {diffModalFinding && selectedId && (
        <LazyDiffModal
          finding={diffModalFinding}
          onReject={closeDiffModal}
          onApprove={async (content) => {
            const applied = await approveAndApplyFinding(selectedId, diffModalFinding.id, content);
            if (!applied) throw new Error("Patch could not be applied.");
          }}
        />
      )}
    </div>
  );
}
