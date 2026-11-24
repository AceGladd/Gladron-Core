/**
 * AutomationsBuilderWorkspace:
 * Left Panel: Global + Project-Scoped Rules Hub (live Global & Project previews + AI-formatted rule box).
 * Main/Right Panel: Disposable Zero-to-Done Autonomous Project Builder (Steps 1-5, atomic prompt
 * queue, step-approval & 5h/weekly quota guard, live active model/CLI badge, and Projects handoff).
 */

import { useCallback, useEffect, useState, type FormEvent, type ReactElement } from "react";

import {
  builder as builderApi,
  rulesHub as rulesHubApi,
  workspace as workspaceApi,
} from "../../api/endpoints";
import type {
  BuilderPacingMode,
  BuilderPromptStatus,
  BuilderSessionState,
  ProjectItem,
  RulesOverviewResponse,
} from "../../api/types";
import { useChatsStore } from "../../store/chats";
import { useProjectsStore } from "../../store/projects";
import { useSettingsStore } from "../../store/settings";
import { Badge, Button, Card } from "../ui/primitives";

export interface AutomationsBuilderWorkspaceProps {
  projects: readonly ProjectItem[];
  activeProjectId: string | null;
  onBackToChat: () => void;
  onOpenSettings: (tab?: "models") => void;
  onHandoffComplete: (projectId: string) => void;
}

function statusBadgeTone(
  status: BuilderPromptStatus,
): "neutral" | "info" | "success" | "warning" | "danger" {
  switch (status) {
    case "PASSED":
      return "success";
    case "RUNNING":
      return "info";
    case "PAUSED_APPROVAL":
    case "PAUSED_QUOTA":
      return "warning";
    case "FAILED":
      return "danger";
    default:
      return "neutral";
  }
}

function formatBuilderExecutionBadge(
  provider: string | null | undefined,
  model: string | null | undefined,
): string {
  const cleanModel = (model ?? "").trim() || "auto";
  const cleanProvider = (provider ?? "").trim() || "antigravity_cli";
  const isCli =
    cleanProvider === "antigravity_cli" ||
    cleanProvider === "antigravity" ||
    cleanProvider.endsWith("_cli");
  if (isCli) {
    return `Active: ${cleanProvider === "antigravity" ? "antigravity_cli" : cleanProvider} · ${cleanModel} (CLI)`;
  }
  return `Active: Direct API · ${cleanProvider}/${cleanModel}`;
}

