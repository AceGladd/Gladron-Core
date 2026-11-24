/**
 * Focus Workspace: decluttered step-by-step default workflow surface
 * (Project -> Goal & Plan -> Coding -> Testing -> Ready) with live progress,
 * execution mode status pill, inline clarification/plan cards, and ChatPane.
 */

import { useEffect, useState, type ReactElement } from "react";

import { control as controlApi } from "../../api/endpoints";
import type { DecisionRequiredPayload } from "../../api/events";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import { ChatPane } from "../chat/ChatPane";
import { PlanReview } from "../chat/PlanReview";
import { InceptionWizard } from "../inception/InceptionWizard";
import { ProjectHub } from "../project/ProjectHub";
import { Badge, Button } from "../ui/primitives";

export type FocusSettingsTab = "providers" | "models" | "workers";

export interface FocusWorkspaceProps {
  onOpenSettings?: ((tab?: FocusSettingsTab) => void) | undefined;
}

const FOCUS_STEPS = [
  { id: 1, label: "Project" },
  { id: 2, label: "Goal & Plan" },
  { id: 3, label: "Coding" },
  { id: 4, label: "Testing" },
  { id: 5, label: "Ready" },
] as const;

const MODE_LABELS: Record<string, string> = {
  cli: "CLI Subscription",
  direct_api: "Direct API",
  hybrid: "Hybrid",
};

function resolveActiveStage(
  activeProjectId: string | null,
  runState: string,
  hasPlanModules: boolean,
): number {
  if (!activeProjectId) return 1;
  if (runState === "COMPLETED") return 5;
  if (
    runState === "VERIFYING" ||
    runState === "DIAGNOSING" ||
    runState === "FIXING" ||
    runState === "FINAL_REGRESSION"
  ) {
    return 4;
  }
  if (
    runState === "PREPARING" ||
    runState === "DISPATCHED" ||
    runState === "WORKING"
  ) {
    return 3;
  }
  if (hasPlanModules || runState === "PLANNING" || runState === "AWAITING_APPROVAL" || runState === "AWAITING_DECISION") {
    return 2;
  }
  return 2;
}

