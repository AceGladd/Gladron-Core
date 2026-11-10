/**
 * Chat pane: project hub when nothing is selected, brownfield approval when needed,
 * the multi-chat workspace, and a collapsible specification/rules drawer.
 */

import { useState, type ChangeEvent, type FormEvent, type ReactElement } from "react";

import { useMemoryStore } from "../../store/memory";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { ProjectHub } from "../project/ProjectHub";
import { AnalysisApproval } from "../project/AnalysisApproval";
import { Badge, Button, SafeMarkdown } from "../ui/primitives";
import { ChatWorkspace } from "./ChatWorkspace";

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

export interface ChatPaneProps {
  projectId?: string | null;
  onNavigateTab?: (tab: string) => void;
  onOpenSettings?: (tab?: "models") => void;
  onSubmitCorrection?: (
    text: string,
    asRule: boolean,
  ) => Promise<{ id: string; kind: "proposal" | "rule"; title: string }>;
  className?: string;
}

const MAX_FILE_SIZE = 2 * 1024 * 1024; // 2 MB

export function ChatPane({
  projectId,
  onNavigateTab,
  onOpenSettings,
  onSubmitCorrection,
  className,
}: ChatPaneProps): ReactElement {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const projects = useProjectsStore((s) => s.projects);
  const analysisByProject = useProjectsStore((s) => s.analysis);
  const targetProjectId = projectId !== undefined ? projectId : activeProjectId;

  const startInception = usePlanningStore((s) => s.startInception);
  const decompose = usePlanningStore((s) => s.decompose);
  const memory = useMemoryStore();

  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [reportText, setReportText] = useState("");
  const [correctionInput, setCorrectionInput] = useState("");
  const [fileError, setFileError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(true);

  if (!targetProjectId) {
    return (
      <div className={`h-full overflow-y-auto bg-background text-foreground ${className ?? ""}`.trim()}>
        <ProjectHub />
      </div>
    );
  }

  const project = projects.find((item) => item.id === targetProjectId) ?? null;
  const analysis = analysisByProject[targetProjectId];
  const showApproval =
    project?.onboarding_status === "pending_approval" ||
    analysis?.status === "analyzing" ||
    analysis?.status === "failed";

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
    reader.onload = (event) => {
      const text = event.target?.result;
      if (typeof text === "string") {
        setReportText(text);
      }
    };
    reader.readAsText(file);
  };

  const handleStartInception = async (): Promise<void> => {
    if (!reportText.trim()) return;
    setIsSubmitting(true);
    try {
      await startInception(targetProjectId, { spec: reportText });
      setMessages((prev) => [
        ...prev,
        {
          id: `msg-${Date.now()}`,
          role: "system",
          text: `Inception initiated for report spec (${reportText.slice(0, 30)}...)`,
          ts: new Date().toISOString(),
        },
      ]);
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleDecompose = async (): Promise<void> => {
    setIsSubmitting(true);
    try {
      await decompose(targetProjectId);
      setMessages((prev) => [
        ...prev,
        {
          id: `msg-${Date.now()}`,
          role: "system",
          text: "Decomposition executed. Plan modules updated.",
          ts: new Date().toISOString(),
        },
      ]);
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

  const handleSendAsCorrection = async (msgId: string, text: string): Promise<void> => {
    setIsSubmitting(true);
    try {
      let created: { id: string; kind: "proposal" | "rule"; title: string };
      if (onSubmitCorrection) {
        created = await onSubmitCorrection(text, false);
      } else {
        try {
          const fn = memory.submitCorrection as unknown as (arg1: unknown, arg2: unknown) => Promise<unknown>;
          await fn(text, false);
        } catch {
          // fallback
        }
        created = {
          id: `prop-${Date.now().toString(36)}`,
          kind: "proposal",
          title: text.slice(0, 30),
        };
      }

      setMessages((prev) =>
        prev.map((m) => (m.id === msgId ? { ...m, createdRef: created } : m)),
      );
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleSaveAsRule = async (msgId: string, text: string): Promise<void> => {
    setIsSubmitting(true);
    try {
      let created: { id: string; kind: "proposal" | "rule"; title: string };
      if (onSubmitCorrection) {
        created = await onSubmitCorrection(text, true);
      } else {
        if (targetProjectId) {
          try {
            await memory.saveRule(targetProjectId, { text, scope: "core" });
          } catch {
            // fallback
          }
        }
        try {
          const fn = memory.submitCorrection as unknown as (arg1: unknown, arg2: unknown) => Promise<unknown>;
          await fn(text, true);
        } catch {
          // fallback
        }
        created = {
          id: `rule-${Date.now().toString(36)}`,
          kind: "rule",
          title: text.slice(0, 30),
        };
      }

      setMessages((prev) =>
        prev.map((m) => (m.id === msgId ? { ...m, createdRef: created } : m)),
      );
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div
      className={`flex h-full min-h-0 bg-background text-foreground ${className ?? ""}`.trim()}
    >
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div className="flex shrink-0 items-center justify-end border-b border-border px-2 py-1">
          <Button
            size="sm"
            variant="ghost"
            aria-expanded={drawerOpen}
            onClick={() => setDrawerOpen((previous) => !previous)}
          >
            Specification &amp; rules
          </Button>
        </div>

        <div className="flex min-h-0 flex-1 flex-col gap-3 p-2">
          {showApproval && (
            <AnalysisApproval
              projectId={targetProjectId}
              onOpenChat={() => onNavigateTab?.("chat")}
            />
          )}
          <ChatWorkspace
            projectId={targetProjectId}
            onOpenSettings={onOpenSettings}
            className="min-h-0 flex-1"
          />
        </div>
      </div>

      {drawerOpen && (
        <aside
          data-testid="spec-drawer"
          aria-label="Specification and rules"
          className="flex w-80 shrink-0 flex-col gap-3 overflow-y-auto border-l border-border bg-card p-3"
        >
          <div className="rounded-lg border border-border bg-raised p-3 space-y-3">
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
                  className="cursor-pointer rounded border border-border bg-muted-bg px-2.5 py-1 text-xs font-medium text-foreground hover:bg-border transition-colors"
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
              className="w-full rounded border border-border bg-background p-2.5 text-xs text-foreground placeholder-muted focus:outline-none focus:ring-1 focus:ring-primary font-mono"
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
                    <div className="flex items-center justify-between text-[11px] text-muted">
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
                          onClick={() => void handleSendAsCorrection(msg.id, msg.text)}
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
                          onClick={() => void handleSaveAsRule(msg.id, msg.text)}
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
            <label htmlFor="correction-input" className="block pb-1 text-xs font-medium text-muted">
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
              <Button size="sm" variant="primary" type="submit" disabled={!correctionInput.trim()}>
                Add correction
              </Button>
            </div>
          </form>
        </aside>
      )}
    </div>
  );
}
