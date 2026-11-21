/**
 * Main Antigravity 2.0 application shell:
 * - Minimal TopBar & Project Tree Sidebar (no bottom StatusBar or left ActivityBar)
 * - Skippable 850ms custom-logo startup splash overlay (disabled in test mode)
 * - Center Project Header Bar with project title, 5-stage traffic-light progress bar,
 *   and right-hand side-by-side split panel triggers
 * - Live interactive ChatPane + docked side-by-side split inspector pane
 * - Bottom bar (`Logs`, `Traffic & Activity`) + collapsible Agent Activity & API Traffic panel
 * - Persistent Error Telemetry Ledger, Proactive Repair Banner, & Self-Update Workspace
 */

import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type FormEvent,
  type ReactElement,
} from "react";

import {
  clearRecentApiTraffic,
  getRecentApiTraffic,
  subscribeApiErrorEvents,
  subscribeApiTraffic,
} from "./api/client";
import { control as controlApi, logs as logsApi, system as systemApi } from "./api/endpoints";
import type { ErrorEventRecordDTO, ProjectItem } from "./api/types";
import {
  getRecentUiEvents,
  logUiEvent,
  subscribeUiErrorEvents,
  subscribeUiEvents,
} from "./api/uiLogger";
import { ChatPane, PlanReviewPanel, type PlanDrawerTab } from "./components/chat/ChatPane";
import { ChatWorkspace } from "./components/chat/ChatWorkspace";
import { ProjectHub } from "./components/project/ProjectHub";
import {
  MiniWidget,
  Onboarding,
  SettingsModal,
  type SettingsTabId,
} from "./components/settings/SettingsModal";
import { DesktopContextMenu } from "./components/shell/DesktopContextMenu";
import {
  Layout,
  Sidebar,
  TopBar,
  getChatActivityState,
  type ShellSettingsTab,
  type WorkspaceView,
} from "./components/shell/shell";
import { TelemetryDock } from "./components/telemetry/telemetry";
import { isHaltedState, OverrideBanner, TriageConsole } from "./components/triage/TriageConsole";
import { GladronLogo } from "./components/ui/BrandIcon";
import { Button, Card, ErrorBoundary } from "./components/ui/primitives";
import { CommandPalette, Modal, type CommandItem } from "./components/ui/primitives2";
import { useChatsStore } from "./store/chats";
import { brainCacheKey, useMemoryStore } from "./store/memory";
import { usePlanningStore } from "./store/planning";
import { isSelfUpdateProject, useProjectsStore } from "./store/projects";
import { useRunStore } from "./store/run";
import { useSessionStore } from "./store/session";
import { applyDocumentTheme, useSettingsStore } from "./store/settings";
import { useTelemetryStore } from "./store/telemetry";

const Inspector = lazy(() =>
  import("./components/inspector/Inspector").then((module) => ({
    default: module.Inspector,
  })),
);
const BrainView = lazy(() =>
  import("./components/brain/BrainView").then((module) => ({
    default: module.BrainView,
  })),
);
const CodeMapView = lazy(() =>
  import("./components/insight/InsightView").then((module) => ({
    default: module.CodeMapView,
  })),
);
const RadarView = lazy(() =>
  import("./components/insight/InsightView").then((module) => ({
    default: module.RadarView,
  })),
);
const PipelineView = lazy(() =>
  import("./components/pipeline/PipelineView").then((module) => ({
    default: module.PipelineView,
  })),
);

function ViewSkeleton(): ReactElement {
  return (
    <div
      data-testid="view-skeleton"
      role="status"
      className="animate-pulse p-4 text-xs text-muted"
    >
      Loading view…
    </div>
  );
}

export type DrawerId =
  | "plan"
  | "pipeline"
  | "brain"
  | "codemap"
  | "radar"
  | "logs";

const WORKFLOW_STAGES = [
  { id: 1, label: "1. Project", subtitle: "Attach workspace & scan context" },
  { id: 2, label: "2. Goal & Plan", subtitle: "Inception questions, ADRs & plan lock" },
  { id: 3, label: "3. Coding", subtitle: "Modular worker implementation" },
  { id: 4, label: "4. Testing", subtitle: "G0–G5 gates & repair ladder" },
  { id: 5, label: "5. Ready", subtitle: "Verified & ready for release" },
] as const;

type StageTone = "green" | "amber" | "red" | "idle";

function resolveStageProgress(
  activeProjectId: string | null,
  runState: string,
  hasPlanModules: boolean,
  doneCount: number,
  totalCount: number,
): { stage: number; tone: StageTone; percent: number } {
  const normalized = runState.toUpperCase();

  let tone: StageTone = "idle";
  if (
    normalized.startsWith("HALTED_") ||
    normalized.startsWith("BLOCKED_") ||
    normalized === "ABORTED"
  ) {
    tone = "red";
  } else if (
    normalized === "AWAITING_DECISION" ||
    normalized === "AWAITING_APPROVAL" ||
    normalized === "PAUSED" ||
    normalized === "PLANNING"
  ) {
    tone = "amber";
  } else if (
    normalized === "COMPLETED" ||
    normalized === "INCEPTION" ||
    normalized === "PREPARING" ||
    normalized === "DISPATCHED" ||
    normalized === "WORKING" ||
    normalized === "VERIFYING" ||
    normalized === "DIAGNOSING" ||
    normalized === "FIXING" ||
    normalized === "FINAL_REGRESSION"
  ) {
    tone = "green";
  }

  let stage = 1;
  if (!activeProjectId) {
    stage = 1;
  } else if (normalized === "COMPLETED") {
    stage = 5;
  } else if (
    normalized === "VERIFYING" ||
    normalized === "DIAGNOSING" ||
    normalized === "FIXING" ||
    normalized === "FINAL_REGRESSION"
  ) {
    stage = 4;
  } else if (
    normalized === "PREPARING" ||
    normalized === "DISPATCHED" ||
    normalized === "WORKING"
  ) {
    stage = 3;
  } else if (
    hasPlanModules ||
    normalized === "INCEPTION" ||
    normalized === "PLANNING" ||
    normalized === "AWAITING_APPROVAL" ||
    normalized === "AWAITING_DECISION"
  ) {
    stage = 2;
  } else {
    stage = 1;
  }

  let percent = 0;
  if (normalized === "COMPLETED") {
    percent = 100;
  } else if (totalCount > 0) {
    percent = Math.min(99, Math.round((doneCount / totalCount) * 100));
  } else if (stage === 2) {
    percent = 20;
  } else if (stage === 3) {
    percent = 50;
  } else if (stage === 4) {
    percent = 80;
  }

  return { stage, tone, percent };
}

const ACTIVE_STAGE_PILL: Record<StageTone, { pill: string; dot: string }> = {
  green: {
    pill: "border-emerald-500/50 bg-emerald-500/15 text-emerald-300",
    dot: "bg-emerald-400 animate-pulse shadow-[0_0_8px_rgba(52,211,153,0.85)]",
  },
  amber: {
    pill: "border-amber-500/50 bg-amber-500/15 text-amber-300",
    dot: "bg-amber-400 shadow-[0_0_8px_rgba(251,191,36,0.75)]",
  },
  red: {
    pill: "border-rose-500/60 bg-rose-500/15 text-rose-300",
    dot: "bg-rose-500 shadow-[0_0_8px_rgba(244,63,94,0.85)]",
  },
  idle: {
    pill: "border-primary/40 bg-primary/10 text-foreground",
    dot: "bg-primary",
  },
};