export function AutomationsBuilderWorkspace({
  projects,
  activeProjectId,
  onBackToChat,
  onOpenSettings,
  onHandoffComplete,
}: AutomationsBuilderWorkspaceProps): ReactElement {
  // Rules Hub state
  const [ruleTarget, setRuleTarget] = useState<string>("global");
  const [ruleInput, setRuleInput] = useState<string>("");
  const [ruleSaving, setRuleSaving] = useState<boolean>(false);
  const [ruleNotice, setRuleNotice] = useState<string | null>(null);
  const [ruleError, setRuleError] = useState<string | null>(null);
  const [rulesOverview, setRulesOverview] = useState<RulesOverviewResponse | null>(null);

  // Builder state
  const [builderState, setBuilderState] = useState<BuilderSessionState | null>(null);
  const [projectName, setProjectName] = useState<string>("");
  const [projectDesc, setProjectDesc] = useState<string>("");
  const [folderPath, setFolderPath] = useState<string>("");
  const [queueInputMode, setQueueInputMode] = useState<"text" | "path">("text");
  const [queueText, setQueueText] = useState<string>("");
  const [queuePath, setQueuePath] = useState<string>("");
  const [builderBusy, setBuilderBusy] = useState<boolean>(false);
  const [builderError, setBuilderError] = useState<string | null>(null);
  const [builderNotice, setBuilderNotice] = useState<string | null>(null);

  const selectedProjectForRules =
    ruleTarget !== "global"
      ? ruleTarget
      : (builderState?.project_id ?? activeProjectId ?? null);

  const unifiedProfile = useSettingsStore((s) =>
    selectedProjectForRules ? s.unifiedProfileByProject[selectedProjectForRules] ?? null : null,
  );

  const loadRules = useCallback(async (pid: string | null): Promise<void> => {
    if (typeof rulesHubApi?.overview !== "function") return;
    try {
      const overview = await rulesHubApi.overview(pid);
      setRulesOverview(overview);
    } catch {
      // Handled gracefully
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    if (typeof builderApi?.state !== "function") return;
    void builderApi
      .state()
      .then((st) => {
        if (cancelled) return;
        setBuilderState(st);
        if (st.project_name) setProjectName(st.project_name);
        if (st.description) setProjectDesc(st.description);
        if (st.folder_path) setFolderPath(st.folder_path);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    if (typeof rulesHubApi?.overview !== "function") return;
    void rulesHubApi
      .overview(selectedProjectForRules)
      .then((overview) => {
        if (!cancelled) setRulesOverview(overview);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [selectedProjectForRules]);

  const handleSaveRule = async (event: FormEvent): Promise<void> => {
    event.preventDefault();
    if (!ruleInput.trim() || ruleSaving) return;
    setRuleSaving(true);
    setRuleError(null);
    setRuleNotice(null);
    try {
      const res = await rulesHubApi.formatAndSave({
        target: ruleTarget,
        raw_text: ruleInput.trim(),
      });
      setRulesOverview({
        global_path: rulesOverview?.global_path ?? "global_brain/Rules.md",
        project_id: ruleTarget === "global" ? selectedProjectForRules : ruleTarget,
        global_markdown: res.global_markdown,
        project_markdown: res.project_markdown,
        merged_markdown: res.merged_markdown,
      });
      setRuleInput("");
      setRuleNotice(
        res.added
          ? `Saved formatted rule: ${res.formatted_rule}`
          : `Rule already present: ${res.formatted_rule}`,
      );
    } catch (err: unknown) {
      setRuleError(err instanceof Error ? err.message : "Failed to format and save rule");
    } finally {
      setRuleSaving(false);
    }
  };

  const handlePickFolder = async (): Promise<void> => {
    try {
      const res = await workspaceApi.pickFolder();
      if (!res.cancelled && res.path) {
        setFolderPath(res.path);
      }
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to open folder picker");
    }
  };

  const handleInitProject = async (event: FormEvent): Promise<void> => {
    event.preventDefault();
    if (!projectName.trim() || !folderPath.trim() || builderBusy) return;
    setBuilderBusy(true);
    setBuilderError(null);
    setBuilderNotice(null);
    try {
      const st = await builderApi.init({
        name: projectName.trim(),
        description: projectDesc.trim(),
        folder_path: folderPath.trim(),
      });
      setBuilderState(st);
      setBuilderNotice("Workspace inspected & Deep Analysis completed. Confirm rules in Step 2.");
      if (st.project_id) {
        void loadRules(st.project_id);
      }
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to initialize project");
    } finally {
      setBuilderBusy(false);
    }
  };

  const handleConfirmRules = async (): Promise<void> => {
    if (builderBusy) return;
    setBuilderBusy(true);
    setBuilderError(null);
    try {
      const st = await builderApi.confirmRules();
      setBuilderState(st);
      setBuilderNotice("Rules confirmed. Load or paste ordered prompts in Step 3.");
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to confirm rules");
    } finally {
      setBuilderBusy(false);
    }
  };

  const handleLoadQueue = async (): Promise<void> => {
    if (builderBusy) return;
    setBuilderBusy(true);
    setBuilderError(null);
    try {
      const st =
        queueInputMode === "text"
          ? await builderApi.parseQueue(queueText)
          : await builderApi.loadQueuePath(queuePath);
      setBuilderState(st);
      setBuilderNotice(`Loaded ${st.prompts.length} prompt(s) into the execution queue.`);
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to load prompt queue");
    } finally {
      setBuilderBusy(false);
    }
  };

  const handlePickPromptFolder = async (): Promise<void> => {
    try {
      const res = await workspaceApi.pickFolder();
      if (!res.cancelled && res.path) {
        setQueuePath(res.path);
      }
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to pick prompt folder");
    }
  };

  const handlePacingChange = async (mode: BuilderPacingMode): Promise<void> => {
    try {
      const st = await builderApi.setPacing(mode);
      setBuilderState(st);
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to update pacing mode");
    }
  };

  useEffect(() => {
    if (!builderBusy || typeof builderApi?.state !== "function") return;
    let cancelled = false;
    const id = window.setInterval(() => {
      void builderApi
        .state()
        .then((st) => {
          if (!cancelled) setBuilderState(st);
        })
        .catch(() => undefined);
    }, 2_500);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [builderBusy]);

  const handleStopAfterCurrent = async (): Promise<void> => {
    if (typeof builderApi?.stop !== "function") return;
    try {
      const st = await builderApi.stop();
      setBuilderState(st);
      if (st.pause_message) {
        setBuilderNotice(st.pause_message);
      }
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to request stop");
    }
  };

  const handleRunAction = async (
    action: "next" | "next_5" | "all_until_quota" | "retry_current",
  ): Promise<void> => {
    if (builderBusy) return;
    setBuilderBusy(true);
    setBuilderError(null);
    setBuilderNotice(null);
    try {
      const st = await builderApi.run(action, builderState?.pacing_mode);
      setBuilderState(st);
      if (st.pause_message) {
        setBuilderNotice(st.pause_message);
      }
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Prompt execution failed");
    } finally {
      setBuilderBusy(false);
    }
  };

  const handleHandoff = async (): Promise<void> => {
    if (builderBusy) return;
    setBuilderBusy(true);
    setBuilderError(null);
    try {
      const res = await builderApi.handoff();
      setBuilderState(res.builder_state);
      setProjectName("");
      setProjectDesc("");
      setFolderPath("");
      setQueueText("");
      setQueuePath("");
      await useProjectsStore.getState().load().catch(() => undefined);
      await useProjectsStore.getState().select(res.project_id).catch(() => undefined);
      await useChatsStore.getState().load(res.project_id).catch(() => undefined);
      onHandoffComplete(res.project_id);
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to hand off project");
    } finally {
      setBuilderBusy(false);
    }
  };

  const handleResetBuilder = async (): Promise<void> => {
    if (builderBusy) return;
    setBuilderBusy(true);
    setBuilderError(null);
    try {
      const st = await builderApi.reset();
      setBuilderState(st);
      setProjectName("");
      setProjectDesc("");
      setFolderPath("");
      setQueueText("");
      setQueuePath("");
      setBuilderNotice("Builder workspace reset for a new project.");
    } catch (err: unknown) {
      setBuilderError(err instanceof Error ? err.message : "Failed to reset builder");
    } finally {
      setBuilderBusy(false);
    }
  };

  const prompts = builderState?.prompts ?? [];
  const passedCount = prompts.filter((p) => p.status === "PASSED").length;
  const allPassed = prompts.length > 0 && passedCount === prompts.length;
  const lastCompleted = builderState?.last_completed_index ?? 0;
  const failedItem = prompts.find((p) => p.status === "FAILED") ?? null;
  const nextPromptNumber = Math.min(prompts.length, lastCompleted + 1);
  const quota = builderState?.quota;
  const activeBadgeText = formatBuilderExecutionBadge(
    builderState?.active_provider ?? unifiedProfile?.active_provider,
    builderState?.active_model ?? unifiedProfile?.primary_model,
  );

  return (
    <div
      data-testid="automations-brain-workspace"
      className="flex h-full min-h-0 flex-col gap-3 p-4"
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
        <div>
          <h2 className="text-sm font-semibold text-foreground">
            Zero-to-Done Project Builder &amp; Global/Project Rules Hub
          </h2>
          <p className="text-[0.6875rem] text-muted">
            Manage always-active Global Rules + Project Rules, and build new projects from scratch
            through an atomic multi-prompt queue with 5h/Weekly quota protection.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <span data-testid="builder-active-model-badge">
            <Badge tone="info">{activeBadgeText}</Badge>
          </span>
          <Button variant="secondary" size="sm" onClick={onBackToChat}>
            Back to Chat
          </Button>
        </div>
      </div>

      {/* Main Two-Panel Layout */}
      <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 lg:grid-cols-12">
        {/* LEFT PANEL: Global + Project-Scoped Rules Manager */}
        <div
          data-testid="rules-hub-panel"
          className="flex min-h-0 flex-col gap-3 overflow-y-auto pr-1 lg:col-span-5"
        >
          <Card title="Global + Project-Scoped Rules Hub" className="p-3">
            <form onSubmit={(e) => void handleSaveRule(e)} className="space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <label
                  htmlFor="rules-hub-input"
                  className="text-xs font-medium text-foreground"
                >
                  AI-Formatted Rule Addition
                </label>
                <select
                  aria-label="Rule target scope"
                  data-testid="rules-target-select"
                  value={ruleTarget}
                  onChange={(e) => setRuleTarget(e.target.value)}
                  className="rounded-md border border-border bg-background px-2 py-1 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                >
                  <option value="global">Global (All Projects)</option>
                  {projects.map((p) => (
                    <option key={p.id} value={p.id}>
                      Project: {p.name}
                    </option>
                  ))}
                </select>
              </div>
              <textarea
                id="rules-hub-input"
                data-testid="rules-hub-input"
                rows={3}
                value={ruleInput}
                onChange={(e) => setRuleInput(e.target.value)}
                placeholder="Write a rule in plain language (e.g. Always keep final answers concise and run pytest before completing)..."
                className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
              />
              <div className="flex items-center justify-between gap-2">
                <span className="text-[11px] text-muted">
                  Auto-normalized, deduplicated, and conflict-checked before saving.
                </span>
                <Button
                  type="submit"
                  variant="primary"
                  size="sm"
                  data-testid="approve-save-rule-btn"
                  loading={ruleSaving}
                  disabled={!ruleInput.trim() || ruleSaving}
                >
                  Approve &amp; Save Rule
                </Button>
              </div>
              {ruleNotice && (
                <p role="status" className="text-[11px] text-emerald-400">
                  {ruleNotice}
                </p>
              )}
              {ruleError && (
                <p role="alert" className="text-[11px] text-danger">
                  {ruleError}
                </p>
              )}
            </form>
          </Card>

          <Card title="Global Rules (Always Active Across All Projects)" className="p-3">
            <pre
              data-testid="global-rules-preview"
              className="max-h-44 overflow-auto rounded-lg border border-border bg-background/70 p-2.5 font-mono text-[11px] leading-relaxed text-foreground whitespace-pre-wrap"
            >
              {rulesOverview?.global_markdown ||
                "# Global Rules\nNo global rules saved yet. Add one above."}
            </pre>
          </Card>

          <Card
            title={`Project Rules${selectedProjectForRules ? "" : " (Select a Project)"}`}
            className="p-3"
          >
            <pre
              data-testid="project-rules-preview"
              className="max-h-44 overflow-auto rounded-lg border border-border bg-background/70 p-2.5 font-mono text-[11px] leading-relaxed text-foreground whitespace-pre-wrap"
            >
              {rulesOverview?.project_markdown ||
                "# Project Rules\nNo project-specific rules yet (Global Rules apply automatically)."}
            </pre>
          </Card>
        </div>

        {/* MAIN / RIGHT PANEL: Disposable Zero-to-Done Autonomous Project Builder */}
        <div
          data-testid="project-builder-panel"
          className="flex min-h-0 flex-col gap-3 overflow-y-auto pr-1 lg:col-span-7"
        >
          {/* Builder Header: Pacing Mode & Quota Telemetry */}
          <Card className="p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-semibold text-foreground">
                  New Project Factory
                </span>
                <Badge tone="neutral">Step {builderState?.step ?? 1} / 5</Badge>
                {quota && (
                  <>
                    <Badge
                      tone={quota.five_hour_remaining_pct < 10 ? "danger" : "success"}
                      data-testid="builder-quota-5h"
                    >
                      5h Quota: {quota.five_hour_remaining_pct.toFixed(0)}%
                    </Badge>
                    <Badge
                      tone={quota.weekly_remaining_pct < 20 ? "warning" : "success"}
                      data-testid="builder-quota-weekly"
                    >
                      Weekly: {quota.weekly_remaining_pct.toFixed(0)}%
                    </Badge>
                  </>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <select
                  aria-label="Builder pacing mode"
                  data-testid="builder-pacing-select"
                  value={builderState?.pacing_mode ?? "pause_each"}
                  onChange={(e) =>
                    void handlePacingChange(e.target.value as BuilderPacingMode)
                  }
                  className="rounded-md border border-border bg-background px-2 py-1 text-xs text-foreground"
                >
                  <option value="pause_each">Pause After Each Prompt (Safe Default)</option>
                  <option value="auto_quota_guard">
                    Auto-Advance (5h &lt;10% / Weekly &lt;20% Guard)
                  </option>
                </select>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="builder-reset-btn"
                  disabled={builderBusy}
                  onClick={() => void handleResetBuilder()}
                >
                  Reset
                </Button>
              </div>
            </div>
            {(builderNotice || builderError) && (
              <div
                role={builderError ? "alert" : "status"}
                className={`mt-2 rounded border px-2.5 py-1.5 text-xs ${
                  builderError
                    ? "border-rose-500/40 bg-rose-500/10 text-rose-200"
                    : "border-primary/40 bg-primary/10 text-foreground"
                }`}
              >
                {builderError ?? builderNotice}
              </div>
            )}
          </Card>

          {/* Step 1: Project Name, Description & Folder */}
          <Card title="Step 1 — Project Name, Description & Target Folder" className="p-3">
            <form onSubmit={(e) => void handleInitProject(e)} className="space-y-2">
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <input
                  type="text"
                  aria-label="Project name"
                  data-testid="builder-project-name-input"
                  value={projectName}
                  onChange={(e) => setProjectName(e.target.value)}
                  placeholder="Project Name"
                  className="rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
                />
                <input
                  type="text"
                  aria-label="Project description"
                  data-testid="builder-project-desc-input"
                  value={projectDesc}
                  onChange={(e) => setProjectDesc(e.target.value)}
                  placeholder="Short description / goal..."
                  className="rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
                />
              </div>
              <div className="flex items-center gap-2">
                <input
                  type="text"
                  aria-label="Target folder path"
                  data-testid="builder-folder-path-input"
                  value={folderPath}
                  onChange={(e) => setFolderPath(e.target.value)}
                  placeholder="C:\path\to\new-project"
                  className="min-w-0 flex-1 rounded-md border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
                />
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() => void handlePickFolder()}
                >
                  Browse Folder
                </Button>
                <Button
                  type="submit"
                  variant="primary"
                  size="sm"
                  data-testid="builder-init-btn"
                  loading={builderBusy}
                  disabled={!projectName.trim() || !folderPath.trim() || builderBusy}
                >
                  Inspect &amp; Analyze
                </Button>
              </div>
            </form>
          </Card>

          {/* Step 2: Rule Confirmation */}
          <Card title="Step 2 — Rule Confirmation" className="p-3">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <span className="text-muted">
                Global Rules apply automatically. Add optional project rules on the left, then
                confirm to proceed.
              </span>
              <Button
                variant={builderState?.rules_confirmed ? "secondary" : "primary"}
                size="sm"
                data-testid="builder-confirm-rules-btn"
                disabled={!builderState?.project_id || builderBusy}
                onClick={() => void handleConfirmRules()}
              >
                {builderState?.rules_confirmed ? "Rules Confirmed ✓" : "OK / Continue with Rules"}
              </Button>
            </div>
          </Card>

          {/* Step 3: Multi-Prompt Queue Input */}
          <Card title="Step 3 — Multi-Prompt Queue (File / Folder / Direct Text)" className="p-3">
            <div className="space-y-2.5">
              <div className="flex items-center gap-2">
                <Button
                  variant={queueInputMode === "text" ? "primary" : "secondary"}
                  size="sm"
                  onClick={() => setQueueInputMode("text")}
                >
                  Direct Text / Markdown
                </Button>
                <Button
                  variant={queueInputMode === "path" ? "primary" : "secondary"}
                  size="sm"
                  onClick={() => setQueueInputMode("path")}
                >
                  Prompt File or Folder
                </Button>
              </div>

              {queueInputMode === "text" ? (
                <textarea
                  rows={4}
                  aria-label="Ordered prompts text"
                  data-testid="builder-queue-text-input"
                  value={queueText}
                  onChange={(e) => setQueueText(e.target.value)}
                  placeholder={"## Prompt 1: Scaffold backend\nCreate FastAPI app...\n\n---\n\n## Prompt 2: Add tests\nAdd pytest suite..."}
                  className="w-full rounded-md border border-border bg-background p-2 font-mono text-xs text-foreground"
                />
              ) : (
                <div className="flex items-center gap-2">
                  <input
                    type="text"
                    aria-label="Prompt file or folder path"
                    data-testid="builder-queue-path-input"
                    value={queuePath}
                    onChange={(e) => setQueuePath(e.target.value)}
                    placeholder="C:\prompts\01_prompts.md or C:\prompts\folder"
                    className="min-w-0 flex-1 rounded-md border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
                  />
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => void handlePickPromptFolder()}
                  >
                    Pick Folder
                  </Button>
                </div>
              )}

              <div className="flex justify-end">
                <Button
                  variant="primary"
                  size="sm"
                  data-testid="builder-load-queue-btn"
                  loading={builderBusy}
                  disabled={
                    builderBusy ||
                    (queueInputMode === "text" ? !queueText.trim() : !queuePath.trim())
                  }
                  onClick={() => void handleLoadQueue()}
                >
                  Parse &amp; Load Queue
                </Button>
              </div>

              {/* Numbered Prompt Queue */}
              {prompts.length > 0 && (
                <div
                  data-testid="builder-prompt-queue"
                  className="max-h-56 space-y-1.5 overflow-y-auto pt-1"
                >
                  {prompts.map((item) => (
                    <div
                      key={item.index}
                      data-testid={`builder-prompt-item-${item.index}`}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-background/60 px-2.5 py-2 text-xs"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-mono font-semibold text-foreground">
                            #{item.index}
                          </span>
                          <span className="truncate font-medium text-foreground">
                            {item.title}
                          </span>
                          <Badge tone={statusBadgeTone(item.status)}>{item.status}</Badge>
                          {item.model && (
                            <Badge tone="neutral">
                              {formatBuilderExecutionBadge(item.provider, item.model)}
                            </Badge>
                          )}
                          {item.used_fallback && <Badge tone="warning">Fallback</Badge>}
                        </div>
                        {item.error && (
                          <p className="mt-0.5 text-[11px] text-rose-300">{item.error}</p>
                        )}
                      </div>
                      <span className="font-mono text-[10px] text-muted">
                        {item.files_changed.length > 0
                          ? `${item.files_changed.length} files`
                          : item.source_file ?? ""}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </Card>

          {/* Step 4 & 5: Prominent Bottom Action Bar */}
          {prompts.length > 0 && (
            <div
              data-testid="builder-bottom-action-bar"
              className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-primary/50 bg-primary/10 px-3.5 py-3 text-xs shadow-md"
            >
              <div className="flex flex-wrap items-center gap-2">
                {!allPassed ? (
                  <>
                    <Button
                      variant="primary"
                      size="sm"
                      data-testid="builder-continue-next-btn"
                      loading={builderBusy}
                      disabled={builderBusy}
                      onClick={() =>
                        void handleRunAction(failedItem ? "retry_current" : "next")
                      }
                    >
                      {failedItem
                        ? `Retry Failed Prompt #${failedItem.index}`
                        : lastCompleted > 0
                          ? `Prompt #${lastCompleted} Completed ✓ — Continue to Prompt #${nextPromptNumber}`
                          : "Start Prompt #1"}
                    </Button>
                    {builderBusy && (
                      <Button
                        variant="secondary"
                        size="sm"
                        data-testid="builder-stop-btn"
                        onClick={() => void handleStopAfterCurrent()}
                      >
                        Stop After Current
                      </Button>
                    )}
                    <Button
                      variant="secondary"
                      size="sm"
                      data-testid="builder-run-next-5-btn"
                      disabled={builderBusy}
                      onClick={() => void handleRunAction("next_5")}
                    >
                      Run Next 5 Prompts
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      data-testid="builder-run-all-quota-btn"
                      disabled={builderBusy}
                      onClick={() => void handleRunAction("all_until_quota")}
                    >
                      Run All Until Quota Threshold
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      data-testid="builder-switch-model-btn"
                      onClick={() => onOpenSettings("models")}
                    >
                      Switch Model &amp; Continue
                    </Button>
                  </>
                ) : (
                  <Button
                    variant="primary"
                    size="sm"
                    data-testid="builder-handoff-btn"
                    loading={builderBusy}
                    disabled={builderBusy}
                    onClick={() => void handleHandoff()}
                  >
                    Step 5 — Handoff to Projects &amp; Reset Builder
                  </Button>
                )}
              </div>
              <span className="font-mono text-[11px] text-muted">
                {passedCount}/{prompts.length} passed
              </span>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
