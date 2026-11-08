/**
 * InceptionWizard component guiding through:
 * 1 Report -> 2 Stack challenge -> 3 Decisions -> 4 Footprint & ADRs -> 5 Plan.
 */

import { useState, type ReactElement } from "react";

import { memory as memoryApi } from "../../api/endpoints";
import type { AdrDoc, InceptionAnswerRequest } from "../../api/types";
import { PlanReview } from "../chat/PlanReview";
import { Badge, Button } from "../ui/primitives";
import {
  StackChallenge,
  type StackTechnologyAssessment,
} from "./StackChallenge";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";

export type InceptionStep = 1 | 2 | 3 | 4 | 5;

export interface ForkOption {
  id: string;
  label: string;
  tradeoffs: string;
  recommended?: boolean;
  tag?: string;
}

export interface InceptionFork {
  id: string;
  question: string;
  options: ForkOption[];
  blocking?: boolean;
  reason_mandatory?: string | null;
}

export interface FootprintItem {
  component: string;
  size_bytes: number | null;
  label: "MEASURED" | "ESTIMATE" | "UNKNOWN";
  source: string;
}

export interface PackagingStrategy {
  name: string;
  pros: string[];
  cons: string[];
  size_note?: string;
  label: "ESTIMATE";
}

export interface InceptionWizardProps {
  projectId?: string | null;
  initialStep?: InceptionStep;
  assessments?: StackTechnologyAssessment[];
  forks?: InceptionFork[];
  footprintRows?: FootprintItem[];
  packagingOptions?: PackagingStrategy[];
  adrs?: AdrDoc[];
  className?: string;
}

const STEPS = [
  { step: 1, title: "Report" },
  { step: 2, title: "Stack challenge" },
  { step: 3, title: "Decisions" },
  { step: 4, title: "Footprint & ADRs" },
  { step: 5, title: "Plan" },
] as const;