function BottomTrafficPanel({
  projectId,
  onClose,
}: {
  projectId: string | null;
  onClose: () => void;
}): ReactElement {
  const apiTraffic = useSyncExternalStore(
    subscribeApiTraffic,
    getRecentApiTraffic,
    getRecentApiTraffic,
  );
  const uiEvents = useSyncExternalStore(
    subscribeUiEvents,
    getRecentUiEvents,
    getRecentUiEvents,
  );
  const runLines = useTelemetryStore((s) =>
    projectId ? s.byProject[projectId]?.lines : undefined,
  );

  const recentRunLines = (runLines ?? []).slice(-30).reverse();
  const recentUiEvents = uiEvents.slice(-20).reverse();
  const recentTraffic = apiTraffic.slice(-40).reverse();

  return (
    <div data-testid="bottom-traffic-panel" className="flex h-full min-h-0 flex-col gap-2">
      <div className="flex shrink-0 items-center justify-between border-b border-border/70 pb-1.5">
        <span className="text-xs font-semibold text-foreground">
          Agent Activity &amp; API Traffic
        </span>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => clearRecentApiTraffic()}
            className="cursor-pointer rounded border border-border px-2 py-0.5 text-[0.625rem] text-muted hover:bg-raised hover:text-foreground"
          >
            Clear Traffic
          </button>
          <button
            type="button"
            onClick={onClose}
            className="cursor-pointer rounded border border-border px-2 py-0.5 text-[0.625rem] text-muted hover:bg-raised hover:text-foreground"
          >
            Hide
          </button>
        </div>
      </div>

      <div className="grid min-h-0 flex-1 grid-cols-1 gap-3 md:grid-cols-2">
        <div className="flex min-h-0 flex-col rounded-lg border border-border/70 bg-background/60 p-2">
          <div className="mb-1 flex items-center justify-between text-[0.625rem] font-semibold uppercase tracking-wider text-muted">
            <span>Live Agent Activity Feed</span>
            <span>{recentRunLines.length + recentUiEvents.length}</span>
          </div>
          <div className="min-h-0 flex-1 space-y-1 overflow-y-auto font-mono text-[0.6875rem]">
            {recentRunLines.length === 0 && recentUiEvents.length === 0 ? (
              <p className="py-2 text-muted">No recent agent or UI activity captured.</p>
            ) : (
              <>
                {recentRunLines.map((line) => (
                  <div
                    key={`run-${line.id}`}
                    className="rounded border border-border/50 bg-card/50 px-2 py-1 text-foreground break-words"
                  >
                    <span className="mr-1.5 text-[0.625rem] text-muted">[{line.source}]</span>
                    <span>{line.text}</span>
                  </div>
                ))}
                {recentUiEvents.map((ev) => (
                  <div
                    key={`ui-${ev.id}`}
                    className="rounded border border-border/40 bg-card/40 px-2 py-1 text-muted break-words"
                  >
                    <span
                      className={`mr-1.5 text-[0.625rem] font-semibold ${
                        ev.level === "ERROR"
                          ? "text-rose-400"
                          : ev.level === "WARN"
                            ? "text-amber-300"
                            : "text-primary"
                      }`}
                    >
                      [{ev.level}]
                    </span>
                    <span className="mr-1 text-foreground">{ev.component}:</span>
                    <span>{ev.message}</span>
                  </div>
                ))}
              </>
            )}
          </div>
        </div>

        <div className="flex min-h-0 flex-col rounded-lg border border-border/70 bg-background/60 p-2">
          <div className="mb-1 flex items-center justify-between text-[0.625rem] font-semibold uppercase tracking-wider text-muted">
            <span>API &amp; CLI Traffic Inspector</span>
            <span>{recentTraffic.length}</span>
          </div>
          <div className="min-h-0 flex-1 space-y-1 overflow-y-auto font-mono text-[0.6875rem]">
            {recentTraffic.length === 0 ? (
              <p className="py-2 text-muted">No API requests recorded yet.</p>
            ) : (
              recentTraffic.map((entry) => {
                const statusCode = entry.status ?? 0;
                const statusBadge =
                  entry.ok && statusCode > 0
                    ? "text-emerald-300 border-emerald-500/40 bg-emerald-500/10"
                    : statusCode >= 500 || statusCode === 0
                      ? "text-rose-300 border-rose-500/40 bg-rose-500/10"
                      : "text-amber-300 border-amber-500/40 bg-amber-500/10";
                return (
                  <div
                    key={entry.id}
                    className="flex items-start justify-between gap-2 rounded border border-border/50 bg-card/50 px-2 py-1"
                  >
                    <div className="min-w-0 flex-1 break-words">
                      <span className="mr-1.5 font-semibold text-foreground">{entry.method}</span>
                      <span className="text-muted">{entry.path}</span>
                      {entry.errorMessage && (
                        <p className="mt-0.5 text-[0.625rem] text-rose-300 break-words">
                          {entry.errorMessage}
                        </p>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <span className={`rounded border px-1 py-0.5 text-[0.625rem] ${statusBadge}`}>
                        {statusCode === 0 ? "NET" : statusCode}
                      </span>
                      <span className="text-[0.625rem] text-muted">{entry.durationMs}ms</span>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

interface SelfUpdateWorkspaceProps {
  selfUpdateProject: ProjectItem | null;
  errorEvents: ErrorEventRecordDTO[];
  loadingErrors: boolean;
  errorFeedFailure: string | null;
  rebuildingApp: boolean;
  selfUpdateNotice: string | null;
  onRebuildAndRestart: () => Promise<void>;
  onRefreshErrors: () => Promise<ErrorEventRecordDTO[] | undefined | void>;
  onResolveError: (id: string) => Promise<void>;
  onClearAllErrors: () => Promise<void>;
  onOpenSettings: (tab?: SettingsTabId | ShellSettingsTab) => void;
  onOpenPlanDrawer: (tab?: PlanDrawerTab) => void;
  onBackToChat: () => void;
}

function SelfUpdateWorkspace({
  selfUpdateProject,
  errorEvents,
  loadingErrors,
  errorFeedFailure,
  rebuildingApp,
  selfUpdateNotice,
  onRebuildAndRestart,
  onRefreshErrors,
  onResolveError,
  onClearAllErrors,
  onOpenSettings,
  onOpenPlanDrawer,
  onBackToChat,
}: SelfUpdateWorkspaceProps): ReactElement {
  const [deepScanBusy, setDeepScanBusy] = useState(false);
  const [fixAllBusy, setFixAllBusy] = useState(false);
  const [clearingChat, setClearingChat] = useState(false);
  const [scanStatus, setScanStatus] = useState<string | null>(null);
  const unresolvedEvents = errorEvents.filter((ev) => !ev.resolved);
  const selfChatBucket = useChatsStore((s) =>
    selfUpdateProject ? s.byProject[selfUpdateProject.id] : undefined,
  );
  const activeSelfChatId =
    selfChatBucket?.activeId ?? selfChatBucket?.sessions[0]?.id ?? null;

  const buildDeduplicatedErrorSummary = (
    currentUnresolved: readonly ErrorEventRecordDTO[],
  ): { summaryLines: string[]; headerNote: string } => {
    interface ErrorGroup {
      key: string;
      sample: ErrorEventRecordDTO;
      count: number;
      latestIndex: number;
    }
    const groupMap = new Map<string, ErrorGroup>();
    currentUnresolved.forEach((ev, idx) => {
      const key = `${ev.level}|${ev.source}|${ev.category}|${ev.component}|${ev.message}`;
      const existing = groupMap.get(key);
      if (existing) {
        existing.count += 1;
        existing.sample = ev;
        existing.latestIndex = idx;
      } else {
        groupMap.set(key, { key, sample: ev, count: 1, latestIndex: idx });
      }
    });

    const allGroups = Array.from(groupMap.values()).sort((a, b) => {
      const tsCmp = b.sample.ts.localeCompare(a.sample.ts);
      return tsCmp !== 0 ? tsCmp : b.latestIndex - a.latestIndex;
    });
    const MAX_DEEP_SCAN_GROUPS = 25;
    const shownGroups = allGroups.slice(0, MAX_DEEP_SCAN_GROUPS);
    const shownCount = shownGroups.reduce((acc, g) => acc + g.count, 0);
    const summaryLines = shownGroups.map((g) => {
      const ev = g.sample;
      const countSuffix = g.count > 1 ? ` (x${g.count})` : "";
      return `- [${ev.level}] (${ev.source}/${ev.category}) ${ev.component}${countSuffix}: ${ev.message}`;
    });
    const headerNote =
      shownGroups.length < allGroups.length
        ? ` (showing ${shownCount} of ${currentUnresolved.length} unresolved errors across ${shownGroups.length} of ${allGroups.length} unique signatures, newest first)`
        : allGroups.length < currentUnresolved.length
          ? ` (${allGroups.length} unique signature(s), newest first)`
          : "";
    return { summaryLines, headerNote };
  };

  const ensureSelfUpdateChatId = async (
    projectId: string,
    defaultTitle: string,
  ): Promise<string> => {
    const chatsStore = useChatsStore.getState();
    await chatsStore.load(projectId).catch(() => undefined);
    const bucket = useChatsStore.getState().byProject[projectId];
    let targetChatId = bucket?.activeId ?? bucket?.sessions[0]?.id ?? null;
    if (!targetChatId) {
      const created = await chatsStore.create(projectId, {
        title: defaultTitle,
      });
      targetChatId = created.id;
    } else {
      await chatsStore.select(projectId, targetChatId).catch(() => undefined);
    }
    return targetChatId;
  };

  const handleClearSelfChat = async (): Promise<void> => {
    if (!selfUpdateProject || !activeSelfChatId || clearingChat) {
      return;
    }
    setClearingChat(true);
    setScanStatus(null);
    try {
      await useChatsStore.getState().remove(selfUpdateProject.id, activeSelfChatId);
      setScanStatus("Self-Update repair chat cleared.");
    } catch (err: unknown) {
      setScanStatus(err instanceof Error ? err.message : "Failed to clear repair chat");
    } finally {
      setClearingChat(false);
    }
  };

  const handleDeepScan = async (): Promise<void> => {
    setDeepScanBusy(true);
    setScanStatus(null);
    try {
      const refreshed = await onRefreshErrors();
      const latestEvents = Array.isArray(refreshed) ? refreshed : errorEvents;
      const currentUnresolved = latestEvents.filter((ev) => !ev.resolved);
      if (!selfUpdateProject) {
        setScanStatus(
          "Deep system scan refreshed telemetry ledger. Register or attach gladron_core to dispatch self-healing chat.",
        );
        return;
      }

      const targetChatId = await ensureSelfUpdateChatId(
        selfUpdateProject.id,
        "Self-Heal System Scan",
      );
      const { summaryLines, headerNote } = buildDeduplicatedErrorSummary(currentUnresolved);
      const prompt = [
        "Analyze & Deep System Scan for Gladron Core (`gladron_core`).",
        summaryLines.length > 0
          ? `Investigate these ${currentUnresolved.length} unresolved runtime error(s)${headerNote}, identify root causes in backend/frontend/launcher, propose fixes, and verify affected tests:\n${summaryLines.join("\n")}`
          : "No unresolved ledger errors are currently open. Audit recent flight logs, launcher health, API endpoints, and regression tests for latent defects.",
      ].join("\n\n");

      await useChatsStore.getState().send(selfUpdateProject.id, targetChatId, prompt, "agent");
      setScanStatus("Deep system scan dispatched to Self-Heal Agent.");
    } catch (err: unknown) {
      setScanStatus(err instanceof Error ? err.message : "Failed to start deep system scan");
    } finally {
      setDeepScanBusy(false);
    }
  };

  const handleFixAllErrors = async (): Promise<void> => {
    setFixAllBusy(true);
    setScanStatus(null);
    try {
      const refreshed = await onRefreshErrors();
      const latestEvents = Array.isArray(refreshed) ? refreshed : errorEvents;
      const currentUnresolved = latestEvents.filter((ev) => !ev.resolved);
      if (currentUnresolved.length === 0) {
        setScanStatus("No unresolved errors remain in the ledger.");
        return;
      }
      if (!selfUpdateProject) {
        setScanStatus(
          "Register or attach gladron_core to dispatch Fix All Errors to the self-healing agent.",
        );
        return;
      }

      const targetChatId = await ensureSelfUpdateChatId(
        selfUpdateProject.id,
        "Self-Heal Auto Fix",
      );
      const { summaryLines, headerNote } = buildDeduplicatedErrorSummary(currentUnresolved);
      const prompt = [
        "Fix All Errors for Gladron Core (`gladron_core`).",
        `Implement code fixes for every listed error below (${currentUnresolved.length} unresolved runtime error(s)${headerNote}), run affected verification tests, and clear resolved ledger entries:\n${summaryLines.join("\n")}`,
      ].join("\n\n");

      await useChatsStore.getState().send(selfUpdateProject.id, targetChatId, prompt, "agent");
      await onClearAllErrors();
      setScanStatus("Fix All Errors dispatched to Self-Heal Agent and error ledger cleared.");
    } catch (err: unknown) {
      setScanStatus(err instanceof Error ? err.message : "Failed to dispatch Fix All Errors");
    } finally {
      setFixAllBusy(false);
    }
  };

  return (
    <div
      data-testid="self-update-workspace"
      className="flex h-full min-h-0 flex-col gap-3 p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
        <div>
          <h2 className="text-sm font-semibold text-foreground">
            Gladron Core Update &amp; Bug Fix
          </h2>
          <p className="text-[0.6875rem] text-muted">
            Persistent error ledger (`logs/error_events.jsonl` &amp; `native-desktop.log`),
            automated diagnostics, and self-healing chat bound to `gladron_core`.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            onClick={() => void onRefreshErrors()}
            disabled={loadingErrors}
          >
            {loadingErrors ? "Refreshing…" : "Refresh Ledger"}
          </Button>
          <Button
            variant="secondary"
            size="sm"
            onClick={() => void onClearAllErrors()}
            disabled={errorEvents.length === 0}
          >
            Clear All
          </Button>
          <Button
            variant="primary"
            size="sm"
            data-testid="self-update-deep-scan-btn"
            loading={deepScanBusy}
            disabled={deepScanBusy || fixAllBusy}
            onClick={() => void handleDeepScan()}
          >
            Analyze &amp; Deep System Scan
          </Button>
          <Button
            variant="primary"
            size="sm"
            data-testid="self-update-fix-all-btn"
            loading={fixAllBusy}
            disabled={unresolvedEvents.length === 0 || deepScanBusy || fixAllBusy}
            onClick={() => void handleFixAllErrors()}
          >
            Fix All Errors
          </Button>
          <Button
            variant="secondary"
            size="sm"
            data-testid="self-update-rebuild-restart-btn"
            loading={rebuildingApp}
            disabled={rebuildingApp}
            onClick={() => void onRebuildAndRestart()}
          >
            Rebuild &amp; Restart App
          </Button>
          <Button variant="secondary" size="sm" onClick={onBackToChat}>
            Back to Chat
          </Button>
        </div>
      </div>

      {(selfUpdateNotice || scanStatus || errorFeedFailure) && (
        <div
          role="status"
          data-testid="self-update-status-banner"
          className={`rounded-lg border px-3 py-2 text-xs ${
            errorFeedFailure
              ? "border-rose-500/40 bg-rose-500/10 text-rose-200"
              : "border-primary/40 bg-primary/10 text-foreground"
          }`}
        >
          {errorFeedFailure ?? selfUpdateNotice ?? scanStatus}
        </div>
      )}

      <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 lg:grid-cols-12">
        <div className="flex min-h-0 flex-col gap-3 overflow-hidden rounded-xl border border-border bg-card/50 p-3 lg:col-span-5">
          <div className="flex items-center justify-between border-b border-border/70 pb-2">
            <span className="text-xs font-semibold uppercase tracking-wider text-muted">
              Captured Errors ({unresolvedEvents.length} unresolved / {errorEvents.length} total)
            </span>
          </div>

          <div className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-1">
            {errorEvents.length === 0 ? (
              <p className="py-6 text-center text-xs text-muted">
                No runtime errors captured yet. API 5xx, unhandled UI errors, and native desktop
                log failures appear here automatically.
              </p>
            ) : (
              errorEvents.map((ev) => (
                <div
                  key={ev.id}
                  data-testid={`error-ledger-item-${ev.id}`}
                  className={`rounded-lg border p-2.5 text-xs ${
                    ev.resolved
                      ? "border-border/60 bg-background/30 opacity-60"
                      : "border-rose-500/40 bg-rose-500/10"
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5 font-mono text-[0.625rem]">
                        <span className="rounded bg-rose-500/20 px-1.5 py-0.5 font-semibold text-rose-300">
                          {ev.level}
                        </span>
                        <span className="text-foreground">{ev.source}</span>
                        <span className="text-muted">· {ev.category}</span>
                        {ev.component && <span className="text-muted">· {ev.component}</span>}
                      </div>
                      <p className="mt-1 break-words whitespace-pre-wrap text-foreground">
                        {ev.message}
                      </p>
                      <p className="mt-1 font-mono text-[0.625rem] text-muted">{ev.ts}</p>
                    </div>
                    {!ev.resolved && (
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => void onResolveError(ev.id)}
                      >
                        Resolve
                      </Button>
                    )}
                  </div>
                </div>
              ))
            )}
          </div>
        </div>

        <div className="flex min-h-0 flex-col overflow-hidden rounded-xl border border-border bg-card/50 lg:col-span-7">
          <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-2 text-xs font-semibold text-foreground">
            <span>Self-Update &amp; Bug-Fix Repair Chat (`gladron_core`)</span>
            {selfUpdateProject && (
              <div className="flex items-center gap-2">
                <span className="font-mono text-[0.625rem] text-muted">{selfUpdateProject.name}</span>
                <button
                  type="button"
                  data-testid="self-update-delete-chat-btn"
                  disabled={!activeSelfChatId || clearingChat}
                  onClick={() => void handleClearSelfChat()}
                  className="cursor-pointer rounded border border-border px-2 py-0.5 text-[0.625rem] font-medium text-muted transition-colors hover:border-rose-500/50 hover:bg-rose-500/15 hover:text-rose-200 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  {clearingChat ? "Clearing…" : "Delete Chat"}
                </button>
              </div>
            )}
          </div>
          {selfUpdateProject ? (
            <ChatWorkspace
              projectId={selfUpdateProject.id}
              defaultMode="agent"
              composerPlaceholder="Describe the Gladron Core bug or self-update task to diagnose and fix..."
              onOpenSettings={onOpenSettings}
              onOpenPlanDrawer={onOpenPlanDrawer}
              className="min-h-0 flex-1"
            />
          ) : (
            <div className="flex flex-1 items-center justify-center p-6 text-center text-xs text-muted">
              `gladron_core` workspace project is not attached yet. Attach or bootstrap the
              repository to run in-app self-healing repairs directly.
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

export function App(): ReactElement {
  const isMini = typeof window !== "undefined" && window.location.pathname === "/mini";
  const isTestMode = import.meta.env.MODE === "test";

  const { status, bootstrap, connectStream } = useSessionStore();
  const {
    projects,
    activeProjectId,
    select,
    analysis: analysisByProject,
    approveAnalysis,
  } = useProjectsStore();
  const activeAnalysisStatus = activeProjectId
    ? analysisByProject?.[activeProjectId]?.status
    : undefined;
  const theme = useSettingsStore((s) => s.theme);
  const byProject = useRunStore((s) => s.byProject);
  const plan = usePlanningStore((s) => s.plan);
  const inception = usePlanningStore((s) => s.inception);
  const chatBucket = useChatsStore((s) =>
    activeProjectId ? s.byProject[activeProjectId] : undefined,
  );
  const rules = useMemoryStore((s) => s.rules);
  const fileCache = useMemoryStore((s) => s.fileCache);

  const [splashVisible, setSplashVisible] = useState<boolean>(!isTestMode && !isMini);
  const [workspaceView, setWorkspaceView] = useState<WorkspaceView>("chat");
  const [activeDrawer, setActiveDrawer] = useState<DrawerId | null>(null);
  const [planDrawerTab, setPlanDrawerTab] = useState<PlanDrawerTab>("plan");
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(false);
  const [bottomTrafficOpen, setBottomTrafficOpen] = useState<boolean>(false);
  const [errorEvents, setErrorEvents] = useState<ErrorEventRecordDTO[]>([]);
  const [loadingErrors, setLoadingErrors] = useState<boolean>(false);
  const [errorFeedFailure, setErrorFeedFailure] = useState<string | null>(null);
  const [repairBannerDismissed, setRepairBannerDismissed] = useState<boolean>(false);
  const [newProjectModalOpen, setNewProjectModalOpen] = useState<boolean>(false);
  const [settingsOpen, setSettingsOpen] = useState<boolean>(false);
  const [settingsTab, setSettingsTab] = useState<SettingsTabId>("general");
  const [onboardingDismissed, setOnboardingDismissed] = useState<boolean>(false);
  const [isOnboardingActive, setIsOnboardingActive] = useState<boolean | null>(null);
  const [dismissedHaltedState, setDismissedHaltedState] = useState<string | null>(null);
  const [inspectorModuleId, setInspectorModuleId] = useState<string | null>(null);
  const [ruleDraftText, setRuleDraftText] = useState<string>("");
  const [ruleDraftScope, setRuleDraftScope] = useState<string>("global");
  const [ruleDraftReason, setRuleDraftReason] = useState<string>("");
  const [ruleSaving, setRuleSaving] = useState<boolean>(false);
  const [ruleError, setRuleError] = useState<string | null>(null);
  const [selfUpdateNotice, setSelfUpdateNotice] = useState<string | null>(null);
  const [rebuildingApp, setRebuildingApp] = useState<boolean>(false);

  const selfUpdateInFlightRef = useRef<boolean>(false);
  const prevSelfUpdateRunRef = useRef<{
    projectId: string | null;
    runState: string | null;
    runVersion: number;
  }>({ projectId: null, runState: null, runVersion: 0 });
  const triggeredSelfUpdateVersionRef = useRef<number | null>(null);

  const selfUpdateProject = projects.find((p) => isSelfUpdateProject(p)) ?? null;
  const selfUpdateProjectId = selfUpdateProject?.id ?? null;
  const unresolvedErrors = errorEvents.filter((ev) => !ev.resolved);
  const unresolvedErrorCount = unresolvedErrors.length;

  const activeProject = projects.find((p) => p.id === activeProjectId) ?? null;
  const activeRun = activeProjectId ? byProject[activeProjectId] : undefined;
  const runState = activeRun?.runState ?? "IDLE";
  const modules = activeRun?.modules ?? [];

  // Startup splash overlay (~850ms, skippable)
  useEffect(() => {
    if (!splashVisible) {
      return;
    }
    const timer = window.setTimeout(() => {
      setSplashVisible(false);
    }, 850);
    return () => window.clearTimeout(timer);
  }, [splashVisible]);

  // Sync active color theme onto document root
  useEffect(() => {
    applyDocumentTheme(theme);
  }, [theme]);

  const openSettings = (tab?: SettingsTabId | ShellSettingsTab): void => {
    const resolvedTab: SettingsTabId = tab ?? "general";
    setSettingsTab(resolvedTab);
    setSettingsOpen(true);
    logUiEvent({
      category: "app.settings",
      level: "INFO",
      component: "App",
      message: `Opened settings modal (${resolvedTab})`,
      detail: { tab: resolvedTab, project_id: activeProjectId },
    });
  };

  const closeSettings = (): void => {
    setSettingsOpen(false);
    logUiEvent({
      category: "app.settings",
      level: "INFO",
      component: "App",
      message: `Closed settings modal (${settingsTab})`,
      detail: { tab: settingsTab, project_id: activeProjectId },
    });
  };

  const refreshDrawerData = (drawerId: DrawerId): void => {
    const pid = useProjectsStore.getState().activeProjectId ?? activeProjectId;
    if (!pid) {
      return;
    }
    if (drawerId === "plan") {
      const planning = usePlanningStore.getState();
      void planning.loadPlan?.(pid).catch(() => undefined);
      void planning.loadInceptionStatus?.(pid).catch(() => undefined);
    } else if (drawerId === "pipeline") {
      void useRunStore.getState().loadState?.(pid).catch(() => undefined);
      void usePlanningStore.getState().loadPlan?.(pid).catch(() => undefined);
    } else if (drawerId === "brain") {
      const memory = useMemoryStore.getState();
      void memory.loadRules?.(pid).catch(() => undefined);
      const treeKnownForProject = memory.treeProjectId === pid;
      if (treeKnownForProject) {
        if (memory.tree.includes(".gladron_brain/Rules.md")) {
          void memory.loadFile?.(pid, ".gladron_brain/Rules.md").catch(() => undefined);
        }
      } else {
        void (async () => {
          await memory.loadTree?.(pid);
          const refreshed = useMemoryStore.getState();
          if (
            refreshed.treeProjectId === pid &&
            refreshed.tree.includes(".gladron_brain/Rules.md")
          ) {
            await refreshed.loadFile?.(pid, ".gladron_brain/Rules.md");
          }
        })().catch(() => undefined);
      }
    } else if (drawerId === "codemap" || drawerId === "radar") {
      void useProjectsStore.getState().loadAnalysis?.(pid).catch(() => undefined);
    }
  };

  const handleToggleDrawer = (drawerId: DrawerId): void => {
    const willOpen = activeDrawer !== drawerId;
    setActiveDrawer((prev) => (prev === drawerId ? null : drawerId));
    if (drawerId !== "pipeline") {
      setInspectorModuleId(null);
    }
    if (willOpen) {
      setWorkspaceView("chat");
      setSidebarCollapsed(true);
      refreshDrawerData(drawerId);
    }
    logUiEvent({
      category: "app.drawer",
      level: "INFO",
      component: "App",
      message: `Toggled drawer ${drawerId}`,
      detail: { drawer: drawerId, project_id: activeProjectId },
    });
  };

  const handleSelectWorkspaceView = (view: WorkspaceView): void => {
    setWorkspaceView(view);
    if (view === "automations" || view === "self_update") {
      setActiveDrawer(null);
      setSidebarCollapsed(true);
    }
    if (view === "self_update") {
      setRepairBannerDismissed(true);
    }
    logUiEvent({
      category: "app.workspace",
      level: "INFO",
      component: "App",
      message: `Switched workspace view to ${view}`,
      detail: { view, project_id: activeProjectId },
    });
  };

  const loadErrorEvents = useCallback(async (): Promise<ErrorEventRecordDTO[] | undefined> => {
    if (typeof logsApi?.errorEvents !== "function") {
      return undefined;
    }
    setLoadingErrors(true);
    try {
      const res = await logsApi.errorEvents({ limit: 100, includeResolved: false });
      const next = Array.isArray(res.events) ? res.events : [];
      setErrorEvents(next);
      setErrorFeedFailure(null);
      return next;
    } catch (err: unknown) {
      setErrorFeedFailure(
        err instanceof Error ? err.message : "Unable to load error telemetry ledger",
      );
      return undefined;
    } finally {
      setLoadingErrors(false);
    }
  }, []);

  const handleResolveError = async (errorId: string): Promise<void> => {
    if (typeof logsApi?.clearErrorEvents !== "function") return;
    await logsApi.clearErrorEvents([errorId]);
    await loadErrorEvents();
  };

  const handleClearAllErrors = async (): Promise<void> => {
    if (typeof logsApi?.clearErrorEvents !== "function") return;
    await logsApi.clearErrorEvents();
    await loadErrorEvents();
  };

  // 1. Boot session on mount if booting
  useEffect(() => {
    if (!isMini && useSessionStore.getState().status === "booting") {
      void bootstrap();
    }
  }, [bootstrap, isMini]);

  // 2. Connect streaming WebSocket and load initial project/vault/catalog data once ready
  useEffect(() => {
    if (!isMini && status === "ready") {
      void connectStream();
      const settingsStore = useSettingsStore.getState();
      if (typeof settingsStore.loadCatalog === "function") {
        void settingsStore.loadCatalog().catch(() => undefined);
      }
      if (typeof settingsStore.loadWorkersProbe === "function") {
        void settingsStore.loadWorkersProbe().catch(() => undefined);
      }
      void Promise.all([
        useProjectsStore.getState().load(),
        settingsStore.loadVault(),
      ]).then(() => {
        const projs = useProjectsStore.getState().projects;
        const keys = useSettingsStore.getState().vaultKeys;
        const visible = projs.filter((p) => !isSelfUpdateProject(p));
        const first = visible[0] ?? projs[0];
        if (first && !useProjectsStore.getState().activeProjectId) {
          void useProjectsStore.getState().select(first.id);
        }
        if (visible.length === 0 && !keys.some((k) => k.hasValue)) {
          setIsOnboardingActive(true);
        } else {
          setIsOnboardingActive(false);
        }
      });
    }
  }, [status, connectStream, isMini]);

  // 2b. Poll & reactively refresh persistent error telemetry ledger
  useEffect(() => {
    if (isMini || status !== "ready") {
      return;
    }
    let cancelled = false;
    if (typeof logsApi?.errorEvents === "function") {
      void logsApi
        .errorEvents({ limit: 100, includeResolved: false })
        .then((res) => {
          if (!cancelled) {
            setErrorEvents(Array.isArray(res.events) ? res.events : []);
            setErrorFeedFailure(null);
          }
        })
        .catch((err: unknown) => {
          if (!cancelled) {
            setErrorFeedFailure(
              err instanceof Error ? err.message : "Unable to load error telemetry ledger",
            );
          }
        });
    }
    const unsubApi = subscribeApiErrorEvents(() => {
      setRepairBannerDismissed(false);
      void loadErrorEvents();
    });
    const unsubUi = subscribeUiErrorEvents(() => {
      setRepairBannerDismissed(false);
      void loadErrorEvents();
    });
    return () => {
      cancelled = true;
      unsubApi();
      unsubUi();
    };
  }, [status, isMini, loadErrorEvents]);

  // 2c. Preload self-update project chats when Self-Update workspace opens
  useEffect(() => {
    if (workspaceView === "self_update" && selfUpdateProject) {
      void useChatsStore.getState().load(selfUpdateProject.id).catch(() => undefined);
    }
  }, [workspaceView, selfUpdateProject]);

  const triggerAppSelfUpdate = useCallback(
    async (trigger: "manual" | "verified_run"): Promise<void> => {
      if (selfUpdateInFlightRef.current) {
        return;
      }
      selfUpdateInFlightRef.current = true;
      setRebuildingApp(true);
      setSelfUpdateNotice("Updating & restarting Gladron Core...");
      logUiEvent({
        category: "system.self_update",
        level: "INFO",
        component: "App",
        message: "Updating & restarting Gladron Core...",
        detail: { trigger },
      });
      try {
        // Commit the Updating & restarting notice before launching the shutdown/rebuild trigger.
        await new Promise<void>((resolve) => {
          window.setTimeout(resolve, 0);
        });
        if (typeof systemApi?.selfUpdate === "function") {
          await systemApi.selfUpdate({ auto_restart: true });
        }
      } catch (err: unknown) {
        selfUpdateInFlightRef.current = false;
        setRebuildingApp(false);
        setSelfUpdateNotice(
          err instanceof Error
            ? err.message
            : "Failed to trigger Gladron Core self-update",
        );
      }
    },
    [],
  );

  // 2d. Auto-trigger self-update rebuild & restart once a Gladron Core self-update run passes verification
  useEffect(() => {
    if (isMini || status !== "ready" || !selfUpdateProjectId) {
      prevSelfUpdateRunRef.current = { projectId: null, runState: null, runVersion: 0 };
      return;
    }

    const seed = useRunStore.getState().byProject[selfUpdateProjectId];
    prevSelfUpdateRunRef.current = {
      projectId: selfUpdateProjectId,
      runState: seed?.runState ?? null,
      runVersion: seed?.runVersion ?? 0,
    };

    if (activeProjectId !== selfUpdateProjectId) {
      const loadFn = useRunStore.getState().loadState;
      if (typeof loadFn === "function") {
        void loadFn(selfUpdateProjectId).catch(() => undefined);
      }
    }

    const activeExecutionStates = new Set([
      "INCEPTION",
      "PREPARING",
      "DISPATCHED",
      "WORKING",
      "VERIFYING",
      "DIAGNOSING",
    ]);

    const unsubscribe = useRunStore.subscribe((state) => {
      const snap = state.byProject[selfUpdateProjectId];
      if (!snap) return;

      const prev = prevSelfUpdateRunRef.current;
      if (prev.projectId !== selfUpdateProjectId || prev.runState === null) {
        prevSelfUpdateRunRef.current = {
          projectId: selfUpdateProjectId,
          runState: snap.runState,
          runVersion: snap.runVersion,
        };
        return;
      }

      const allAttempts = Object.values(snap.attempts).flat();
      const hasPassingVerification = allAttempts.some((a) => a.passed === true);
      const hasFailedVerification = allAttempts.some((a) => a.passed === false);
      const transitionedToCompleted =
        prev.runState !== "COMPLETED" &&
        snap.runState === "COMPLETED" &&
        (activeExecutionStates.has(prev.runState) || hasPassingVerification) &&
        (!hasFailedVerification || prev.runState === "VERIFYING");

      prevSelfUpdateRunRef.current = {
        projectId: selfUpdateProjectId,
        runState: snap.runState,
        runVersion: snap.runVersion,
      };

      if (
        transitionedToCompleted &&
        triggeredSelfUpdateVersionRef.current !== snap.runVersion
      ) {
        triggeredSelfUpdateVersionRef.current = snap.runVersion;
        void triggerAppSelfUpdate("verified_run");
      }
    });

    return () => {
      unsubscribe();
    };
  }, [isMini, status, selfUpdateProjectId, activeProjectId, triggerAppSelfUpdate]);

  // 3. Per-project data: load routes, usage, chats, analysis, prepare status, run, plan, and memory
  useEffect(() => {
    if (!activeProjectId) {
      return;
    }
    const settingsStore = useSettingsStore.getState();
    const chatsStore = useChatsStore.getState();
    const projectsStore = useProjectsStore.getState();
    const runStore = useRunStore.getState();
    const planningStore = usePlanningStore.getState();
    const memoryStore = useMemoryStore.getState();

    void settingsStore.loadRoutes(activeProjectId);
    void settingsStore.loadUsage(activeProjectId);
    void chatsStore.load(activeProjectId).catch(() => undefined);
    void projectsStore.loadAnalysis(activeProjectId).catch(() => undefined);
    if (typeof projectsStore.loadPrepareStatus === "function") {
      void projectsStore.loadPrepareStatus(activeProjectId).catch(() => undefined);
    }
    if (typeof runStore.loadState === "function") {
      void runStore.loadState(activeProjectId).catch(() => undefined);
    }
    if (typeof planningStore.loadPlan === "function") {
      void planningStore.loadPlan(activeProjectId).catch(() => undefined);
    }
    if (typeof planningStore.loadInceptionStatus === "function") {
      void planningStore.loadInceptionStatus(activeProjectId).catch(() => undefined);
    }
    if (typeof memoryStore.loadRules === "function") {
      void memoryStore.loadRules(activeProjectId).catch(() => undefined);
    }
    if (typeof memoryStore.loadTree === "function") {
      void memoryStore
        .loadTree(activeProjectId)
        .then(() => {
          const latestMem = useMemoryStore.getState();
          if (
            latestMem.treeProjectId === activeProjectId &&
            latestMem.tree.includes(".gladron_brain/Rules.md") &&
            typeof latestMem.loadFile === "function"
          ) {
            void latestMem
              .loadFile(activeProjectId, ".gladron_brain/Rules.md")
              .catch(() => undefined);
          }
        })
        .catch(() => undefined);
    }
  }, [activeProjectId]);

  if (isMini) {
    return <MiniWidget />;
  }

  // Full-Screen Authentication and Network States
  if (status === "booting") {
    return (
      <main className="flex h-screen w-screen items-center justify-center bg-background p-0">
        <h1 className="sr-only">Gladron Core</h1>
        <div
          role="status"
          aria-label="Loading session"
          className="flex flex-col items-center justify-center gap-4 text-center"
        >
          <GladronLogo size={104} className="block gladron-splash-logo" />
          <span className="block pl-[0.08em] text-center text-lg font-semibold leading-none tracking-[0.08em] text-[#ef4444]">
            Gladron Core
          </span>
          <span className="sr-only">Connecting to Gladron Core...</span>
        </div>
      </main>
    );
  }

  if (status === "needs_token") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background p-6">
        <h1 className="sr-only">Gladron Core</h1>
        <Card className="max-w-md p-6 text-center shadow-lg">
          <p className="text-xl font-bold text-foreground">Gladron Core</p>
          <p className="mt-3 text-sm text-muted">
            Start Gladron from the launcher; the panel receives its access token automatically.
          </p>
        </Card>
      </main>
    );
  }

  if (status === "unauthorized") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background p-6">
        <h1 className="sr-only">Gladron Core</h1>
        <Card className="max-w-md border-danger p-6 text-center shadow-lg">
          <p className="text-xl font-bold text-danger">Gladron Core</p>
          <p className="mt-2 text-sm font-semibold text-foreground">Access Token Unauthorized</p>
          <p className="mt-2 text-xs text-muted">
            The provided authentication token is invalid or has expired. Please restart the session.
          </p>
        </Card>
      </main>
    );
  }

  if (status === "offline") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background p-6">
        <h1 className="sr-only">Gladron Core</h1>
        <Card className="max-w-md border-warning p-6 text-center shadow-lg">
          <p className="text-xl font-bold text-warning">Gladron Core</p>
          <p className="mt-2 text-sm font-semibold text-foreground">Backend Service Offline</p>
          <p className="mt-2 text-xs text-muted">
            Unable to connect to the backend server. Verify the local daemon process is active.
          </p>
        </Card>
      </main>
    );
  }

  const openProjectDrawer = (drawerId: DrawerId): void => {
    setWorkspaceView("chat");
    setActiveDrawer(drawerId);
    setSidebarCollapsed(true);
    refreshDrawerData(drawerId);
  };

  const handleNewProject = (): void => {
    const hasProjects = useProjectsStore.getState().projects.length > 0 || projects.length > 0;
    if (hasProjects) {
      setNewProjectModalOpen(true);
    } else {
      setWorkspaceView("chat");
      setActiveDrawer(null);
      void select(null);
    }
  };

  // Register command palette items
  const paletteCommands: CommandItem[] = [
    {
      id: "switch-chat",
      title: "Switch to Chat",
      hint: "Workspace",
      run: () => {
        setWorkspaceView("chat");
        setActiveDrawer(null);
      },
      keywords: ["chat", "conversation", "workspace"],
    },
    {
      id: "switch-automations",
      title: "Automations & Brain",
      hint: "Workspace",
      run: () => handleSelectWorkspaceView("automations"),
      keywords: ["automations", "brain", "rules", "workflow"],
    },
    {
      id: "open-plan-drawer",
      title: "Open Plan & Review",
      hint: "Drawer",
      run: () => {
        setPlanDrawerTab("plan");
        openProjectDrawer("plan");
      },
      keywords: ["plan", "review", "inception", "spec"],
    },
    {
      id: "switch-pipeline",
      title: "Pipeline",
      hint: "Drawer",
      run: () => openProjectDrawer("pipeline"),
      keywords: ["pipeline", "gates", "verification", "dag"],
    },
    {
      id: "switch-brain",
      title: "Brain",
      hint: "Drawer",
      run: () => openProjectDrawer("brain"),
      keywords: ["brain", "rules", "decisions", "adr", "proposals"],
    },
    {
      id: "switch-codemap",
      title: "Code Map",
      hint: "Drawer",
      run: () => openProjectDrawer("codemap"),
      keywords: ["codemap", "graph", "symbols"],
    },
    {
      id: "switch-radar",
      title: "Radar",
      hint: "Drawer",
      run: () => openProjectDrawer("radar"),
      keywords: ["radar", "dependencies", "tech-lock"],
    },
    {
      id: "switch-logs",
      title: "Logs",
      hint: "Drawer",
      run: () => openProjectDrawer("logs"),
      keywords: ["logs", "telemetry", "flight", "recorder"],
    },
    {
      id: "switch-self-update",
      title: "Gladron Core Update & Bug Fix",
      hint: "Workspace",
      run: () => handleSelectWorkspaceView("self_update"),
      keywords: ["error", "repair", "self-update", "bug", "telemetry"],
    },
    {
      id: "toggle-traffic-panel",
      title: "Toggle Agent Activity & API Traffic",
      hint: "Panel",
      run: () => setBottomTrafficOpen((prev) => !prev),
      keywords: ["traffic", "api", "cli", "activity", "feed"],
    },
    {
      id: "toggle-sidebar",
      title: "Toggle Sidebar",
      hint: "View",
      run: () => setSidebarCollapsed((prev) => !prev),
      keywords: ["sidebar", "collapse", "expand"],
    },
    {
      id: "open-settings",
      title: "Open Settings",
      hint: "Settings",
      run: () => openSettings(),
      keywords: ["settings", "preferences", "keys", "providers", "models", "workers"],
    },
    {
      id: "open-onboarding",
      title: "Open Onboarding",
      hint: "Wizard",
      run: () => {
        setOnboardingDismissed(false);
        setIsOnboardingActive(true);
      },
      keywords: ["onboarding", "wizard", "setup"],
    },
    {
      id: "start-resume",
      title: "Start / Resume Run",
      hint: "Control",
      run: () => {
        if (activeProjectId) {
          if (runState === "IDLE") {
            void controlApi.send(activeProjectId, "start");
          } else {
            void controlApi.send(activeProjectId, "resume");
          }
        }
      },
      keywords: ["start", "resume", "run"],
    },
    {
      id: "pause-run",
      title: "Pause Execution",
      hint: "Control",
      run: () => {
        if (activeProjectId) {
          const rpc =
            typeof controlApi.pause === "function"
              ? controlApi.pause(activeProjectId)
              : controlApi.send(activeProjectId, "pause");
          void rpc.catch(() => undefined).finally(() => {
            const chatsState = useChatsStore.getState();
            if (typeof chatsState.cancelActive === "function") {
              void chatsState.cancelActive(activeProjectId).catch(() => undefined);
            }
            void useRunStore.getState().loadState(activeProjectId).catch(() => undefined);
          });
        }
      },
      keywords: ["pause", "stop"],
    },
    {
      id: "approve-run",
      title: "Approve Module",
      hint: "Control",
      run: () => {
        if (activeProjectId) {
          void controlApi.send(activeProjectId, "approve");
        }
      },
      keywords: ["approve", "next"],
    },
    {
      id: "abort-run",
      title: "Emergency Stop",
      hint: "Control",
      run: () => {
        if (activeProjectId) {
          const rpc =
            typeof controlApi.emergencyStop === "function"
              ? controlApi.emergencyStop(activeProjectId)
              : controlApi.send(activeProjectId, "abort");
          void rpc.catch(() => undefined).finally(() => {
            const chatsState = useChatsStore.getState();
            if (typeof chatsState.cancelActive === "function") {
              void chatsState.cancelActive(activeProjectId).catch(() => undefined);
            }
            void useRunStore.getState().loadState(activeProjectId).catch(() => undefined);
          });
        }
      },
      keywords: ["abort", "emergency", "stop"],
    },
    {
      id: "new-project",
      title: "New Project",
      hint: "Project",
      run: () => handleNewProject(),
      keywords: ["new", "project", "create", "folder"],
    },
    {
      id: "new-chat",
      title: "New Chat",
      hint: "Chat",
      run: () => {
        const state = useProjectsStore.getState();
        const pid = state.activeProjectId ?? state.projects[0]?.id ?? null;
        if (pid) {
          setWorkspaceView("chat");
          setActiveDrawer(null);
          if (state.activeProjectId !== pid) {
            void state.select(pid);
          }
          void useChatsStore.getState().create(pid);
        }
      },
      keywords: ["chat", "new", "conversation"],
    },
    {
      id: "sync-models",
      title: "Sync Models",
      hint: "Models",
      run: () => {
        void useSettingsStore.getState().syncModels();
      },
      keywords: ["models", "sync", "catalog"],
    },
    {
      id: "open-project-models",
      title: "Open Project Models",
      hint: "Settings",
      run: () => openSettings("models"),
      keywords: ["models", "routes", "fallback"],
    },
    ...projects.map((proj) => ({
      id: `select-proj-${proj.id}`,
      title: `Select Project: ${proj.name}`,
      hint: "Project",
      run: () => {
        setWorkspaceView("chat");
        void select(proj.id);
      },
      keywords: [proj.name, "project"],
    })),
  ];

  const showOnboarding = Boolean(isOnboardingActive && !onboardingDismissed);
  const showTriageOverlay = isHaltedState(runState) && dismissedHaltedState !== runState;

  const doneCount = modules.filter(
    (m) => m.status === "DONE" || m.status === "SKIPPED",
  ).length;
  const hasPlanModules = Boolean((plan?.modules?.length ?? 0) > 0 || modules.length > 0);
  const chatActivity = activeProjectId
    ? getChatActivityState(chatBucket)
    : { active: false, halted: false };
  const rawProgress = resolveStageProgress(
    activeProjectId,
    runState,
    hasPlanModules,
    doneCount,
    modules.length,
  );
  const progress =
    chatActivity.active && rawProgress.tone !== "red"
      ? {
          ...rawProgress,
          stage: rawProgress.stage === 1 ? 3 : rawProgress.stage,
          tone: "green" as StageTone,
        }
      : !chatActivity.active && chatActivity.halted && rawProgress.tone === "idle"
        ? { ...rawProgress, tone: "red" as StageTone }
        : rawProgress;
  const activeStageStyle = ACTIVE_STAGE_PILL[progress.tone];

  const rawForks = Array.isArray(inception?.forks) ? inception.forks : [];
  const answeredForkIds = new Set(
    (Array.isArray(inception?.answers) ? inception.answers : []).map(
      (a) => (a as { fork_id?: string }).fork_id ?? "",
    ),
  );
  const unansweredForksCount = rawForks.filter((f) => {
    const forkId = (f as { id?: string }).id ?? "";
    return forkId !== "" && !answeredForkIds.has(forkId);
  }).length;
  const pendingDecisionsCount = activeRun?.pendingDecisions?.length ?? 0;
  const planHasUrgentAttention =
    runState === "AWAITING_DECISION" ||
    runState === "AWAITING_APPROVAL" ||
    pendingDecisionsCount > 0;
  const planHasPending =
    planHasUrgentAttention ||
    unansweredForksCount > 0 ||
    Boolean(plan && (plan.modules?.length ?? 0) > 0 && plan.state !== "APPROVED" && plan.state !== "LOCKED") ||
    activeProject?.onboarding_status === "pending_approval";

  const rulesFileContent =
    (activeProjectId
      ? fileCache[brainCacheKey(activeProjectId, ".gladron_brain/Rules.md")]?.content
      : undefined) ??
    (Array.isArray(rules) && rules.length > 0
      ? rules.map((r) => `- [${r.rule_id}] (${r.scope ?? "global"}) ${r.text}`).join("\n")
      : "# .gladron_brain/Rules.md\nNo persisted rules recorded for this project yet.");

  const handleAddRule = async (event: FormEvent): Promise<void> => {
    event.preventDefault();
    if (!activeProjectId || !ruleDraftText.trim() || ruleSaving) {
      return;
    }
    setRuleSaving(true);
    setRuleError(null);
    try {
      const trimmedReason = ruleDraftReason.trim();
      await useMemoryStore.getState().saveRule(activeProjectId, {
        text: ruleDraftText.trim(),
        scope: ruleDraftScope.trim() || "global",
        ...(trimmedReason ? { reason: trimmedReason } : {}),
      });
      await useMemoryStore.getState().loadRules(activeProjectId).catch(() => undefined);
      setRuleDraftText("");
      setRuleDraftReason("");
    } catch (err: unknown) {
      setRuleError(err instanceof Error ? err.message : "Failed to save rule");
    } finally {
      setRuleSaving(false);
    }
  };

  const drawerTitleMap: Record<Exclude<DrawerId, "plan">, string> = {
    pipeline: "Pipeline",
    brain: "Brain",
    codemap: "Code Map",
    radar: "Radar",
    logs: "Logs",
  };

  return (
    <>
      <h1 className="sr-only">Gladron Core</h1>

      {splashVisible && (
        <button
          type="button"
          data-testid="startup-splash-overlay"
          aria-label="Skip Gladron Core startup splash"
          onClick={() => setSplashVisible(false)}
          className="gladron-splash-overlay fixed inset-0 z-50 m-0 flex h-full w-full cursor-pointer items-center justify-center border-0 bg-background p-0 text-center"
        >
          <div className="flex flex-col items-center justify-center gap-4 text-center">
            <GladronLogo size={104} className="block gladron-splash-logo" />
            <span className="block pl-[0.08em] text-center text-lg font-semibold leading-none tracking-[0.08em] text-[#ef4444]">
              Gladron Core
            </span>
          </div>
        </button>
      )}

      <Layout
        sidebar={
          <Sidebar
            collapsed={sidebarCollapsed}
            activeWorkspaceView={workspaceView}
            onSelectWorkspaceView={handleSelectWorkspaceView}
            onNewProject={handleNewProject}
            onOpenSettings={openSettings}
            unresolvedErrorCount={unresolvedErrorCount}
          />
        }
        topBar={
          <TopBar
            sidebarCollapsed={sidebarCollapsed}
            onToggleSidebar={() => setSidebarCollapsed((prev) => !prev)}
          />
        }
        panel={
          bottomTrafficOpen ? (
            <BottomTrafficPanel
              projectId={activeProjectId}
              onClose={() => setBottomTrafficOpen(false)}
            />
          ) : undefined
        }
        panelOpen={bottomTrafficOpen}
        onTogglePanel={() => setBottomTrafficOpen((prev) => !prev)}
        bottomBar={
          <div className="flex flex-wrap items-center justify-between gap-2 text-[0.6875rem]">
            <div className="flex items-center gap-2 text-muted">
              <span>
                {workspaceView === "self_update"
                  ? "Self-Update & Bug Fix"
                  : workspaceView === "automations"
                    ? "Automations & Brain"
                    : (activeProject?.name ?? "No Project")}
              </span>
              {unresolvedErrorCount > 0 && (
                <button
                  type="button"
                  onClick={() => handleSelectWorkspaceView("self_update")}
                  className="cursor-pointer rounded-full border border-rose-500/40 bg-rose-500/15 px-2 py-0.5 text-[0.625rem] font-medium text-rose-300 hover:bg-rose-500/25"
                >
                  {unresolvedErrorCount} issue(s)
                </button>
              )}
            </div>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                data-testid="bottom-traffic-toggle-btn"
                aria-pressed={bottomTrafficOpen}
                onClick={() => setBottomTrafficOpen((prev) => !prev)}
                className={`cursor-pointer rounded-md border px-2.5 py-1 text-[0.6875rem] font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                  bottomTrafficOpen
                    ? "border-primary/50 bg-primary/15 text-foreground"
                    : "border-border bg-card/70 text-muted hover:bg-raised hover:text-foreground"
                }`}
              >
                Traffic &amp; Activity
              </button>
              <button
                type="button"
                data-testid="bottom-logs-toggle-btn"
                aria-pressed={activeDrawer === "logs"}
                onClick={() => handleToggleDrawer("logs")}
                disabled={!activeProjectId}
                className={`cursor-pointer rounded-md border px-2.5 py-1 text-[0.6875rem] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                  activeDrawer === "logs"
                    ? "border-primary/50 bg-primary/15 text-foreground"
                    : "border-border bg-card/70 text-muted hover:bg-raised hover:text-foreground"
                }`}
              >
                Logs
              </button>
            </div>
          </div>
        }
        sidebarCollapsed={sidebarCollapsed}
      >
        {/* Global Self-Update Notice Banner (when triggered from outside self-update workspace) */}
        {selfUpdateNotice && workspaceView !== "self_update" && (
          <div
            role="status"
            data-testid="global-self-update-banner"
            className="mx-3 mt-2 rounded-lg border border-primary/40 bg-primary/10 px-3 py-2 text-xs text-foreground shadow-sm"
          >
            {selfUpdateNotice}
          </div>
        )}

        {/* Proactive Floating Error Notification Banner */}
        {unresolvedErrorCount > 0 &&
          !repairBannerDismissed &&
          workspaceView !== "self_update" && (
            <div
              role="alert"
              data-testid="issue-detected-banner"
              className="mx-3 mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-500/50 bg-rose-500/12 px-3 py-2 text-xs text-foreground shadow-sm"
            >
              <div className="min-w-0 flex-1">
                <span className="font-semibold text-rose-300">
                  Issue Detected — Repair?
                </span>
                <span className="ml-2 text-muted break-words">
                  {unresolvedErrorCount} unresolved error(s):{" "}
                  {unresolvedErrors[0]?.message ?? "Check Gladron error ledger."}
                </span>
              </div>
              <div className="flex shrink-0 items-center gap-2">
                <Button
                  variant="primary"
                  size="sm"
                  data-testid="repair-in-self-update-btn"
                  onClick={() => handleSelectWorkspaceView("self_update")}
                >
                  Repair in Gladron Core Update
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="dismiss-issue-banner-btn"
                  onClick={() => setRepairBannerDismissed(true)}
                >
                  Dismiss
                </Button>
              </div>
            </div>
          )}

        {/* Override banner when manual override paused */}
        <OverrideBanner
          projectId={activeProjectId ?? undefined}
          active={Boolean(
            activeRun?.pause &&
              (activeRun.pause as { reason?: string }).reason === "manual_override",
          )}
        />

        {showOnboarding ? (
          <div className="mx-auto max-w-4xl p-6">
            <div className="mb-4 flex items-center justify-between">
              <h2 className="text-lg font-bold text-foreground">Welcome to Gladron Core</h2>
              <button
                type="button"
                onClick={() => {
                  setIsOnboardingActive(false);
                  setOnboardingDismissed(true);
                }}
                className="text-xs text-muted underline hover:text-foreground"
              >
                Skip to Dashboard
              </button>
            </div>
            <Onboarding
              projectId={activeProjectId ?? undefined}
              onComplete={() => {
                setIsOnboardingActive(false);
                setOnboardingDismissed(true);
              }}
            />
          </div>
        ) : workspaceView === "self_update" ? (
          <ErrorBoundary>
            <SelfUpdateWorkspace
              selfUpdateProject={selfUpdateProject}
              errorEvents={errorEvents}
              loadingErrors={loadingErrors}
              errorFeedFailure={errorFeedFailure}
              rebuildingApp={rebuildingApp}
              selfUpdateNotice={selfUpdateNotice}
              onRebuildAndRestart={() => triggerAppSelfUpdate("manual")}
              onRefreshErrors={loadErrorEvents}
              onResolveError={handleResolveError}
              onClearAllErrors={handleClearAllErrors}
              onOpenSettings={openSettings}
              onOpenPlanDrawer={(tab) => {
                setPlanDrawerTab(tab ?? "plan");
                openProjectDrawer("plan");
              }}
              onBackToChat={() => {
                if (selfUpdateProjectId) {
                  select(selfUpdateProjectId);
                }
                handleSelectWorkspaceView("chat");
              }}
            />
          </ErrorBoundary>
        ) : workspaceView === "automations" ? (
          <ErrorBoundary>
            <div
              data-testid="automations-brain-workspace"
              className="flex h-full min-h-0 flex-col gap-3 p-4"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
                <div>
                  <h2 className="text-sm font-semibold text-foreground">
                    Automations &amp; Brain
                  </h2>
                  <p className="text-[0.6875rem] text-muted">
                    Workflow pipeline visualizer, persistent `.gladron_brain/Rules.md` guardrails,
                    and project-aware meta-planning chat.
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  {activeProjectId && (
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => openProjectDrawer("brain")}
                    >
                      Open Brain Drawer
                    </Button>
                  )}
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => handleSelectWorkspaceView("chat")}
                  >
                    Back to Chat
                  </Button>
                </div>
              </div>

              <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 lg:grid-cols-12">
                {/* Left column: Workflow Visualizer + Rules Editor + BrainView */}
                <div className="flex min-h-0 flex-col gap-4 overflow-y-auto pr-1 lg:col-span-7">
                  <Card className="p-3">
                    <div className="mb-2 flex items-center justify-between">
                      <span className="text-xs font-semibold uppercase tracking-wider text-muted">
                        Workflow Pipeline Stages
                      </span>
                      <span className="font-mono text-[0.6875rem] text-muted">
                        {activeProject ? `${activeProject.name} · ${runState}` : "No project active"}
                      </span>
                    </div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-5">
                      {WORKFLOW_STAGES.map((st) => {
                        const isCurrent = Boolean(activeProjectId) && st.id === progress.stage;
                        return (
                          <div
                            key={st.id}
                            data-testid={`workflow-stage-${st.id}`}
                            data-active={isCurrent ? "true" : "false"}
                            className={`rounded-lg border p-2 text-left transition-colors ${
                              isCurrent
                                ? activeStageStyle.pill
                                : "border-border/70 bg-background/40 text-muted"
                            }`}
                          >
                            <div className="flex items-center gap-1.5 text-[0.6875rem] font-semibold">
                              <span
                                className={`h-2 w-2 rounded-full ${
                                  isCurrent ? activeStageStyle.dot : "bg-zinc-600"
                                }`}
                              />
                              <span className="truncate">{st.label}</span>
                            </div>
                            <p className="mt-1 text-[0.625rem] leading-snug opacity-80">
                              {st.subtitle}
                            </p>
                          </div>
                        );
                      })}
                    </div>
                  </Card>

                  <Card className="p-3">
                    <div className="mb-2 flex items-center justify-between">
                      <span className="text-xs font-semibold uppercase tracking-wider text-muted">
                        .gladron_brain/Rules.md
                      </span>
                      <span className="text-[0.6875rem] text-muted">{rules.length} active rule(s)</span>
                    </div>

                    <pre
                      data-testid="rules-markdown-viewer"
                      className="max-h-40 overflow-auto rounded-lg border border-border bg-background/70 p-2.5 font-mono text-[0.6875rem] leading-relaxed text-foreground whitespace-pre-wrap"
                    >
                      {rulesFileContent}
                    </pre>

                    {activeProjectId ? (
                      <form onSubmit={(e) => void handleAddRule(e)} className="mt-3 space-y-2">
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                          <input
                            type="text"
                            aria-label="New rule text"
                            placeholder="Add rule (e.g. Always run ruff before commit)..."
                            value={ruleDraftText}
                            onChange={(e) => setRuleDraftText(e.target.value)}
                            className="sm:col-span-2 rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                          />
                          <input
                            type="text"
                            aria-label="Rule scope"
                            placeholder="Scope (global)"
                            value={ruleDraftScope}
                            onChange={(e) => setRuleDraftScope(e.target.value)}
                            className="rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                          />
                        </div>
                        <div className="flex items-center gap-2">
                          <input
                            type="text"
                            aria-label="Rule rationale"
                            placeholder="Optional rationale..."
                            value={ruleDraftReason}
                            onChange={(e) => setRuleDraftReason(e.target.value)}
                            className="min-w-0 flex-1 rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                          />
                          <Button
                            type="submit"
                            variant="primary"
                            size="sm"
                            disabled={!ruleDraftText.trim() || ruleSaving}
                          >
                            {ruleSaving ? "Saving..." : "Add Rule"}
                          </Button>
                        </div>
                        {ruleError && (
                          <p role="alert" className="text-[0.6875rem] text-danger">
                            {ruleError}
                          </p>
                        )}
                      </form>
                    ) : (
                      <p className="mt-2 text-xs text-muted">
                        Select a project in the sidebar to edit project rules.
                      </p>
                    )}
                  </Card>

                  {activeProjectId && (
                    <Card className="p-3">
                      <Suspense fallback={<ViewSkeleton />}>
                        <BrainView projectId={activeProjectId} />
                      </Suspense>
                    </Card>
                  )}
                </div>

                {/* Right column: Project-aware Meta-Planning Chat */}
                <div className="flex min-h-0 flex-col overflow-hidden rounded-xl border border-border bg-card/50 lg:col-span-5">
                  <div className="border-b border-border px-3 py-2 text-xs font-semibold text-foreground">
                    Meta-Planning &amp; Rule Assistant
                  </div>
                  {activeProjectId ? (
                    <ChatWorkspace
                      projectId={activeProjectId}
                      defaultMode="ask"
                      hideRunControls
                      composerPlaceholder="Discuss architecture, automation rules, or brain files for this project..."
                      onOpenSettings={openSettings}
                      onOpenPlanDrawer={(tab) => {
                        setPlanDrawerTab(tab ?? "plan");
                        openProjectDrawer("plan");
                      }}
                      className="min-h-0 flex-1"
                    />
                  ) : (
                    <div className="flex flex-1 items-center justify-center p-6 text-center text-xs text-muted">
                      Select or create a project from the sidebar to chat about its brain rules and
                      workflow automations.
                    </div>
                  )}
                </div>
              </div>
            </div>
          </ErrorBoundary>
        ) : !activeProjectId ? (
          <ProjectHub />
        ) : (
          <ErrorBoundary>
            <div className="flex h-full min-h-0 flex-col">
              {/* Project Header Bar: Breadcrumb + 5-Stage Progress Bar + Drawer Triggers */}
              <header
                data-testid="project-header-bar"
                className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-card/60 px-4 py-2"
              >
                {/* Left: Project title (no / <chat> breadcrumb) */}
                <div
                  data-testid="header-breadcrumb"
                  className="flex min-w-0 items-center gap-1.5 text-xs"
                >
                  <span className="truncate font-semibold text-foreground">
                    {activeProject?.name ?? activeProjectId}
                  </span>
                </div>

                {/* Center: Compact 5-Stage Traffic-Light Progress Bar */}
                <div
                  data-testid="stage-progress-bar"
                  aria-label="Workflow progress"
                  className="flex flex-wrap items-center gap-1"
                >
                  {WORKFLOW_STAGES.map((st, idx) => {
                    const isCurrent = st.id === progress.stage;
                    return (
                      <div key={st.id} className="flex items-center gap-1">
                        <span
                          data-testid={`header-stage-${st.id}`}
                          data-active={isCurrent ? "true" : "false"}
                          className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[0.6875rem] font-medium transition-colors ${
                            isCurrent
                              ? activeStageStyle.pill
                              : "border-transparent text-muted/60"
                          }`}
                        >
                          {isCurrent && (
                            <span
                              aria-hidden="true"
                              className={`h-1.5 w-1.5 rounded-full ${activeStageStyle.dot}`}
                            />
                          )}
                          <span>{st.label}</span>
                        </span>
                        {idx < WORKFLOW_STAGES.length - 1 && (
                          <span aria-hidden="true" className="text-[0.625rem] text-muted/40">
                            →
                          </span>
                        )}
                      </div>
                    );
                  })}
                  <span
                    data-testid="stage-progress-percent"
                    className="ml-1 rounded border border-border bg-background/70 px-1.5 py-0.5 font-mono text-[0.625rem] font-semibold text-foreground"
                  >
                    {progress.percent}%
                  </span>
                </div>

                {/* Right: Plan & Review + Re-Analyze + Slide-Over Drawer Triggers */}
                <nav
                  aria-label="Project inspection drawers"
                  data-testid="header-drawer-triggers"
                  className="flex flex-wrap items-center gap-1"
                >
                  <button
                    type="button"
                    data-testid="reanalyze-project-button"
                    disabled={activeAnalysisStatus === "analyzing"}
                    onClick={() => {
                      if (!activeProjectId) return;
                      void approveAnalysis(activeProjectId, {
                        init_git: false,
                        initial_commit: false,
                      }).catch(() => undefined);
                    }}
                    title="Re-analyze repository, refresh multi-language Code Map & Brain rules"
                    className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-border bg-background/60 px-2 py-1 text-[0.6875rem] font-medium text-muted transition-colors hover:bg-raised hover:text-foreground disabled:cursor-not-allowed disabled:opacity-60 focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  >
                    <span>
                      {activeAnalysisStatus === "analyzing" ? "Preparing…" : "Re-Analyze"}
                    </span>
                  </button>

                  <button
                    type="button"
                    data-testid="drawer-trigger-plan"
                    aria-pressed={activeDrawer === "plan"}
                    onClick={() => handleToggleDrawer("plan")}
                    className={`inline-flex cursor-pointer items-center gap-1.5 rounded-md border px-2.5 py-1 text-[0.6875rem] font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                      activeDrawer === "plan"
                        ? "border-primary/50 bg-primary/15 text-foreground"
                        : "border-border bg-background/60 text-muted hover:bg-raised hover:text-foreground"
                    }`}
                  >
                    <span>Plan &amp; Review</span>
                    {planHasPending && (
                      <span
                        data-testid="plan-pending-dot"
                        title={
                          planHasUrgentAttention
                            ? "Approval or decision required"
                            : "Pending inception or plan confirmation"
                        }
                        className={`h-2 w-2 rounded-full ${
                          planHasUrgentAttention ? "bg-rose-500 animate-pulse" : "bg-amber-400"
                        }`}
                      />
                    )}
                  </button>

                  {(
                    [
                      { id: "pipeline", label: "Pipeline" },
                      { id: "brain", label: "Brain" },
                      { id: "codemap", label: "Code Map" },
                      { id: "radar", label: "Radar" },
                    ] as const
                  ).map((item) => {
                    const isOpen = activeDrawer === item.id;
                    return (
                      <button
                        key={item.id}
                        type="button"
                        data-testid={`drawer-trigger-${item.id}`}
                        aria-pressed={isOpen}
                        onClick={() => handleToggleDrawer(item.id)}
                        className={`cursor-pointer rounded-md border px-2 py-1 text-[0.6875rem] font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary ${
                          isOpen
                            ? "border-primary/50 bg-primary/15 text-foreground"
                            : "border-transparent text-muted hover:bg-raised hover:text-foreground"
                        }`}
                      >
                        {item.label}
                      </button>
                    );
                  })}
                </nav>
              </header>

              {/* Side-by-side Split Body: Live Chat on Left + Docked Inspector Panel on Right */}
              <div
                data-testid="workspace-split-container"
                className="flex min-h-0 flex-1 overflow-hidden"
              >
                <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-visible">
                  <h2 className="sr-only">Chat Screen</h2>
                  <ChatPane
                    projectId={activeProjectId}
                    dockedPlanDrawer
                    onNavigateTab={(tab) => {
                      if (
                        tab === "pipeline" ||
                        tab === "brain" ||
                        tab === "codemap" ||
                        tab === "radar" ||
                        tab === "logs"
                      ) {
                        openProjectDrawer(tab);
                      }
                    }}
                    onOpenSettings={openSettings}
                    planDrawerOpen={activeDrawer === "plan"}
                    planDrawerTab={planDrawerTab}
                    onOpenPlanDrawer={(tab) => {
                      setPlanDrawerTab(tab ?? "plan");
                      openProjectDrawer("plan");
                    }}
                    onClosePlanDrawer={() => setActiveDrawer(null)}
                    onToggleAutopilot={(enabled) => {
                      if (!activeProjectId) {
                        return;
                      }
                      return controlApi
                        .send(activeProjectId, "toggle_auto_pilot", {
                          enabled,
                          confirm: true,
                        })
                        .then(() => undefined);
                    }}
                    className="h-full"
                  />
                </div>

                {activeDrawer !== null && (
                  <aside
                    data-testid={`right-split-panel-${activeDrawer}`}
                    aria-label={
                      activeDrawer === "plan" ? "Plan & Review" : drawerTitleMap[activeDrawer]
                    }
                    className="flex w-[48%] min-w-[340px] max-w-[760px] shrink-0 flex-col overflow-hidden border-l border-border bg-card/45"
                  >
                    <div className="flex shrink-0 items-center justify-between border-b border-border bg-card/80 px-4 py-2.5">
                      <div className="min-w-0">
                        <h2 className="truncate text-xs font-semibold text-foreground">
                          {activeDrawer === "plan"
                            ? "Plan & Review"
                            : drawerTitleMap[activeDrawer]}
                        </h2>
                        {activeProject?.name && (
                          <p className="truncate text-[0.625rem] text-muted">{activeProject.name}</p>
                        )}
                      </div>
                      <button
                        type="button"
                        data-testid="close-right-split-panel"
                        aria-label={`Close ${
                          activeDrawer === "plan" ? "Plan & Review" : drawerTitleMap[activeDrawer]
                        }`}
                        onClick={() => {
                          setActiveDrawer(null);
                          setInspectorModuleId(null);
                        }}
                        className="cursor-pointer rounded-md border border-border px-2 py-1 text-[0.6875rem] text-muted hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                      >
                        Close
                      </button>
                    </div>

                    <div className="min-h-0 flex-1 overflow-y-auto p-4">
                      {activeDrawer === "plan" && (
                        <ErrorBoundary>
                          <PlanReviewPanel
                            projectId={activeProjectId}
                            activeTab={planDrawerTab}
                            onSelectTab={setPlanDrawerTab}
                            onNavigateTab={(tab) => {
                              if (
                                tab === "pipeline" ||
                                tab === "brain" ||
                                tab === "codemap" ||
                                tab === "radar" ||
                                tab === "logs"
                              ) {
                                openProjectDrawer(tab);
                              }
                            }}
                          />
                        </ErrorBoundary>
                      )}

                      {activeDrawer === "pipeline" && (
                        <ErrorBoundary>
                          <div className="space-y-4">
                            <h2 className="sr-only">Pipeline Screen</h2>
                            <Suspense fallback={<ViewSkeleton />}>
                              <PipelineView
                                projectId={activeProjectId}
                                onOpenInspector={(modId) => setInspectorModuleId(modId)}
                              />
                            </Suspense>
                            {inspectorModuleId && (
                              <div className="rounded-lg border border-border bg-background/70 p-4">
                                <div className="mb-2 flex items-center justify-between border-b border-border pb-2">
                                  <h3 className="text-sm font-semibold text-foreground">
                                    Inspector: {inspectorModuleId}
                                  </h3>
                                  <button
                                    type="button"
                                    className="rounded border border-border px-2 py-1 text-xs text-foreground hover:bg-muted-bg"
                                    onClick={() => setInspectorModuleId(null)}
                                  >
                                    Close Inspector
                                  </button>
                                </div>
                                <Suspense fallback={<ViewSkeleton />}>
                                  <Inspector
                                    projectId={activeProjectId}
                                    moduleId={inspectorModuleId}
                                  />
                                </Suspense>
                              </div>
                            )}
                          </div>
                        </ErrorBoundary>
                      )}

                      {activeDrawer === "brain" && (
                        <ErrorBoundary>
                          <div>
                            <h2 className="sr-only">Brain Screen</h2>
                            <Suspense fallback={<ViewSkeleton />}>
                              <BrainView projectId={activeProjectId} />
                            </Suspense>
                          </div>
                        </ErrorBoundary>
                      )}

                      {activeDrawer === "codemap" && (
                        <ErrorBoundary>
                          <div>
                            <h2 className="sr-only">Codemap Screen</h2>
                            <Suspense fallback={<ViewSkeleton />}>
                              <CodeMapView projectId={activeProjectId} />
                            </Suspense>
                          </div>
                        </ErrorBoundary>
                      )}

                      {activeDrawer === "radar" && (
                        <ErrorBoundary>
                          <div>
                            <h2 className="sr-only">Radar Screen</h2>
                            <Suspense fallback={<ViewSkeleton />}>
                              <RadarView projectId={activeProjectId} />
                            </Suspense>
                          </div>
                        </ErrorBoundary>
                      )}

                      {activeDrawer === "logs" && (
                        <ErrorBoundary>
                          <div>
                            <h2 className="sr-only">Logs &amp; Telemetry Screen</h2>
                            <TelemetryDock projectId={activeProjectId} />
                          </div>
                        </ErrorBoundary>
                      )}
                    </div>
                  </aside>
                )}
              </div>
            </div>
          </ErrorBoundary>
        )}
      </Layout>

      {/* Triage Console Modal-like Overlay when halted */}
      {showTriageOverlay && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Triage Console Overlay"
          className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-black/60 p-4 backdrop-blur-xs"
        >
          <div className="max-h-[90vh] w-full max-w-5xl overflow-y-auto rounded-lg border border-border bg-card p-6 shadow-xl">
            <div className="flex justify-end pb-2">
              <button
                type="button"
                onClick={() => setDismissedHaltedState(runState)}
                className="rounded px-2 py-1 text-xs text-muted hover:text-foreground"
                aria-label="Dismiss Triage Console"
              >
                ✕ Dismiss
              </button>
            </div>
            <TriageConsole
              projectId={activeProjectId ?? "default"}
              moduleId={activeRun?.currentModuleId ?? undefined}
              runState={runState}
              onClose={() => setDismissedHaltedState(runState)}
            />
          </div>
        </div>
      )}

      {/* Settings Modal */}
      <ErrorBoundary
        fallback={(error, reset) => (
          <div
            role="dialog"
            aria-modal="true"
            aria-label="Settings error fallback"
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-xs"
          >
            <div
              role="alert"
              data-testid="settings-error-boundary"
              className="w-full max-w-md rounded-lg border border-rose-500/70 bg-[#0d0d12] p-6 text-[#f4f4f6] shadow-2xl"
            >
              <h2 className="text-base font-semibold text-rose-400">Settings failed to render</h2>
              <p className="mt-2 break-words text-xs text-zinc-400">{error.message}</p>
              <div className="mt-4 flex items-center justify-end gap-2">
                <button
                  type="button"
                  onClick={() => {
                    closeSettings();
                    reset();
                  }}
                  className="cursor-pointer rounded border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-xs font-medium text-zinc-200 hover:bg-zinc-800"
                >
                  Close Settings
                </button>
                <button
                  type="button"
                  onClick={reset}
                  className="cursor-pointer rounded bg-rose-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-rose-500"
                >
                  Retry
                </button>
              </div>
            </div>
          </div>
        )}
      >
        <SettingsModal
          key={settingsTab}
          open={settingsOpen}
          onClose={closeSettings}
          projectId={activeProjectId ?? undefined}
          defaultTab={settingsTab}
        />
      </ErrorBoundary>

      {/* New Project Floating Modal */}
      <Modal
        open={newProjectModalOpen}
        title="New Project"
        size="lg"
        onClose={() => setNewProjectModalOpen(false)}
      >
        {newProjectModalOpen && (
          <ProjectHub
            inModal
            onProjectCreated={() => {
              setNewProjectModalOpen(false);
              setWorkspaceView("chat");
              setActiveDrawer(null);
            }}
            onOpenChat={() => {
              setNewProjectModalOpen(false);
              setWorkspaceView("chat");
              setActiveDrawer(null);
            }}
          />
        )}
      </Modal>

      <CommandPalette commands={paletteCommands} />
      <DesktopContextMenu />
    </>
  );
}
