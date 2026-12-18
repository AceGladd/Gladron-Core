/**
 * Full-width edge-to-edge ChatPane:
 * - Renders ProjectHub when no project is selected
 * - Renders AnalysisApproval banner when brownfield approval is needed
 * - Renders full-width ChatWorkspace without permanent split columns
 * - Opens a unified Plan & Review slide-over drawer merging PlanReview, InceptionWizard,
 *   Report/Spec upload, and Feedback & Corrections Log
 */

import { useState, type ChangeEvent, type FormEvent, type ReactElement } from "react";

import { logUiEvent } from "../../api/uiLogger";
import { useMemoryStore } from "../../store/memory";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { InceptionWizard } from "../inception/InceptionWizard";
import { AnalysisApproval } from "../project/AnalysisApproval";
import { ProjectHub } from "../project/ProjectHub";
import { ProjectDrawer } from "../shell/shell";
import { Badge, Button, SafeMarkdown } from "../ui/primitives";
import { ChatWorkspace } from "./ChatWorkspace";
import { PlanReview } from "./PlanReview";

export function playAgentDoneSound(): void {
  if (typeof Audio === "undefined") {
    return;
  }
  const logAudioError = (err: unknown): void => {
    logUiEvent({
      category: "audio.error",
      level: "WARN",
      component: "ChatPane",
      message: err instanceof Error ? err.message : "Audio playback blocked",
    });
  };
  try {
    const audio = new Audio("/assets/zed/sounds/agent_done.wav");
    void Promise.resolve(audio.play()).catch(logAudioError);
  } catch (err: unknown) {
    logAudioError(err);
  }
}

export interface ChatMessage {
  id: string;
  role: "user" | "system" | "correction";
  text: string;
  ts: string;
  createdRef?: {
    id: string;
    kind: "proposal" | "rule";
    title: string;
  };
}

function createFallbackFeedbackRef(
  text: string,
  asRule: boolean,
): NonNullable<ChatMessage["createdRef"]> {
  return {
    id: `${asRule ? "rule" : "prop"}-${Date.now().toString(36)}`,
    kind: asRule ? "rule" : "proposal",
    title: text.slice(0, 30),
  };
}

export type PlanDrawerTab = "plan" | "inception";

export interface ChatPaneProps {
  projectId?: string | null;
  onNavigateTab?: (tab: string) => void;
  onOpenSettings?: (tab?: "models") => void;
  onSubmitCorrection?: (
    text: string,
    asRule: boolean,
  ) => Promise<{ id: string; kind: "proposal" | "rule"; title: string }>;
  planDrawerOpen?: boolean | undefined;
  planDrawerTab?: PlanDrawerTab | undefined;
  dockedPlanDrawer?: boolean | undefined;
  onOpenPlanDrawer?: ((tab?: PlanDrawerTab) => void) | undefined;
  onClosePlanDrawer?: (() => void) | undefined;
  onToggleAutopilot?: ((enabled: boolean) => void | Promise<void>) | undefined;
  className?: string;
}

const MAX_FILE_SIZE = 2 * 1024 * 1024; // 2 MB

export interface PlanReviewPanelProps {
  projectId: string;
  initialTab?: PlanDrawerTab | undefined;
  activeTab?: PlanDrawerTab | undefined;
  onSelectTab?: ((tab: PlanDrawerTab) => void) | undefined;
  onNavigateTab?: ((tab: string) => void) | undefined;
  onActionError?: ((message: string | null) => void) | undefined;
  onSubmitCorrection?:
    | ((
        text: string,
        asRule: boolean,
      ) => Promise<{ id: string; kind: "proposal" | "rule"; title: string }>)
    | undefined;
}

