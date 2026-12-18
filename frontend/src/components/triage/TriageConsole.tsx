/**
 * TriageConsole, AttemptCompare, and OverrideBanner components.
 *
 * Provides diagnostic triage, loop analysis, attempt comparison, and 8 human
 * recovery actions when a module execution halts.
 */

import {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import type { ReactElement } from "react";

import { control as controlApi, projects as projectsApi } from "../../api/endpoints";
import { useRunStore } from "../../store/run";
import { Badge, Button, Card, SafeMarkdown } from "../ui/primitives";
import { Modal } from "../ui/primitives2";

// ============================================================================
// Types
// ============================================================================

export interface AttemptItem {
  id?: string | undefined;
  module_id?: string | undefined;
  number: number;
  ladder_level: number;
  passed?: boolean | null | undefined;
  failure_class?: string | null | undefined;
  failure_fingerprint?: string | null | undefined;
  fingerprint?: string | null | undefined;
  adapter?: string | null | undefined;
  worker_adapter?: string | null | undefined;
  commit_sha?: string | null | undefined;
  top_findings?: string[] | readonly string[] | undefined;
  created_at?: string | undefined;
  finished_at?: string | null | undefined;
}

export interface FingerprintGroupInfo {
  letter: string;
  icon: string;
  isRepeated: boolean;
}

export interface AttemptCompareProps {
  attempts: AttemptItem[];
  loopAnalysis?: string | undefined;
  onCompareDiff?: ((attA: string, attB: string) => void) | undefined;
  className?: string | undefined;
}

export interface TriageConsoleProps {
  projectId: string;
  moduleId?: string | undefined;
  className?: string | undefined;
  onCompareDiff?: ((attA: string, attB: string) => void) | undefined;
  onClose?: (() => void) | undefined;
  humanResumeAttempts?: number | undefined;
  runState?: string | undefined;
  attempts?: AttemptItem[] | undefined;
  haltReportContent?: string | undefined;
}

export interface OverrideBannerProps {
  projectId?: string | undefined;
  active?: boolean | undefined;
  onAcknowledge?: (() => void) | undefined;
  className?: string | undefined;
}

// ============================================================================
// Helper Utilities
// ============================================================================

export function isHaltedState(state: string): boolean {
  return state.startsWith("HALTED") || state === "AWAITING_DECISION";
}

export function extractLoopAnalysis(content: string): string {
  if (!content) return "";
  const match = content.match(/## Loop Analysis\s*\n([\s\S]*?)(?=\n## |$)/i);
  if (match && match[1]) {
    return match[1].trim();
  }
  return "";
}

export function extractInspectCommands(content: string): string[] {
  if (!content) return [];
  const sectionMatch = content.match(/## How to Inspect\s*\n([\s\S]*?)(?=\n## |$)/i);
  const target = sectionMatch && sectionMatch[1] ? sectionMatch[1] : content;
  const codeBlockMatch = target.match(/```(?:bash|sh)?\s*\n([\s\S]*?)\n```/i);
  if (codeBlockMatch && codeBlockMatch[1]) {
    return codeBlockMatch[1]
      .split("\n")
      .map((line) => line.trim())
      .filter((line) => line.length > 0);
  }
  return [];
}

export function assignFingerprintGroups(
  fingerprints: (string | null | undefined)[],
): Map<string, FingerprintGroupInfo> {
  const result = new Map<string, FingerprintGroupInfo>();
  const counts = new Map<string, number>();

  for (const raw of fingerprints) {
    if (!raw) continue;
    const fp = raw.trim();
    if (fp.length === 0 || fp === "none") continue;
    counts.set(fp, (counts.get(fp) ?? 0) + 1);
  }

  let letterIndex = 0;
  for (const raw of fingerprints) {
    if (!raw) continue;
    const fp = raw.trim();
    if (fp.length === 0 || fp === "none") continue;
    if ((counts.get(fp) ?? 0) > 1 && !result.has(fp)) {
      const letter = String.fromCharCode(65 + (letterIndex % 26)); // A, B, C...
      letterIndex++;
      result.set(fp, {
        letter,
        icon: "🔁",
        isRepeated: true,
      });
    }
  }

  return result;
}

// ============================================================================
// AttemptCompare Component
// ============================================================================

export function AttemptCompare({
  attempts,
  loopAnalysis,
  onCompareDiff,
  className,
}: AttemptCompareProps): ReactElement {
  const defaultAttA =
    attempts.length >= 2
      ? (attempts[attempts.length - 2]?.id ??
        String(attempts[attempts.length - 2]?.number ?? ""))
      : (attempts[0]?.id ?? String(attempts[0]?.number ?? ""));
  const defaultAttB =
    attempts.length >= 1
      ? (attempts[attempts.length - 1]?.id ??
        String(attempts[attempts.length - 1]?.number ?? ""))
      : "";

  const [chosenAttA, setChosenAttA] = useState<string | null>(null);
  const [chosenAttB, setChosenAttB] = useState<string | null>(null);

  const selectedAttA = chosenAttA ?? defaultAttA;
  const selectedAttB = chosenAttB ?? defaultAttB;

  const fpGroups = useMemo(() => {
    const rawFps = attempts.map((a) => a.failure_fingerprint ?? a.fingerprint);
    return assignFingerprintGroups(rawFps);
  }, [attempts]);

  return (
    <div className={`space-y-4 ${className ?? ""}`.trim()}>
      {/* Where the model looped summary box */}
      {loopAnalysis ? (
        <div
          data-testid="loop-analysis-box"
          className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-4 text-[var(--color-fg)] shadow-sm"
        >
          <div className="flex items-center gap-2">
            <span aria-hidden="true">🔁</span>
            <h4 className="text-sm font-semibold text-amber-400">
              Where the model looped
            </h4>
          </div>
          <p className="mt-1 whitespace-pre-wrap text-sm text-[var(--color-fg)]">
            {loopAnalysis}
          </p>
        </div>
      ) : null}

      {/* Attempts timeline / table */}
      <div className="overflow-x-auto rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)]">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-[var(--color-border)] bg-[var(--color-surface-hover)]/40 text-[var(--color-fg-muted)]">
            <tr>
              <th scope="col" className="px-3 py-2 font-medium">#</th>
              <th scope="col" className="px-3 py-2 font-medium">Level</th>
              <th scope="col" className="px-3 py-2 font-medium">Adapter</th>
              <th scope="col" className="px-3 py-2 font-medium">Commit</th>
              <th scope="col" className="px-3 py-2 font-medium">Failure Class</th>
              <th scope="col" className="px-3 py-2 font-medium">Fingerprint</th>
              <th scope="col" className="px-3 py-2 font-medium">Top Findings</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--color-border)] text-[var(--color-fg)]">
            {attempts.length === 0 ? (
              <tr>
                <td colSpan={7} className="px-3 py-4 text-center text-[var(--color-fg-muted)]">
                  No attempts recorded for this module.
                </td>
              </tr>
            ) : (
              attempts.map((att) => {
                const fpRaw = (att.failure_fingerprint ?? att.fingerprint ?? "").trim();
                const group = fpRaw ? fpGroups.get(fpRaw) : undefined;
                const shortFp = fpRaw ? fpRaw.slice(0, 8) : "-";
                const commitShort = att.commit_sha ? att.commit_sha.slice(0, 7) : "-";
                const adapterName = att.adapter || att.worker_adapter || "-";
                const failureClass =
                  att.failure_class || (att.passed ? "Passed" : "-");
                const findings =
                  att.top_findings && att.top_findings.length > 0
                    ? Array.isArray(att.top_findings)
                      ? att.top_findings.join("; ")
                      : String(att.top_findings)
                    : "-";

                return (
                  <tr key={`attempt-${att.number}-${att.id ?? ""}`} className="hover:bg-[var(--color-surface-hover)]/20">
                    <td className="px-3 py-2 font-semibold">#{att.number}</td>
                    <td className="px-3 py-2">
                      <Badge tone="neutral">L{att.ladder_level}</Badge>
                    </td>
                    <td className="px-3 py-2 font-mono text-[var(--color-fg-muted)]">
                      {adapterName}
                    </td>
                    <td className="px-3 py-2 font-mono">
                      {commitShort !== "-" ? (
                        <code>{commitShort}</code>
                      ) : (
                        <span className="text-[var(--color-fg-muted)]">-</span>
                      )}
                    </td>
                    <td className="px-3 py-2">
                      {failureClass !== "-" ? (
                        <span className={att.passed ? "text-emerald-400 font-medium" : "text-red-400"}>
                          {failureClass}
                        </span>
                      ) : (
                        <span className="text-[var(--color-fg-muted)]">-</span>
                      )}
                    </td>
                    <td className="px-3 py-2 font-mono">
                      {group ? (
                        <span
                          className="inline-flex items-center gap-1.5"
                          title={`Repeated failure pattern [${group.letter}]`}
                        >
                          <span aria-hidden="true">{group.icon}</span>
                          <span className="font-bold text-amber-400">
                            [{group.letter}]
                          </span>
                          <code>{shortFp}</code>
                        </span>
                      ) : fpRaw && fpRaw !== "none" ? (
                        <code>{shortFp}</code>
                      ) : (
                        <span className="text-[var(--color-fg-muted)]">-</span>
                      )}
                    </td>
                    <td className="max-w-xs truncate px-3 py-2 text-[var(--color-fg-muted)]" title={findings}>
                      {findings}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {/* Attempt diff compare pickers */}
      {attempts.length > 0 && (
        <div className="flex flex-wrap items-center gap-3 rounded-md border border-[var(--color-border)] bg-[var(--color-surface)]/50 p-3">
          <span className="text-xs font-semibold text-[var(--color-fg)]">
            Compare attempts:
          </span>
          <div className="flex items-center gap-1.5">
            <label
              htmlFor="compare-attempt-a"
              className="text-xs text-[var(--color-fg-muted)]"
            >
              Attempt A:
            </label>
            <select
              id="compare-attempt-a"
              aria-label="Select first attempt to compare"
              value={selectedAttA}
              onChange={(e) => setChosenAttA(e.target.value)}
              className="rounded border border-[var(--color-border)] bg-[var(--color-surface)] px-2 py-1 text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
            >
              {attempts.map((att) => {
                const val = att.id || String(att.number);
                return (
                  <option key={`opt-a-${val}`} value={val}>
                    Attempt #{att.number} (L{att.ladder_level})
                  </option>
                );
              })}
            </select>
          </div>

          <div className="flex items-center gap-1.5">
            <label
              htmlFor="compare-attempt-b"
              className="text-xs text-[var(--color-fg-muted)]"
            >
              Attempt B:
            </label>
            <select
              id="compare-attempt-b"
              aria-label="Select second attempt to compare"
              value={selectedAttB}
              onChange={(e) => setChosenAttB(e.target.value)}
              className="rounded border border-[var(--color-border)] bg-[var(--color-surface)] px-2 py-1 text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
            >
              {attempts.map((att) => {
                const val = att.id || String(att.number);
                return (
                  <option key={`opt-b-${val}`} value={val}>
                    Attempt #{att.number} (L{att.ladder_level})
                  </option>
                );
              })}
            </select>
          </div>

          <Button
            size="sm"
            variant="secondary"
            onClick={() => {
              onCompareDiff?.(selectedAttA, selectedAttB);
            }}
            disabled={!selectedAttA || !selectedAttB}
          >
            Compare diffs
          </Button>
        </div>
      )}
    </div>
  );
}

// ============================================================================
// OverrideBanner Component
// ============================================================================

export function OverrideBanner({
  projectId,
  active,
  onAcknowledge,
  className,
}: OverrideBannerProps): ReactElement | null {
  const [acknowledged, setAcknowledged] = useState(false);
  const [loading, setLoading] = useState(false);

  const snapshot = useRunStore((s) =>
    projectId ? s.byProject[projectId] : null,
  );

  const isOverrideActive =
    !acknowledged &&
    (active ??
      Boolean(
        (snapshot as { settings_json?: { override_unacknowledged?: boolean } })
          ?.settings_json?.override_unacknowledged ||
          (snapshot as { override_unacknowledged?: boolean })
            ?.override_unacknowledged ||
          (snapshot as { manual_override?: boolean })?.manual_override ||
          snapshot?.pause?.reason === "manual_override" ||
          (snapshot?.pause as { override_unacknowledged?: boolean })
            ?.override_unacknowledged,
      ));

  if (!isOverrideActive) return null;

  const handleAcknowledge = async (): Promise<void> => {
    if (!projectId) return;
    setLoading(true);
    try {
      await controlApi.send(projectId, "acknowledge_override");
      setAcknowledged(true);
      onAcknowledge?.();
    } catch {
      // In case of error, leave banner visible
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      role="alert"
      className={`flex items-center justify-between border-b border-amber-500 bg-amber-500/20 px-4 py-2.5 text-sm font-medium text-amber-200 ${className ?? ""}`.trim()}
    >
      <div className="flex items-center gap-2">
        <span aria-hidden="true">⚠️</span>
        <span>Manual override active</span>
      </div>
      <Button
        size="sm"
        variant="secondary"
        onClick={() => {
          void handleAcknowledge();
        }}
        disabled={loading}
        loading={loading}
      >
        Acknowledge
      </Button>
    </div>
  );
}

// ============================================================================
// TriageConsole Component
// ============================================================================

export function TriageConsole({
  projectId,
  moduleId,
  className,
  onCompareDiff,
  onClose,
  humanResumeAttempts,
  runState,
  attempts: initialAttempts,
  haltReportContent,
}: TriageConsoleProps): ReactElement | null {
  const whisperId = useId();
  const timeMachineLevelId = useId();
  const retryLevelId = useId();
  const skipReasonId = useId();
  const forcePassReasonId = useId();
  const forcePassConfirmOrderId = useId();

  // Store subscription
  const runSnapshot = useRunStore((s) => s.byProject[projectId]);
  const currentRunState = runState ?? runSnapshot?.runState ?? "IDLE";

  // Check state transition to auto-close when run leaves HALTED
  const prevRunStateRef = useRef(currentRunState);
  useEffect(() => {
    if (
      isHaltedState(prevRunStateRef.current) &&
      !isHaltedState(currentRunState)
    ) {
      onClose?.();
    }
    prevRunStateRef.current = currentRunState;
  }, [currentRunState, onClose]);

  // Halt report loading
  const [fetchedReport, setFetchedReport] = useState<string>("");
  const reportContent =
    haltReportContent !== undefined ? haltReportContent : fetchedReport;
  const [loadingReport, setLoadingReport] = useState<boolean>(
    haltReportContent === undefined,
  );
  const [reportError, setReportError] = useState<string | null>(null);

  useEffect(() => {
    if (
      haltReportContent !== undefined ||
      !projectId ||
      !isHaltedState(currentRunState)
    ) {
      return;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      setLoadingReport(true);
      setReportError(null);
      projectsApi
        .haltReport(projectId)
        .then((res) => {
          if (!cancelled) {
            setFetchedReport(res.content ?? "");
            setLoadingReport(false);
          }
        })
        .catch((err) => {
          if (!cancelled) {
            setReportError(
              err instanceof Error ? err.message : "Failed to load halt report",
            );
            setLoadingReport(false);
          }
        });
    }, 0);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [projectId, haltReportContent, currentRunState]);

  // Module identification
  const activeModuleId = moduleId ?? runSnapshot?.currentModuleId ?? undefined;
  const activeModule = runSnapshot?.modules.find(
    (m) => m.id === activeModuleId,
  );
  const moduleOrder = activeModule?.order_index ?? 1;
  const moduleTitle = activeModule?.title ?? activeModuleId ?? `Module ${moduleOrder}`;

  // Attempts
  const attemptsList: AttemptItem[] = useMemo(() => {
    if (initialAttempts) return initialAttempts;
    if (!activeModuleId || !runSnapshot) return [];
    const list = runSnapshot.attempts[activeModuleId];
    return list ?? [];
  }, [initialAttempts, activeModuleId, runSnapshot]);

  // Parsed sections from halt report
  const loopAnalysis = useMemo(
    () => extractLoopAnalysis(reportContent),
    [reportContent],
  );
  const inspectCommands = useMemo(() => {
    const extracted = extractInspectCommands(reportContent);
    if (extracted.length > 0) return extracted;
    return [
      `git checkout gladron/mod-${moduleOrder}`,
      "pytest -q",
      "git status",
    ];
  }, [reportContent, moduleOrder]);

  // Action state
  const [inFlight, setInFlight] = useState(false);
  const [actionMessage, setActionMessage] = useState<{
    ok: boolean;
    text: string;
  } | null>(null);

  // Card 1: Whisper
  const [whisperText, setWhisperText] = useState("");

  // Card 2: Time Machine
  const [timeMachineLevel, setTimeMachineLevel] = useState(4);
  const [editedSpecText, setEditedSpecText] = useState("");

  // Card 3: Fix by hand
  const [copiedCommands, setCopiedCommands] = useState(false);

  // Card 4: Retry from level
  const [retryLevel, setRetryLevel] = useState(2);

  // Card 5: Edit module
  const [isEditModalOpen, setIsEditModalOpen] = useState(false);
  const [editPatchText, setEditPatchText] = useState("");

  // Card 6: Skip module
  const [skipReason, setSkipReason] = useState("");

  // Card 7: Force pass
  const [forcePassReason, setForcePassReason] = useState("");
  const [confirmOrderInput, setConfirmOrderInput] = useState("");

  // Confirmation modal state
  const [confirmModal, setConfirmModal] = useState<{
    title: string;
    body: string;
    confirmLabel?: string;
    variant?: "primary" | "danger";
    onConfirm: () => void;
  } | null>(null);

  // If run state is not halted and not awaiting decision, do not render
  if (!isHaltedState(currentRunState)) {
    return null;
  }

  // Dispatch runner helper
  const runCommand = async (
    command: string,
    body?: Record<string, unknown>,
  ): Promise<void> => {
    if (!projectId) return;
    setInFlight(true);
    setActionMessage(null);
    try {
      const res = await controlApi.send(projectId, command, body);
      setActionMessage({
        ok: res.ok,
        text: res.message || `Command '${command}' succeeded.`,
      });
    } catch (err) {
      setActionMessage({
        ok: false,
        text:
          err instanceof Error
            ? err.message
            : `Failed to execute command '${command}'.`,
      });
    } finally {
      setInFlight(false);
    }
  };

  // Card 1: Whisper Submit
  const handleWhisper = async (): Promise<void> => {
    if (!whisperText.trim()) return;
    await runCommand("whisper", { text: whisperText.trim() });
    setWhisperText("");
  };

  // Card 2: Time Machine Submit with confirm
  const handleTimeMachineClick = (): void => {
    setConfirmModal({
      title: "Roll back to checkpoint?",
      body: `The branch will be reset to gladron/pre-mod-${moduleOrder}. All changes on the module branch will be reset to this checkpoint.`,
      confirmLabel: "Roll back branch",
      variant: "danger",
      onConfirm: () => {
        let parsedSpec: Record<string, unknown> | undefined;
        if (editedSpecText.trim()) {
          try {
            parsedSpec = JSON.parse(editedSpecText) as Record<string, unknown>;
          } catch {
            parsedSpec = { criteria: editedSpecText.trim() };
          }
        }
        void runCommand("time_machine", {
          level: timeMachineLevel,
          edited_spec: parsedSpec,
        });
      },
    });
  };

  // Card 3: Fix by hand
  const handleCopyCommands = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(inspectCommands.join("\n"));
      setCopiedCommands(true);
      setTimeout(() => setCopiedCommands(false), 2000);
    } catch {
      // Ignore clipboard write failure
    }
  };

  const handleManualFixContinue = async (): Promise<void> => {
    await runCommand("manual_fix_continue");
  };

  // Card 4: Retry from level
  const handleRetryFromLevel = async (): Promise<void> => {
    await runCommand("retry_from_level", { level: retryLevel });
  };

  // Card 5: Edit module
  const handleEditModuleSubmit = async (): Promise<void> => {
    let patchObj: Record<string, unknown> = {};
    if (editPatchText.trim()) {
      try {
        patchObj = JSON.parse(editPatchText) as Record<string, unknown>;
      } catch {
        patchObj = { patch: editPatchText.trim() };
      }
    }
    setIsEditModalOpen(false);
    await runCommand("edit_module_and_retry", { patch: patchObj });
  };

  // Card 6: Skip module with confirm
  const handleSkipModuleClick = (): void => {
    if (skipReason.trim().length < 10) return;
    setConfirmModal({
      title: `Skip module ${moduleOrder}?`,
      body: `Are you sure you want to skip module ${moduleOrder}? This action will record the module as SKIPPED and proceed with the remaining plan.\n\nReason: "${skipReason.trim()}"`,
      confirmLabel: "Confirm skip",
      variant: "danger",
      onConfirm: () => {
        void runCommand("skip_module", { reason: skipReason.trim() });
      },
    });
  };

  // Card 7: Force pass submit
  const handleForcePassSubmit = async (): Promise<void> => {
    if (
      forcePassReason.trim().length < 20 ||
      confirmOrderInput.trim() !== String(moduleOrder)
    ) {
      return;
    }
    await runCommand("force_pass", { reason: forcePassReason.trim() });
  };

  // Card 8: Abort run with confirm
  const handleAbortClick = (): void => {
    setConfirmModal({
      title: "Emergency Stop / Abort Run?",
      body: "Are you sure you want to abort the current run? This immediately terminates all background processes, workers, and verifications.",
      confirmLabel: "Abort run",
      variant: "danger",
      onConfirm: () => {
        void runCommand("abort");
      },
    });
  };

  const whisperHelperText =
    humanResumeAttempts !== undefined
      ? `Gives the worker one sentence of guidance and ${humanResumeAttempts} more attempts`
      : "Gives the worker one sentence of guidance and 3 more attempts";

  return (
    <div
      role="region"
      aria-label="Triage Console"
      className={`space-y-6 rounded-xl border border-[var(--color-border)] bg-[var(--color-bg)] p-6 shadow-xl ${className ?? ""}`.trim()}
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[var(--color-border)] pb-4">
        <div>
          <div className="flex items-center gap-2">
            <Badge
              tone={
                currentRunState.startsWith("HALTED") ? "danger" : "warning"
              }
            >
              {currentRunState.replace(/_/g, " ")}
            </Badge>
            <h2 className="text-xl font-bold text-[var(--color-fg)]">
              Triage Console: Module {moduleOrder} — {moduleTitle}
            </h2>
          </div>
          <p className="mt-1 text-xs text-[var(--color-fg-muted)]">
            Module execution stopped. Review diagnostics below and select a recovery action.
          </p>
        </div>

        {onClose && (
          <Button
            size="sm"
            variant="ghost"
            onClick={onClose}
            aria-label="Close triage console"
          >
            ✕
          </Button>
        )}
      </div>

      {/* Action feedback alert banner */}
      {actionMessage && (
        <div
          role="alert"
          className={`flex items-center justify-between rounded-lg border p-4 text-sm ${
            actionMessage.ok
              ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
              : "border-red-500/40 bg-red-500/10 text-red-300"
          }`}
        >
          <span>{actionMessage.text}</span>
          <button
            type="button"
            onClick={() => setActionMessage(null)}
            className="text-xs hover:underline"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* Halt Report view */}
      <Card title="Halt Report" className="max-h-96 overflow-y-auto">
        {loadingReport ? (
          <div className="py-6 text-center text-sm text-[var(--color-fg-muted)]">
            Loading diagnostic halt report...
          </div>
        ) : reportError ? (
          <div className="py-4 text-sm text-[var(--color-fg-muted)]">
            No diagnostic halt report available ({reportError}).
          </div>
        ) : reportContent ? (
          <SafeMarkdown source={reportContent} />
        ) : (
          <div className="py-4 text-sm text-[var(--color-fg-muted)]">
            Halt report content is empty.
          </div>
        )}
      </Card>

      {/* Attempt Compare timeline and picker */}
      <Card title="Attempt Diagnostics & Comparison">
        <AttemptCompare
          attempts={attemptsList}
          loopAnalysis={loopAnalysis}
          onCompareDiff={onCompareDiff}
        />
      </Card>

      {/* 8 Action Cards Grid */}
      <div className="space-y-4">
        <h3 className="text-base font-semibold text-[var(--color-fg)]">
          Recovery Actions
        </h3>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {/* Card 1: Whisper */}
          <Card title="1. Whisper">
            <div className="space-y-2">
              <label
                htmlFor={whisperId}
                className="block text-xs font-medium text-[var(--color-fg-muted)]"
              >
                Send guidance hint to worker:
              </label>
              <textarea
                id={whisperId}
                aria-label="Whisper hint"
                value={whisperText}
                onChange={(e) => setWhisperText(e.target.value)}
                maxLength={500}
                rows={2}
                disabled={inFlight}
                placeholder="One-sentence guidance for worker..."
                className="w-full rounded border border-[var(--color-border)] bg-[var(--color-surface)] p-2 text-xs text-[var(--color-fg)] placeholder:text-[var(--color-fg-muted)] focus:outline-none focus:border-[var(--color-accent)]"
              />
              <div className="flex items-center justify-between text-xs text-[var(--color-fg-muted)]">
                <span className="text-[0.6875rem]">{whisperHelperText}</span>
                <span aria-live="polite">{whisperText.length}/500</span>
              </div>
              <Button
                size="sm"
                variant="primary"
                onClick={() => {
                  void handleWhisper();
                }}
                disabled={inFlight || !whisperText.trim()}
                loading={inFlight}
              >
                Send hint and retry
              </Button>
            </div>
          </Card>

          {/* Card 2: Time Machine */}
          <Card title="2. Time Machine">
            <div className="space-y-2">
              <p className="text-xs text-[var(--color-fg-muted)]">
                Roll back to checkpoint and restart:
              </p>
              <div className="flex items-center gap-2">
                <label
                  htmlFor={timeMachineLevelId}
                  className="text-xs text-[var(--color-fg-muted)]"
                >
                  Ladder Level:
                </label>
                <select
                  id={timeMachineLevelId}
                  aria-label="Ladder level"
                  value={timeMachineLevel}
                  onChange={(e) => setTimeMachineLevel(Number(e.target.value))}
                  disabled={inFlight}
                  className="rounded border border-[var(--color-border)] bg-[var(--color-surface)] px-2 py-1 text-xs text-[var(--color-fg)]"
                >
                  <option value={2}>Level 2 (Fast test)</option>
                  <option value={3}>Level 3 (Targeted suite)</option>
                  <option value={4}>Level 4 (Full gate suite)</option>
                  <option value={5}>Level 5 (Exhaustive & mutation)</option>
                </select>
              </div>
              <textarea
                aria-label="Edited criteria"
                value={editedSpecText}
                onChange={(e) => setEditedSpecText(e.target.value)}
                disabled={inFlight}
                rows={2}
                placeholder="Optional edited acceptance criteria..."
                className="w-full rounded border border-[var(--color-border)] bg-[var(--color-surface)] p-2 text-xs text-[var(--color-fg)] placeholder:text-[var(--color-fg-muted)] focus:outline-none focus:border-[var(--color-accent)]"
              />
              <Button
                size="sm"
                variant="secondary"
                onClick={handleTimeMachineClick}
                disabled={inFlight}
                loading={inFlight}
              >
                Roll back to checkpoint and restart
              </Button>
            </div>
          </Card>

          {/* Card 3: Fix by Hand and Continue */}
          <Card title="3. Fix by Hand and Continue">
            <div className="space-y-2">
              <p className="text-xs text-[var(--color-fg-muted)]">
                Gladron will still run all gates on your commit.
              </p>
              <div className="relative rounded border border-[var(--color-border)] bg-[var(--color-bg)] p-2">
                <pre className="overflow-x-auto font-mono text-[0.6875rem] text-[var(--color-fg)]">
                  <code>{inspectCommands.join("\n")}</code>
                </pre>
                <button
                  type="button"
                  onClick={() => {
                    void handleCopyCommands();
                  }}
                  className="absolute right-2 top-2 rounded bg-[var(--color-surface)] px-2 py-0.5 text-[0.625rem] font-medium text-[var(--color-fg)] shadow hover:bg-[var(--color-surface-hover)]"
                >
                  {copiedCommands ? "Copied!" : "Copy commands"}
                </button>
              </div>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  void handleManualFixContinue();
                }}
                disabled={inFlight}
                loading={inFlight}
              >
                I committed a fix — verify it
              </Button>
            </div>
          </Card>

          {/* Card 4: Retry from Level */}
          <Card title="4. Retry from Level">
            <div className="space-y-2">
              <p className="text-xs text-[var(--color-fg-muted)]">
                Reset attempt counters and restart verification from level:
              </p>
              <div className="flex items-center gap-2">
                <label
                  htmlFor={retryLevelId}
                  className="text-xs text-[var(--color-fg-muted)]"
                >
                  Start level:
                </label>
                <select
                  id={retryLevelId}
                  aria-label="Retry ladder level"
                  value={retryLevel}
                  onChange={(e) => setRetryLevel(Number(e.target.value))}
                  disabled={inFlight}
                  className="rounded border border-[var(--color-border)] bg-[var(--color-surface)] px-2 py-1 text-xs text-[var(--color-fg)]"
                >
                  <option value={2}>Level 2</option>
                  <option value={3}>Level 3</option>
                  <option value={4}>Level 4</option>
                  <option value={5}>Level 5</option>
                </select>
              </div>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  void handleRetryFromLevel();
                }}
                disabled={inFlight}
                loading={inFlight}
              >
                Retry from level
              </Button>
            </div>
          </Card>

          {/* Card 5: Edit Module and Retry */}
          <Card title="5. Edit Module and Retry">
            <div className="space-y-2">
              <p className="text-xs text-[var(--color-fg-muted)]">
                Modify acceptance criteria or requirements in a minimal editor:
              </p>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => setIsEditModalOpen(true)}
                disabled={inFlight}
              >
                Edit module and retry
              </Button>
            </div>
          </Card>

          {/* Card 6: Skip Module */}
          <Card title="6. Skip Module">
            <div className="space-y-2">
              <label
                htmlFor={skipReasonId}
                className="block text-xs font-medium text-[var(--color-fg-muted)]"
              >
                Reason for skipping (min 10 characters):
              </label>
              <textarea
                id={skipReasonId}
                aria-label="Skip module reason"
                value={skipReason}
                onChange={(e) => setSkipReason(e.target.value)}
                rows={2}
                disabled={inFlight}
                placeholder="Explain why this module should be skipped..."
                className="w-full rounded border border-[var(--color-border)] bg-[var(--color-surface)] p-2 text-xs text-[var(--color-fg)] placeholder:text-[var(--color-fg-muted)] focus:outline-none focus:border-[var(--color-accent)]"
              />
              {skipReason.trim().length > 0 && skipReason.trim().length < 10 && (
                <p className="text-[0.6875rem] text-amber-400">
                  Reason must be at least 10 characters ({skipReason.trim().length}/10).
                </p>
              )}
              <Button
                size="sm"
                variant="danger"
                onClick={handleSkipModuleClick}
                disabled={inFlight || skipReason.trim().length < 10}
                loading={inFlight}
              >
                Skip module
              </Button>
            </div>
          </Card>
        </div>

        {/* Card 7: Force Pass (Danger Zone) */}
        <details className="group rounded-lg border border-red-500/40 bg-red-500/5 p-4 text-[var(--color-fg)]">
          <summary className="cursor-pointer select-none font-semibold text-red-400 hover:text-red-300">
            Danger zone: Force pass module
          </summary>
          <div className="mt-3 space-y-3 pt-2">
            <p className="text-xs text-[var(--color-fg-muted)]">
              This marks the module as passed WITHOUT passing the gates. It is recorded in the audit log, flagged in the UI and disables auto-pilot until you acknowledge it.
            </p>

            <div>
              <label
                htmlFor={forcePassReasonId}
                className="block text-xs font-medium text-[var(--color-fg-muted)]"
              >
                Justification reason (min 20 characters):
              </label>
              <textarea
                id={forcePassReasonId}
                aria-label="Force pass reason"
                value={forcePassReason}
                onChange={(e) => setForcePassReason(e.target.value)}
                rows={2}
                disabled={inFlight}
                placeholder="State why this module must be force-passed..."
                className="mt-1 w-full rounded border border-[var(--color-border)] bg-[var(--color-surface)] p-2 text-xs text-[var(--color-fg)] placeholder:text-[var(--color-fg-muted)] focus:outline-none focus:border-[var(--color-accent)]"
              />
              {forcePassReason.trim().length > 0 &&
                forcePassReason.trim().length < 20 && (
                  <p className="text-[0.6875rem] text-amber-400">
                    Reason must be at least 20 characters ({forcePassReason.trim().length}/20).
                  </p>
                )}
            </div>

            <div>
              <label
                htmlFor={forcePassConfirmOrderId}
                className="block text-xs font-medium text-[var(--color-fg-muted)]"
              >
                Type module number <span className="font-bold text-red-400">{moduleOrder}</span> to confirm:
              </label>
              <input
                id={forcePassConfirmOrderId}
                type="text"
                aria-label="Confirm module number"
                value={confirmOrderInput}
                onChange={(e) => setConfirmOrderInput(e.target.value)}
                disabled={inFlight}
                placeholder={String(moduleOrder)}
                className="mt-1 w-32 rounded border border-[var(--color-border)] bg-[var(--color-surface)] px-2 py-1 text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
              />
            </div>

            <Button
              size="sm"
              variant="danger"
              onClick={() => {
                void handleForcePassSubmit();
              }}
              disabled={
                inFlight ||
                forcePassReason.trim().length < 20 ||
                confirmOrderInput.trim() !== String(moduleOrder)
              }
              loading={inFlight}
            >
              Force pass module
            </Button>
          </div>
        </details>

        {/* Card 8: Abort Run */}
        <div className="flex items-center justify-between rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-4">
          <div>
            <h4 className="text-sm font-semibold text-[var(--color-fg)]">
              8. Emergency Stop / Abort Run
            </h4>
            <p className="text-xs text-[var(--color-fg-muted)]">
              Terminate all execution, workers, and verifications immediately.
            </p>
          </div>
          <Button
            size="sm"
            variant="danger"
            onClick={handleAbortClick}
            disabled={inFlight}
            loading={inFlight}
          >
            Abort
          </Button>
        </div>
      </div>

      {/* Edit Module Modal */}
      <Modal
        open={isEditModalOpen}
        title="Edit Module and Retry"
        onClose={() => setIsEditModalOpen(false)}
        footer={
          <>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setIsEditModalOpen(false)}
            >
              Cancel
            </Button>
            <Button
              variant="primary"
              size="sm"
              onClick={() => {
                void handleEditModuleSubmit();
              }}
              disabled={inFlight}
            >
              Save and retry
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <p className="text-xs text-[var(--color-fg-muted)]">
            Edit criteria or patch specification for module {moduleOrder}:
          </p>
          <textarea
            aria-label="Module patch criteria"
            value={editPatchText}
            onChange={(e) => setEditPatchText(e.target.value)}
            rows={6}
            disabled={inFlight}
            placeholder='{"acceptance_criteria": ["criterion 1", "criterion 2"]}'
            className="w-full rounded border border-[var(--color-border)] bg-[var(--color-bg)] p-2 font-mono text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
          />
        </div>
      </Modal>

      {/* Confirmation Modal */}
      <Modal
        open={Boolean(confirmModal)}
        title={confirmModal?.title ?? "Confirm Action"}
        onClose={() => setConfirmModal(null)}
        footer={
          <>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setConfirmModal(null)}
            >
              Cancel
            </Button>
            <Button
              variant={confirmModal?.variant ?? "primary"}
              size="sm"
              onClick={() => {
                const action = confirmModal?.onConfirm;
                setConfirmModal(null);
                if (action) {
                  action();
                }
              }}
            >
              {confirmModal?.confirmLabel ?? "Confirm"}
            </Button>
          </>
        }
      >
        <p className="whitespace-pre-wrap text-sm text-[var(--color-fg-muted)]">
          {confirmModal?.body}
        </p>
      </Modal>
    </div>
  );
}