export function FocusWorkspace({ onOpenSettings }: FocusWorkspaceProps): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const selectProject = useProjectsStore((s) => s.select);

  const runSnapshot = useRunStore((s) =>
    activeProjectId ? s.byProject[activeProjectId] : undefined,
  );
  const plan = usePlanningStore((s) => s.plan);
  const inception = usePlanningStore((s) => s.inception);
  const loadPlan = usePlanningStore((s) => s.loadPlan);
  const loadInceptionStatus = usePlanningStore((s) => s.loadInceptionStatus);

  const executionMode = useSettingsStore((s) => s.executionMode);
  const projectExecutionModes = useSettingsStore((s) => s.projectExecutionModes);
  const loadGlobalExecutionMode = useSettingsStore((s) => s.loadGlobalExecutionMode);
  const loadProjectExecutionMode = useSettingsStore((s) => s.loadProjectExecutionMode);

  const [reviewOverrideState, setReviewOverrideState] = useState<{
    projectId: string | null;
    mode: "auto" | "chat" | "plan" | "clarify";
  }>({ projectId: null, mode: "auto" });
  const [commandBusy, setCommandBusy] = useState<boolean>(false);

  const reviewOverride =
    reviewOverrideState.projectId === activeProjectId ? reviewOverrideState.mode : "auto";
  const setReviewOverride = (
    next:
      | "auto"
      | "chat"
      | "plan"
      | "clarify"
      | ((cur: "auto" | "chat" | "plan" | "clarify") => "auto" | "chat" | "plan" | "clarify"),
  ): void => {
    const resolved = typeof next === "function" ? next(reviewOverride) : next;
    setReviewOverrideState({ projectId: activeProjectId, mode: resolved });
  };

  useEffect(() => {
    void loadGlobalExecutionMode();
  }, [loadGlobalExecutionMode]);

  useEffect(() => {
    if (!activeProjectId) return;
    void loadProjectExecutionMode(activeProjectId);
    void loadPlan(activeProjectId).catch(() => undefined);
    void loadInceptionStatus(activeProjectId).catch(() => undefined);
  }, [activeProjectId, loadInceptionStatus, loadPlan, loadProjectExecutionMode]);

  const activeProject = projects.find((p) => p.id === activeProjectId) ?? null;
  const runState = runSnapshot?.runState ?? "IDLE";
  const modules = runSnapshot?.modules ?? [];
  const pendingDecisions: DecisionRequiredPayload[] = runSnapshot?.pendingDecisions ?? [];

  const projectMode = activeProjectId ? projectExecutionModes[activeProjectId] : undefined;
  const effectiveMode = projectMode?.mode ?? executionMode?.mode ?? "hybrid";
  const preflight = projectMode?.preflight ?? null;

  const planModulesCount = plan?.modules?.length ?? 0;
  const activeStage = resolveActiveStage(
    activeProjectId,
    runState,
    modules.length > 0 || planModulesCount > 0,
  );

  const totalModules = modules.length;
  const passedModules = modules.filter((m) => m.status === "PASSED").length;
  const progressPct = totalModules > 0 ? Math.round((passedModules / totalModules) * 100) : 0;

  const hasUnansweredForks =
    (inception?.forks?.length ?? 0) > (inception?.answers?.length ?? 0);
  const needsClarification =
    reviewOverride === "clarify" ||
    (reviewOverride === "auto" &&
      (runState === "AWAITING_DECISION" ||
        pendingDecisions.length > 0 ||
        hasUnansweredForks));
  const needsPlanApproval =
    reviewOverride === "plan" ||
    (reviewOverride === "auto" &&
      !needsClarification &&
      (runState === "AWAITING_APPROVAL" ||
        (planModulesCount > 0 &&
          (plan?.state === "PROPOSED" || plan?.state === "DRAFT") &&
          runState === "IDLE")));

  const handleControl = async (command: string): Promise<void> => {
    if (!activeProjectId) return;
    setCommandBusy(true);
    try {
      await controlApi.send(activeProjectId, command);
    } catch {
      // Errors surface via store / toast events
    } finally {
      setCommandBusy(false);
    }
  };

  return (
    <div
      data-testid="focus-workspace"
      className="mx-auto flex h-full w-full max-w-5xl flex-col gap-3 px-4 py-3"
    >
      {/* Compact top bar: active project + execution mode + 5-step stepper */}
      <div
        data-testid="focus-header-bar"
        className="flex flex-col gap-2.5 rounded-lg border border-border bg-[var(--color-surface)] p-3"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2 min-w-0">
            <span className="text-sm font-semibold text-foreground">
              {activeProject ? activeProject.name : "Select or Create a Project"}
            </span>
            {activeProject && (
              <span className="truncate text-[0.6875rem] font-mono text-[var(--color-fg-muted)] max-w-xs">
                {activeProject.repo_path}
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {activeProjectId && (
              <Button
                variant="ghost"
                size="sm"
                data-testid="focus-switch-project-btn"
                onClick={() => {
                  void selectProject(null);
                }}
              >
                Switch Project
              </Button>
            )}
            <button
              type="button"
              data-testid="focus-mode-pill"
              onClick={() => onOpenSettings?.("workers")}
              className="inline-flex cursor-pointer items-center gap-1.5 rounded border border-border bg-background px-2.5 py-1 text-[0.6875rem] font-medium text-foreground hover:bg-raised transition-colors"
            >
              <span>Mode: {MODE_LABELS[effectiveMode] ?? effectiveMode}</span>
              {preflight && (
                <span data-testid="focus-preflight-badge">
                  <Badge tone={preflight.ready ? "success" : "warning"}>
                    {preflight.ready ? "Ready" : "Check Setup"}
                  </Badge>
                </span>
              )}
            </button>
          </div>
        </div>

        {/* 5-Stage Progress Stepper */}
        <ol
          data-testid="focus-stepper"
          aria-label="Workflow progress"
          className="grid grid-cols-5 gap-1.5 text-[0.6875rem]"
        >
          {FOCUS_STEPS.map((step) => {
            const done = step.id < activeStage || (step.id === 5 && runState === "COMPLETED");
            const active = step.id === activeStage && !done;
            return (
              <li
                key={step.id}
                data-testid={`focus-step-${step.id}`}
                aria-current={active ? "step" : undefined}
                className={`flex items-center gap-1.5 rounded border px-2 py-1 ${
                  done
                    ? "border-emerald-700/50 bg-emerald-950/25 text-emerald-200"
                    : active
                      ? "border-primary/70 bg-primary/15 text-foreground font-semibold"
                      : "border-border bg-background/40 text-muted"
                }`}
              >
                <span className="font-mono text-[0.625rem]">{step.id}.</span>
                <span className="truncate">{step.label}</span>
              </li>
            );
          })}
        </ol>
      </div>

      {/* Stage Content Body */}
      {!activeProjectId ? (
        <div className="flex-1 overflow-auto rounded-lg border border-border bg-[var(--color-surface)] p-4">
          <ProjectHub />
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col gap-3">
          {/* Quick surface toggles + Live Progress Summary when modules or plan exist */}
          {(totalModules > 0 || runState === "COMPLETED" || (preflight && !preflight.ready)) && (
            <div
              data-testid="focus-progress-card"
              className="rounded-lg border border-border bg-[var(--color-surface)] p-3 space-y-2"
            >
              {preflight && !preflight.ready && (
                <div
                  data-testid="focus-preflight-warning"
                  className="flex flex-wrap items-center justify-between gap-2 rounded border border-amber-700/60 bg-amber-950/30 px-2.5 py-1.5 text-xs text-amber-200"
                >
                  <span>{preflight.summary}</span>
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => onOpenSettings?.("workers")}
                  >
                    Fix in Workers Settings
                  </Button>
                </div>
              )}

              {runState === "COMPLETED" && (
                <div
                  data-testid="focus-complete-banner"
                  className="rounded border border-emerald-700/60 bg-emerald-950/30 px-2.5 py-1.5 text-xs text-emerald-200 font-medium"
                >
                  All modules built and verified. Ready to inspect or switch to Pro mode for full artifacts.
                </div>
              )}

              {totalModules > 0 && (
                <div className="space-y-1.5">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span className="font-medium text-foreground">
                      Progress: {passedModules} / {totalModules} modules passed
                    </span>
                    <div className="flex items-center gap-1.5">
                      {(runState === "PREPARING" ||
                        runState === "DISPATCHED" ||
                        runState === "WORKING" ||
                        runState === "VERIFYING") && (
                        <Button
                          variant="ghost"
                          size="sm"
                          loading={commandBusy}
                          onClick={() => {
                            void handleControl("pause");
                          }}
                        >
                          Pause
                        </Button>
                      )}
                      {runState === "PAUSED" && (
                        <Button
                          variant="primary"
                          size="sm"
                          loading={commandBusy}
                          onClick={() => {
                            void handleControl("resume");
                          }}
                        >
                          Resume
                        </Button>
                      )}
                      {planModulesCount > 0 && (
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() =>
                            setReviewOverride((cur) => (cur === "plan" ? "chat" : "plan"))
                          }
                        >
                          {reviewOverride === "plan" ? "Back to Chat" : "View Plan"}
                        </Button>
                      )}
                    </div>
                  </div>

                  <div
                    role="progressbar"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={progressPct}
                    data-testid="focus-progress-bar"
                    className="h-1.5 w-full overflow-hidden rounded-full bg-background"
                  >
                    <div
                      className="h-full bg-primary transition-all"
                      style={{ width: `${progressPct}%` }}
                    />
                  </div>
                </div>
              )}
            </div>
          )}

          {/* Decision / Clarification Card */}
          {needsClarification ? (
            <div
              data-testid="focus-decision-card"
              className="flex-1 overflow-auto rounded-lg border border-amber-700/60 bg-[var(--color-surface)] p-4 space-y-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-sm font-semibold text-foreground">
                  Clarification or Decision Needed
                </h3>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => setReviewOverride("chat")}
                >
                  Switch to Chat
                </Button>
              </div>

              {pendingDecisions.map((dec, idx) => (
                <div
                  key={`${dec.kind}-${dec.ref_id ?? idx}`}
                  className="rounded border border-border bg-background/60 p-3 text-xs space-y-2"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-foreground">
                      {dec.kind.toUpperCase()} Decision
                    </span>
                    {dec.ref_id && <span className="font-mono text-muted">{dec.ref_id}</span>}
                  </div>
                  {dec.summary && (
                    <p className="text-[var(--color-fg-muted)]">{dec.summary}</p>
                  )}
                  <div className="flex flex-wrap items-center gap-2">
                    {dec.kind === "preflight" && (
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => onOpenSettings?.("workers")}
                      >
                        Open Workers Settings
                      </Button>
                    )}
                    <Button
                      variant="primary"
                      size="sm"
                      loading={commandBusy}
                      onClick={() => {
                        void handleControl("resume");
                      }}
                    >
                      Resume Run
                    </Button>
                  </div>
                </div>
              ))}

              {hasUnansweredForks && <InceptionWizard projectId={activeProjectId} />}
            </div>
          ) : needsPlanApproval ? (
            <div
              data-testid="focus-plan-card"
              className="flex-1 overflow-auto rounded-lg border border-border bg-[var(--color-surface)] p-3 space-y-2"
            >
              <div className="flex items-center justify-between border-b border-border pb-2">
                <span className="text-xs font-semibold text-foreground">
                  Review &amp; Approve Plan
                </span>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => setReviewOverride("chat")}
                >
                  Back to Goal Chat
                </Button>
              </div>
              <PlanReview projectId={activeProjectId} />
            </div>
          ) : (
            <div className="flex min-h-0 flex-1 flex-col">
              <ChatPane
                projectId={activeProjectId}
                onNavigateTab={(tab) => {
                  if (tab === "plan") setReviewOverride("plan");
                  if (tab === "inception") setReviewOverride("clarify");
                }}
                onOpenSettings={(tab) => onOpenSettings?.(tab ?? "models")}
                className="flex-1 min-h-0"
              />
            </div>
          )}
        </div>
      )}
    </div>
  );
}