export function PlanReviewPanel({
  projectId,
  initialTab = "plan",
  activeTab,
  onSelectTab,
  onNavigateTab,
  onActionError,
  onSubmitCorrection,
}: PlanReviewPanelProps): ReactElement {
  const startInception = usePlanningStore((s) => s.startInception);
  const decompose = usePlanningStore((s) => s.decompose);
  const memory = useMemoryStore();

  const [localTab, setLocalTab] = useState<PlanDrawerTab>(initialTab);
  const drawerTab = activeTab ?? localTab;
  const selectTab = (tab: PlanDrawerTab): void => {
    setLocalTab(tab);
    onSelectTab?.(tab);
  };

  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [reportText, setReportText] = useState("");
  const [correctionInput, setCorrectionInput] = useState("");
  const [fileError, setFileError] = useState<string | null>(null);
  const [localActionError, setLocalActionError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const updateActionError = (msg: string | null): void => {
    if (onActionError) {
      onActionError(msg);
    } else {
      setLocalActionError(msg);
    }
  };

  const reportActionError = (err: unknown): void => {
    const errMsg = err instanceof Error ? err.message : "Operation failed";
    updateActionError(errMsg);
    logUiEvent({
      category: "chat.error",
      level: "ERROR",
      component: "ChatPane",
      message: errMsg,
    });
  };

  const handleFileUpload = (e: ChangeEvent<HTMLInputElement>): void => {
    const file = e.target.files?.[0];
    if (!file) return;
    const lowerName = file.name.toLowerCase();
    if (!lowerName.endsWith(".md") && !lowerName.endsWith(".txt")) {
      setFileError("Only .md and .txt files are accepted");
      e.target.value = "";
      return;
    }
    if (file.size > MAX_FILE_SIZE) {
      setFileError("File exceeds 2 MB limit");
      e.target.value = "";
      return;
    }
    setFileError(null);
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") {
        setReportText(reader.result);
      }
    };
    reader.onerror = () => {
      setFileError("Failed to read file.");
    };
    reader.readAsText(file);
  };

  const handleStartInception = async (): Promise<void> => {
    if (!reportText.trim()) return;
    updateActionError(null);
    logUiEvent({
      category: "chat.inception",
      level: "INFO",
      component: "PlanReviewPanel",
      message: "Starting project inception",
    });
    setIsSubmitting(true);
    try {
      await startInception(projectId, { spec: reportText });
      setMessages((prev) => [
        ...prev,
        {
          id: `msg-${Date.now()}`,
          role: "system",
          text: `Inception initiated for report spec (${reportText.slice(0, 30)}...)`,
          ts: new Date().toISOString(),
        },
      ]);
      playAgentDoneSound();
    } catch (err: unknown) {
      reportActionError(err);
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleDecompose = async (): Promise<void> => {
    updateActionError(null);
    logUiEvent({
      category: "chat.decompose",
      level: "INFO",
      component: "PlanReviewPanel",
      message: "Decomposing project specification",
    });
    setIsSubmitting(true);
    try {
      await decompose(projectId);
      setMessages((prev) => [
        ...prev,
        {
          id: `msg-${Date.now()}`,
          role: "system",
          text: "Decomposition executed. Plan modules updated.",
          ts: new Date().toISOString(),
        },
      ]);
      playAgentDoneSound();
    } catch (err: unknown) {
      reportActionError(err);
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleAddCorrection = (e: FormEvent): void => {
    e.preventDefault();
    if (!correctionInput.trim()) return;
    const newMsg: ChatMessage = {
      id: `msg-${Date.now()}`,
      role: "correction",
      text: correctionInput.trim(),
      ts: new Date().toISOString(),
    };
    setMessages((prev) => [...prev, newMsg]);
    setCorrectionInput("");
  };

  const handlePersistFeedback = async (
    msgId: string,
    text: string,
    asRule: boolean,
  ): Promise<void> => {
    updateActionError(null);
    setIsSubmitting(true);
    try {
      let created: { id: string; kind: "proposal" | "rule"; title: string };
      if (onSubmitCorrection) {
        created = await onSubmitCorrection(text, asRule);
      } else {
        if (asRule) {
          await memory.saveRule(projectId, { text, scope: "core" }).catch(() => undefined);
        }
        await (memory.submitCorrection as unknown as (a: unknown, b: unknown) => Promise<unknown>)(
          text,
          asRule,
        ).catch(() => undefined);
        created = createFallbackFeedbackRef(text, asRule);
      }
      setMessages((prev) =>
        prev.map((m) => (m.id === msgId ? { ...m, createdRef: created } : m)),
      );
    } catch (err: unknown) {
      reportActionError(err);
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div data-testid="plan-review-drawer" className="space-y-4">
      {!onActionError && localActionError && (
        <div
          role="alert"
          data-testid="chat-action-error"
          className="flex items-center justify-between gap-2 rounded-lg border border-danger bg-danger/10 px-3 py-2 text-xs text-danger"
        >
          <span className="min-w-0 flex-1 break-words">{localActionError}</span>
          <Button
            size="sm"
            variant="ghost"
            aria-label="Dismiss chat error"
            onClick={() => setLocalActionError(null)}
            className="shrink-0 text-danger hover:bg-danger/10"
          >
            Dismiss
          </Button>
        </div>
      )}
      <div
        role="tablist"
        aria-label="Plan and inception views"
        className="flex items-center gap-1.5 border-b border-border pb-2"
      >
        <button
          type="button"
          role="tab"
          aria-selected={drawerTab === "plan"}
          data-testid="drawer-tab-plan"
          onClick={() => selectTab("plan")}
          className={`cursor-pointer rounded-md px-3 py-1.5 text-xs font-medium transition-colors ${
            drawerTab === "plan"
              ? "border border-primary/50 bg-primary/15 text-foreground"
              : "border border-transparent text-muted hover:bg-raised hover:text-foreground"
          }`}
        >
          Plan Review
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={drawerTab === "inception"}
          data-testid="drawer-tab-inception"
          onClick={() => selectTab("inception")}
          className={`cursor-pointer rounded-md px-3 py-1.5 text-xs font-medium transition-colors ${
            drawerTab === "inception"
              ? "border border-primary/50 bg-primary/15 text-foreground"
              : "border border-transparent text-muted hover:bg-raised hover:text-foreground"
          }`}
        >
          Project Inception &amp; Spec
        </button>
      </div>

      {drawerTab === "plan" ? (
        <PlanReview projectId={projectId} />
      ) : (
        <div className="space-y-4">
          <div className="space-y-3 rounded-lg border border-border bg-raised p-3">
            <div className="flex items-center justify-between">
              <label
                htmlFor="report-textarea"
                className="text-xs font-semibold uppercase tracking-wide text-foreground"
              >
                Project Report / Specification
              </label>
              <div className="flex items-center gap-2">
                <label
                  htmlFor="report-file-input"
                  className="cursor-pointer rounded border border-border bg-muted-bg px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:bg-border"
                >
                  Upload file (.md, .txt)
                </label>
                <input
                  id="report-file-input"
                  type="file"
                  accept=".md,.txt"
                  onChange={handleFileUpload}
                  className="sr-only"
                />
              </div>
            </div>
            {fileError && <div className="text-xs font-medium text-danger">{fileError}</div>}
            <textarea
              id="report-textarea"
              aria-label="Report specification"
              rows={5}
              value={reportText}
              onChange={(e) => setReportText(e.target.value)}
              placeholder="Paste project specification, feature brief, or upload a markdown report..."
              className="w-full rounded border border-border bg-background p-2.5 font-mono text-xs text-foreground placeholder-muted focus:outline-none focus:ring-1 focus:ring-primary"
            />
            <div className="flex justify-end gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={isSubmitting}
                onClick={() => void handleDecompose()}
              >
                Decompose
              </Button>
              <Button
                size="sm"
                variant="primary"
                disabled={!reportText.trim() || isSubmitting}
                onClick={() => void handleStartInception()}
              >
                Start inception
              </Button>
            </div>
          </div>

          <InceptionWizard projectId={projectId} />

          <div className="space-y-3">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-muted">
              Feedback &amp; Corrections Log
            </h3>
            {messages.length === 0 ? (
              <div className="rounded border border-dashed border-border p-4 text-center text-xs text-muted">
                No feedback or corrections recorded for this session.
              </div>
            ) : (
              <div className="space-y-3">
                {messages.map((msg) => (
                  <div
                    key={msg.id}
                    className="space-y-2 rounded-lg border border-border bg-raised p-3"
                  >
                    <div className="flex items-center justify-between text-[0.6875rem] text-muted">
                      <span className="font-semibold capitalize text-foreground">{msg.role}</span>
                      <span>{msg.ts ? msg.ts.slice(11, 19) : ""}</span>
                    </div>
                    <div className="max-w-none text-xs text-foreground">
                      <SafeMarkdown source={msg.text} />
                    </div>
                    {msg.role === "correction" && !msg.createdRef && (
                      <div className="flex items-center gap-2 border-t border-border pt-1">
                        <Button
                          size="sm"
                          variant="secondary"
                          disabled={isSubmitting}
                          onClick={() => void handlePersistFeedback(msg.id, msg.text, false)}
                        >
                          Send as correction
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={isSubmitting}
                          confirm={{
                            title: "Save as Rule",
                            body: "Do you want to permanently save this correction as an architectural rule?",
                          }}
                          onClick={() => void handlePersistFeedback(msg.id, msg.text, true)}
                        >
                          Save as rule
                        </Button>
                      </div>
                    )}
                    {msg.createdRef && (
                      <div className="flex items-center gap-2 rounded bg-muted-bg p-2 text-xs">
                        <Badge tone="success">
                          {msg.createdRef.kind === "rule" ? "Rule Created" : "Proposal Created"}
                        </Badge>
                        <button
                          type="button"
                          onClick={() => onNavigateTab?.("brain")}
                          className="text-xs font-medium text-primary hover:underline"
                        >
                          {msg.createdRef.title} (View in Brain)
                        </button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>

          <form
            onSubmit={handleAddCorrection}
            className="rounded-lg border border-border bg-raised p-3"
          >
            <label
              htmlFor="correction-input"
              className="block pb-1 text-xs font-medium text-muted"
            >
              Record Correction / Feedback
            </label>
            <div className="flex gap-2">
              <input
                id="correction-input"
                type="text"
                value={correctionInput}
                onChange={(e) => setCorrectionInput(e.target.value)}
                placeholder="Type a correction, instruction, or architectural feedback..."
                className="min-w-0 flex-1 rounded border border-border bg-background px-3 py-1.5 text-xs text-foreground placeholder-muted focus:outline-none focus:ring-1 focus:ring-primary"
              />
              <Button
                size="sm"
                variant="primary"
                type="submit"
                disabled={!correctionInput.trim()}
              >
                Add correction
              </Button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}

export function ChatPane({
  projectId,
  onNavigateTab,
  onOpenSettings,
  onSubmitCorrection,
  planDrawerOpen: controlledDrawerOpen,
  planDrawerTab: controlledDrawerTab,
  dockedPlanDrawer = false,
  onOpenPlanDrawer,
  onClosePlanDrawer,
  onToggleAutopilot,
  className,
}: ChatPaneProps): ReactElement {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const projects = useProjectsStore((s) => s.projects);
  const analysisByProject = useProjectsStore((s) => s.analysis);
  const prepareStatusByProject = useProjectsStore((s) => s.prepareStatus);
  const prepareProject = useProjectsStore((s) => s.prepareProject);
  const targetProjectId = projectId !== undefined ? projectId : activeProjectId;

  const [actionError, setActionError] = useState<string | null>(null);
  const [prepareBusy, setPrepareBusy] = useState(false);
  const [prepareErr, setPrepareErr] = useState<string | null>(null);
  const [localDrawerOpen, setLocalDrawerOpen] = useState(false);
  const [localDrawerTab, setLocalDrawerTab] = useState<PlanDrawerTab>("plan");

  const drawerOpen =
    controlledDrawerOpen !== undefined ? controlledDrawerOpen : localDrawerOpen;
  const drawerTab =
    controlledDrawerTab !== undefined ? controlledDrawerTab : localDrawerTab;

  const openDrawer = (tab?: PlanDrawerTab): void => {
    const resolved = tab ?? "plan";
    if (onOpenPlanDrawer) {
      onOpenPlanDrawer(resolved);
    } else {
      setLocalDrawerTab(resolved);
      setLocalDrawerOpen(true);
    }
    logUiEvent({
      category: "chat.drawer",
      level: "INFO",
      component: "ChatPane",
      message: `Opened Plan & Review drawer (${resolved})`,
    });
  };

  const closeDrawer = (): void => {
    if (onClosePlanDrawer) {
      onClosePlanDrawer();
    } else {
      setLocalDrawerOpen(false);
    }
    logUiEvent({
      category: "chat.drawer",
      level: "INFO",
      component: "ChatPane",
      message: "Closed Plan & Review drawer",
    });
  };

  const selectDrawerTab = (tab: PlanDrawerTab): void => {
    if (onOpenPlanDrawer) {
      onOpenPlanDrawer(tab);
    } else {
      setLocalDrawerTab(tab);
    }
  };

  if (!targetProjectId) {
    return (
      <div
        className={`h-full overflow-y-auto bg-transparent text-foreground ${className ?? ""}`.trim()}
      >
        <ProjectHub />
      </div>
    );
  }

  const project = projects.find((item) => item.id === targetProjectId) ?? null;
  const analysis = analysisByProject[targetProjectId];
  const prepStatus = prepareStatusByProject[targetProjectId];
  const showPrepareGate = project !== null && project.is_prepared === false && !prepStatus?.is_prepared;
  const showApproval =
    !showPrepareGate &&
    (analysis?.status === "analyzing" ||
      analysis?.status === "failed" ||
      analysis?.status === "pending_approval" ||
      (analysis?.status !== "ready" &&
        (project?.onboarding_status === "pending_approval" ||
          project?.onboarding_status === "analyzing" ||
          project?.onboarding_status === "failed")));

  const handleAnalyzePrepare = async (): Promise<void> => {
    if (!targetProjectId || prepareBusy) return;
    setPrepareBusy(true);
    setPrepareErr(null);
    logUiEvent({
      category: "project.prepare",
      level: "INFO",
      component: "ChatPane",
      message: "Starting project preparation",
    });
    try {
      await prepareProject(targetProjectId);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to prepare project";
      setPrepareErr(msg);
      logUiEvent({
        category: "project.prepare",
        level: "ERROR",
        component: "ChatPane",
        message: msg,
      });
    } finally {
      setPrepareBusy(false);
    }
  };

  const renderActionErrorBanner = (): ReactElement | null => {
    if (!actionError) {
      return null;
    }
    return (
      <div
        role="alert"
        data-testid="chat-action-error"
        className="flex items-center justify-between gap-2 rounded-lg border border-danger bg-danger/10 px-3 py-2 text-xs text-danger"
      >
        <span className="min-w-0 flex-1 break-words">{actionError}</span>
        <Button
          size="sm"
          variant="ghost"
          aria-label="Dismiss chat error"
          onClick={() => setActionError(null)}
          className="shrink-0 text-danger hover:bg-danger/10"
        >
          Dismiss
        </Button>
      </div>
    );
  };

  return (
    <div
      className={`flex h-full min-h-0 flex-col bg-transparent text-foreground ${className ?? ""}`.trim()}
    >
      <div className="relative flex min-h-0 flex-1 flex-col gap-2">
        {actionError && <div className="px-4 pt-2">{renderActionErrorBanner()}</div>}
        <ChatWorkspace
          projectId={targetProjectId}
          onOpenSettings={onOpenSettings}
          onOpenPlanDrawer={openDrawer}
          onToggleAutopilot={onToggleAutopilot}
          className="min-h-0 flex-1"
        />
        {showPrepareGate && (
          <div
            data-testid="preflight-gate-overlay"
            className="absolute inset-0 z-30 flex items-center justify-center overflow-y-auto bg-background/70 p-6 backdrop-blur-md"
          >
            <div className="w-full max-w-md space-y-4 rounded-xl border border-border bg-card p-6 shadow-2xl">
              <div className="space-y-1.5">
                <h2 className="text-base font-semibold text-foreground">
                  Prepare Project Workspace
                </h2>
                <p className="text-xs leading-relaxed text-muted">
                  Index your codebase across Python, TypeScript/JavaScript, and Rust,
                  generate the structural Code Map, and initialize{" "}
                  <code>.gladron_brain/Rules.md</code> before starting agent runs.
                </p>
              </div>
              {prepStatus && (
                <div className="rounded-lg border border-border bg-raised px-3 py-2 text-xs">
                  <div className="font-medium text-foreground capitalize">
                    Stage: {prepStatus.stage}
                  </div>
                  <div className="mt-0.5 text-muted">{prepStatus.detail}</div>
                </div>
              )}
              {(prepareErr || prepStatus?.status === "failed") && (
                <div
                  role="alert"
                  className="rounded-lg border border-danger/50 bg-danger/10 px-3 py-2 text-xs text-danger"
                >
                  {prepareErr ?? prepStatus?.detail ?? "Project preparation failed."}
                </div>
              )}
              <Button
                variant="primary"
                data-testid="analyze-prepare-project-btn"
                disabled={prepareBusy || prepStatus?.status === "preparing"}
                onClick={() => void handleAnalyzePrepare()}
                className="w-full"
              >
                {prepareBusy || prepStatus?.status === "preparing"
                  ? "Analyzing & Preparing Project..."
                  : "Analyze & Prepare Project"}
              </Button>
            </div>
          </div>
        )}

        {showApproval && (
          <div
            data-testid="preflight-gate-overlay"
            className="absolute inset-0 z-30 flex items-center justify-center overflow-y-auto bg-background/70 p-6 backdrop-blur-md"
          >
            <AnalysisApproval
              projectId={targetProjectId}
              onOpenChat={() => onNavigateTab?.("chat")}
            />
          </div>
        )}
      </div>

      {/* Unified Plan & Review + Project Inception Slide-Over Drawer (standalone fallback) */}
      {!dockedPlanDrawer && (
        <ProjectDrawer
          open={drawerOpen}
          projectName={project?.name}
          title="Plan & Review"
          onClose={closeDrawer}
          widthClass="w-[min(760px,95vw)]"
        >
          <PlanReviewPanel
            projectId={targetProjectId}
            activeTab={drawerTab}
            onSelectTab={selectDrawerTab}
            onNavigateTab={onNavigateTab}
            onActionError={setActionError}
            onSubmitCorrection={onSubmitCorrection}
          />
        </ProjectDrawer>
      )}
    </div>
  );
}