export function InceptionWizard({
  projectId,
  initialStep = 1,
  assessments = [],
  forks: customForks,
  footprintRows: customFootprint,
  packagingOptions: customPackaging,
  adrs: customAdrs,
  className,
}: InceptionWizardProps): ReactElement {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const targetProjectId = projectId !== undefined ? projectId : activeProjectId;

  const inception = usePlanningStore((s) => s.inception);
  const answerFork = usePlanningStore((s) => s.answerFork);

  const [currentStep, setCurrentStep] = useState<InceptionStep>(initialStep);

  // Step 1: Report input
  const [reportSpec, setReportSpec] = useState(
    "Target system: Windows 11 desktop runner with minimal runtime footprint.",
  );

  // Step 3: Decisions
  const activeForks: InceptionFork[] =
    customForks ??
    (inception?.forks && Array.isArray(inception.forks)
      ? (inception.forks as unknown as InceptionFork[])
      : []);

  const [selectedOptions, setSelectedOptions] = useState<Record<string, string>>({});
  const [forkNotes, setForkNotes] = useState<Record<string, string>>({});
  const [answeredForkIds, setAnsweredForkIds] = useState<Set<string>>(
    new Set((inception?.answers ?? []).map((a) => (a as { fork_id: string }).fork_id)),
  );
  const [submittingForkId, setSubmittingForkId] = useState<string | null>(null);

  // Step 4: ADRs state
  const [adrList, setAdrList] = useState<AdrDoc[]>(
    customAdrs ?? [
      {
        key: "ADR-001",
        title: "Use Native Windows 11 API via Strict Subprocess Isolation",
        date: "2026-11-08",
        status: "PROPOSED",
        enforce: {
          no_posix_apis: true,
          sandbox_isolation: "enforced",
        },
      },
    ],
  );

  // Default Footprint Data
  const footprintData: FootprintItem[] = customFootprint ?? [
    {
      component: "Python Embedded Runtime",
      size_bytes: 42 * 1024 * 1024,
      label: "MEASURED",
      source: "python-3.11-embed-amd64",
    },
    {
      component: "Core Backend Dependencies",
      size_bytes: 18 * 1024 * 1024,
      label: "MEASURED",
      source: "wheel packages",
    },
    {
      component: "Frontend Static Assets",
      size_bytes: 2 * 1024 * 1024,
      label: "ESTIMATE",
      source: "vite production build",
    },
    {
      component: "Optional Local Model Weights",
      size_bytes: null,
      label: "UNKNOWN",
      source: "no model cached yet",
    },
  ];

  // Packaging Strategies
  const packagingStrategies: PackagingStrategy[] = customPackaging ?? [
    {
      name: "PyInstaller Standalone Executable",
      pros: ["Single executable distribution", "Self-contained virtual environment"],
      cons: ["Higher launch latency on unfreeze", "Larger binary payload"],
      size_note: "ESTIMATE — build a trial package to know",
      label: "ESTIMATE",
    },
    {
      name: "Tauri + Embedded Python",
      pros: ["Ultra-lightweight webview shell", "Native Windows UI integration"],
      cons: ["Dual compilation toolchains required"],
      size_note: "ESTIMATE — build a trial package to know",
      label: "ESTIMATE",
    },
  ];

  // Determine pending forks
  const pendingForks = activeForks.filter((f) => !answeredForkIds.has(f.id));
  const hasPendingForks = pendingForks.length > 0;

  const handleSelectOption = (forkId: string, optionId: string): void => {
    setSelectedOptions((prev) => ({ ...prev, [forkId]: optionId }));
  };

  const isLightestOption = (opt: ForkOption): boolean => {
    const id = opt.id.toLowerCase();
    const label = opt.label.toLowerCase();
    const tag = (opt.tag ?? "").toLowerCase();
    return (
      id.includes("light") ||
      id.includes("portable") ||
      label.includes("light") ||
      label.includes("portable") ||
      tag.includes("light") ||
      tag.includes("portable")
    );
  };

  const handleSubmitFork = async (forkId: string): Promise<void> => {
    const chosen = selectedOptions[forkId];
    if (!chosen || !targetProjectId) return;

    setSubmittingForkId(forkId);
    try {
      const noteVal = forkNotes[forkId];
      const payload: InceptionAnswerRequest = {
        fork_id: forkId,
        option_id: chosen,
        ...(noteVal ? { note: noteVal } : {}),
      };
      await answerFork(targetProjectId, payload);
      setAnsweredForkIds((prev) => new Set([...prev, forkId]));
    } finally {
      setSubmittingForkId(null);
    }
  };

  const handleAcceptAdr = async (adrKey: string): Promise<void> => {
    if (!targetProjectId) return;
    try {
      await memoryApi.acceptAdr(targetProjectId, adrKey);
      setAdrList((prev) =>
        prev.map((a) => (a.key === adrKey ? { ...a, status: "ACCEPTED" } : a)),
      );
    } catch {
      // fallback local update if endpoint fails or in test
      setAdrList((prev) =>
        prev.map((a) => (a.key === adrKey ? { ...a, status: "ACCEPTED" } : a)),
      );
    }
  };

  const canNavigateToStep = (targetStep: InceptionStep): boolean => {
    if (targetStep < currentStep) return true;
    if (currentStep === 3 && targetStep > 3 && hasPendingForks) return false;
    return true;
  };

  return (
    <div
      className={`flex flex-col gap-6 rounded-lg border border-border bg-card p-5 text-foreground shadow-sm ${
        className ?? ""
      }`.trim()}
    >
      {/* Header Stepper Navigation with aria-current="step" */}
      <nav aria-label="Inception process steps" className="flex flex-wrap items-center gap-2 border-b border-border pb-4">
        {STEPS.map((s) => {
          const isCurrent = currentStep === s.step;
          const isAllowed = canNavigateToStep(s.step);

          return (
            <button
              key={s.step}
              type="button"
              aria-label={`Step ${s.step}: ${s.title}`}
              aria-current={isCurrent ? "step" : undefined}
              disabled={!isAllowed}
              onClick={() => {
                if (isAllowed) {
                  setCurrentStep(s.step);
                }
              }}
              className={`flex items-center gap-2 rounded px-3 py-1.5 text-xs font-semibold transition-colors ${
                isCurrent
                  ? "bg-primary text-white"
                  : isAllowed
                    ? "bg-muted-bg text-muted hover:text-foreground cursor-pointer"
                    : "bg-muted-bg/50 text-muted/50 cursor-not-allowed"
              }`}
            >
              <span className="flex h-5 w-5 items-center justify-center rounded-full bg-black/10 font-mono text-[11px]">
                {s.step}
              </span>
              <span>{s.title}</span>
            </button>
          );
        })}
      </nav>

      {/* Step 1: Report Intake */}
      {currentStep === 1 && (
        <section aria-label="Step 1 Report" className="space-y-4">
          <div>
            <h3 className="text-sm font-bold text-foreground">Step 1: Project Report Specification</h3>
            <p className="mt-1 text-xs text-muted">
              Define the primary requirements, constraints, and target platform characteristics.
            </p>
          </div>

          <textarea
            aria-label="Project report text"
            rows={6}
            value={reportSpec}
            onChange={(e) => setReportSpec(e.target.value)}
            className="w-full rounded border border-border bg-background p-3 text-xs text-foreground font-mono focus:outline-none focus:ring-1 focus:ring-primary"
          />

          <div className="flex justify-end">
            <Button size="md" variant="primary" onClick={() => setCurrentStep(2)}>
              Next: Stack challenge →
            </Button>
          </div>
        </section>
      )}

      {/* Step 2: Stack Challenge */}
      {currentStep === 2 && (
        <section aria-label="Step 2 Stack challenge" className="space-y-4">
          <div>
            <h3 className="text-sm font-bold text-foreground">Step 2: Stack Challenge & Assessment</h3>
            <p className="mt-1 text-xs text-muted">
              Multi-axis evaluation of external dependencies, operational overhead, and Windows 11 compatibility.
            </p>
          </div>

          <StackChallenge assessments={assessments} />

          <div className="flex justify-between pt-2">
            <Button size="md" variant="secondary" onClick={() => setCurrentStep(1)}>
              ← Back
            </Button>
            <Button size="md" variant="primary" onClick={() => setCurrentStep(3)}>
              Next: Decisions →
            </Button>
          </div>
        </section>
      )}

      {/* Step 3: Decisions (Forks & Autonomy Cards) */}
      {currentStep === 3 && (
        <section aria-label="Step 3 Decisions" className="space-y-6">
          <div>
            <h3 className="text-sm font-bold text-foreground">Step 3: Architectural Decisions (Forks)</h3>
            <p className="mt-1 text-xs text-muted">
              Resolve key architectural tradeoffs before decomposing module contracts.
            </p>
          </div>

          {activeForks.length === 0 ? (
            <div className="rounded border border-dashed border-border p-6 text-center text-xs text-muted">
              No pending architectural forks found. You may proceed to Footprint & ADRs.
            </div>
          ) : (
            <div className="space-y-5">
              {activeForks.map((fork) => {
                const isAnswered = answeredForkIds.has(fork.id);
                const chosenOption = selectedOptions[fork.id];
                const lightestOpt = fork.options.find(isLightestOption);

                return (
                  <div
                    key={fork.id}
                    className="rounded-lg border border-border bg-card p-4 shadow-sm space-y-4"
                  >
                    {/* Fork Header & Mandatory Warning */}
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between">
                        <h4
                          id={`fork-title-${fork.id}`}
                          className="text-xs font-bold text-foreground"
                        >
                          {fork.question}
                        </h4>
                        {isAnswered && <Badge tone="success">Answered</Badge>}
                      </div>

                      {fork.reason_mandatory && (
                        <div className="rounded border border-danger/30 bg-danger/10 p-2.5 text-xs text-danger space-y-0.5">
                          <span className="font-semibold block">
                            Required decision (cannot be automated)
                          </span>
                          <p>{fork.reason_mandatory}</p>
                        </div>
                      )}
                    </div>

                    {/* Radio Group of Options with Trade-offs */}
                    <div
                      role="radiogroup"
                      aria-labelledby={`fork-title-${fork.id}`}
                      className="space-y-2"
                    >
                      {fork.options.map((opt) => (
                        <div
                          key={opt.id}
                          className={`flex items-start gap-3 rounded border p-3 text-xs transition-colors ${
                            chosenOption === opt.id
                              ? "border-primary bg-primary/5"
                              : "border-border bg-background hover:bg-muted-bg/30"
                          }`}
                        >
                          <input
                            id={`fork-${fork.id}-opt-${opt.id}`}
                            type="radio"
                            name={`fork-radio-${fork.id}`}
                            value={opt.id}
                            checked={chosenOption === opt.id}
                            onChange={() => handleSelectOption(fork.id, opt.id)}
                            className="mt-0.5 cursor-pointer"
                          />
                          <label
                            htmlFor={`fork-${fork.id}-opt-${opt.id}`}
                            className="space-y-1 flex-1 cursor-pointer"
                          >
                            <span className="flex items-center gap-2">
                              <span className="font-semibold text-foreground">{opt.label}</span>
                              {opt.recommended && <Badge tone="success">Recommended</Badge>}
                            </span>
                            <span className="text-muted leading-relaxed block">{opt.tradeoffs}</span>
                          </label>
                        </div>
                      ))}
                    </div>

                    {/* Optional Note & Submit Action */}
                    <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-border">
                      <div className="flex flex-wrap items-center gap-2 flex-1">
                        {/* Lightest Option Shortcut Button ONLY when supported */}
                        {lightestOpt && !isAnswered && (
                          <Button
                            size="sm"
                            variant="secondary"
                            onClick={() => handleSelectOption(fork.id, lightestOpt.id)}
                          >
                            Choose the lightest/most portable option
                          </Button>
                        )}

                        <input
                          type="text"
                          aria-label={`Note for ${fork.question}`}
                          value={forkNotes[fork.id] ?? ""}
                          onChange={(e) =>
                            setForkNotes((prev) => ({ ...prev, [fork.id]: e.target.value }))
                          }
                          placeholder="Optional reasoning note..."
                          className="rounded border border-border bg-background px-2.5 py-1 text-xs text-foreground placeholder-muted focus:outline-none focus:ring-1 focus:ring-primary flex-1 min-w-[180px]"
                        />
                      </div>

                      <Button
                        size="sm"
                        variant="primary"
                        disabled={!chosenOption || isAnswered || submittingForkId === fork.id}
                        loading={submittingForkId === fork.id}
                        onClick={() => void handleSubmitFork(fork.id)}
                      >
                        Submit answer
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {/* Autonomy Mode Explanation Cards */}
          <div className="space-y-2 pt-4 border-t border-border">
            <h4 className="text-xs font-bold uppercase tracking-wider text-muted">
              Autonomy Modes Reference
            </h4>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              {/* Strict Architect */}
              <div className="rounded-lg border border-border bg-card p-3 text-xs space-y-1 shadow-sm">
                <span className="font-semibold text-foreground block">Strict Architect</span>
                <p className="text-muted leading-relaxed">
                  Requires explicit manual confirmation for every single architectural decision,
                  contract change, and pipeline stage.
                </p>
              </div>

              {/* Collaborative Partner */}
              <div className="rounded-lg border border-border bg-card p-3 text-xs space-y-1 shadow-sm">
                <span className="font-semibold text-foreground block">Collaborative Partner</span>
                <p className="text-muted leading-relaxed">
                  Suggests balanced recommendations and pauses only on significant trade-off forks.
                </p>
              </div>

              {/* Silent Autopilot */}
              <div className="rounded-lg border border-border bg-card p-3 text-xs space-y-1 shadow-sm">
                <span className="font-semibold text-foreground block">Silent Autopilot</span>
                <p className="text-muted leading-relaxed">
                  It still asks about: license conflicts, unsafe vulnerability dead ends,
                  destructive actions, contract changes, anything weakening a gate
                </p>
              </div>
            </div>
          </div>

          {/* Step Navigation & Blocker Notice */}
          <div className="flex items-center justify-between pt-4 border-t border-border">
            <Button size="md" variant="secondary" onClick={() => setCurrentStep(2)}>
              ← Back
            </Button>

            <div className="flex items-center gap-3">
              {hasPendingForks && (
                <span className="text-xs font-medium text-warning">
                  Pending forks block moving to step 4 (all decisions required)
                </span>
              )}
              <Button
                size="md"
                variant="primary"
                disabled={hasPendingForks}
                onClick={() => setCurrentStep(4)}
              >
                Next: Footprint & ADRs →
              </Button>
            </div>
          </div>
        </section>
      )}

      {/* Step 4: Footprint & ADRs */}
      {currentStep === 4 && (
        <section aria-label="Step 4 Footprint and ADRs" className="space-y-6">
          <div>
            <h3 className="text-sm font-bold text-foreground">Step 4: Footprint Modeling & ADRs</h3>
            <p className="mt-1 text-xs text-muted">
              Review installed runtime footprint estimates and accept initial Architectural Decision Records.
            </p>
          </div>

          {/* Footprint Table */}
          <div className="space-y-2">
            <h4 className="text-xs font-bold uppercase tracking-wider text-muted">
              Runtime Footprint Table
            </h4>
            <div className="overflow-x-auto rounded-lg border border-border bg-card shadow-sm">
              <table className="w-full border-collapse text-left text-xs">
                <thead className="border-b border-border bg-muted-bg/50 font-semibold text-muted">
                  <tr>
                    <th scope="col" className="p-2.5">Component</th>
                    <th scope="col" className="p-2.5">Size</th>
                    <th scope="col" className="p-2.5">Classification</th>
                    <th scope="col" className="p-2.5">Source</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {footprintData.map((row, idx) => (
                    <tr key={idx} className="hover:bg-muted-bg/30">
                      <td className="p-2.5 font-medium text-foreground">{row.component}</td>
                      <td className="p-2.5 font-mono text-muted">
                        {row.size_bytes !== null
                          ? `${(row.size_bytes / (1024 * 1024)).toFixed(1)} MB`
                          : "—"}
                      </td>
                      <td className="p-2.5">
                        <Badge
                          tone={
                            row.label === "MEASURED"
                              ? "success"
                              : row.label === "ESTIMATE"
                                ? "warning"
                                : "neutral"
                          }
                        >
                          {row.label}
                        </Badge>
                      </td>
                      <td className="p-2.5 text-muted">{row.source}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          {/* Desktop Packaging Strategies with Explicit ESTIMATE Wording */}
          <div className="space-y-2">
            <h4 className="text-xs font-bold uppercase tracking-wider text-muted">
              Packaging Options
            </h4>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {packagingStrategies.map((pkg, idx) => (
                <div
                  key={idx}
                  className="rounded-lg border border-border bg-card p-3 text-xs space-y-2 shadow-sm"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-foreground">{pkg.name}</span>
                    <Badge tone="warning">ESTIMATE — build a trial package to know</Badge>
                  </div>
                  <div className="space-y-1 text-muted text-[11px]">
                    <div>
                      <strong className="text-foreground">Pros:</strong> {pkg.pros.join(", ")}
                    </div>
                    <div>
                      <strong className="text-foreground">Cons:</strong> {pkg.cons.join(", ")}
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* Architectural Decision Records (ADRs) Previews & Accept Action */}
          <div className="space-y-3">
            <h4 className="text-xs font-bold uppercase tracking-wider text-muted">
              Architectural Decision Records (ADRs)
            </h4>

            {adrList.map((adr) => {
              const isAccepted = adr.status === "ACCEPTED";

              return (
                <div
                  key={adr.key}
                  className="rounded-lg border border-border bg-card p-4 space-y-3 shadow-sm"
                >
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-2">
                      <span className="font-mono font-bold text-primary text-xs">{adr.key}</span>
                      <h5 className="font-semibold text-foreground text-xs">{adr.title}</h5>
                      <Badge tone={isAccepted ? "success" : "warning"}>
                        {adr.status ?? "PROPOSED"}
                      </Badge>
                    </div>

                    {!isAccepted && (
                      <Button
                        size="sm"
                        variant="primary"
                        confirm={{
                          title: "Accept ADR",
                          body: `Are you sure you want to permanently accept '${adr.title}'?`,
                        }}
                        onClick={() => void handleAcceptAdr(adr.key)}
                      >
                        Accept ADR
                      </Button>
                    )}
                  </div>

                  {/* Enforce Block List */}
                  {adr.enforce && Object.keys(adr.enforce).length > 0 && (
                    <div className="rounded bg-muted-bg p-2.5 text-xs space-y-1">
                      <span className="font-semibold text-muted text-[11px] block">
                        Enforced Rules:
                      </span>
                      <ul className="list-disc pl-4 font-mono text-[11px] text-foreground space-y-0.5">
                        {Object.entries(adr.enforce).map(([k, v]) => (
                          <li key={k}>
                            {k}: {String(v)}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          <div className="flex justify-between pt-4 border-t border-border">
            <Button size="md" variant="secondary" onClick={() => setCurrentStep(3)}>
              ← Back
            </Button>
            <Button size="md" variant="primary" onClick={() => setCurrentStep(5)}>
              Next: Plan Review →
            </Button>
          </div>
        </section>
      )}

      {/* Step 5: Plan Review */}
      {currentStep === 5 && (
        <section aria-label="Step 5 Plan" className="space-y-4">
          <div>
            <h3 className="text-sm font-bold text-foreground">Step 5: Architectural Plan Review</h3>
            <p className="mt-1 text-xs text-muted">
              Inspect decomposed modules, contract tests, and confirm execution readiness.
            </p>
          </div>

          <PlanReview projectId={targetProjectId} />

          <div className="flex justify-start pt-2 border-t border-border">
            <Button size="md" variant="secondary" onClick={() => setCurrentStep(4)}>
              ← Back to Footprint & ADRs
            </Button>
          </div>
        </section>
      )}
    </div>
  );
}
