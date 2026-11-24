/**
 * PlanReview component displaying proposed plan problems, modules, inline criteria editor,
 * contract tests drawer, and confirmation-guarded plan approval.
 */

import { useState, type ReactElement } from "react";

import { planning as planningApi } from "../../api/endpoints";
import type {
  ContractTestsResponse,
  ModulePatchRequest,
  PlanModuleSummary,
  PlanProblemModel,
} from "../../api/types";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { Badge, Button } from "../ui/primitives";

export interface PlanReviewProps {
  projectId?: string | null;
  className?: string;
}

const FIXED_RISK_TAGS = [
  "security",
  "breaking_change",
  "performance",
  "external_api",
  "db_migration",
] as const;

interface LocalModuleDraft {
  title: string;
  description: string;
  acceptance_criteria: string[];
  allowed_paths: string[];
  allowed_dependencies: string[];
  risk_tags: string[];
}

export function PlanReview({ projectId, className }: PlanReviewProps): ReactElement {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const targetProjectId = projectId !== undefined ? projectId : activeProjectId;

  const plan = usePlanningStore((s) => s.plan);
  const draftModules = usePlanningStore((s) => s.draftModules);
  const editModule = usePlanningStore((s) => s.editModule);
  const approvePlan = usePlanningStore((s) => s.approvePlan);

  const [activeEditingId, setActiveEditingId] = useState<string | null>(null);
  const [activeDraft, setActiveDraft] = useState<LocalModuleDraft | null>(null);
  const [validationError, setValidationError] = useState<string | null>(null);

  // Contract tests drawer state: maps moduleId to loaded response
  const [openContractDrawerId, setOpenContractDrawerId] = useState<string | null>(null);
  const [contractTestsData, setContractTestsData] = useState<Record<string, ContractTestsResponse>>({});
  const [loadingContracts, setLoadingContracts] = useState<boolean>(false);

  // New path and dependency inputs for active editor
  const [newPathInput, setNewPathInput] = useState("");
  const [newDepInput, setNewDepInput] = useState("");

  const modules = plan?.modules ?? [];
  const problems = plan?.problems ?? [];
  const isApproved = plan?.state === "APPROVED";

  // Error-level problems block approval
  const errorProblems = problems.filter((p: PlanProblemModel) => {
    const code = p.code.toLowerCase();
    return code.includes("err") || code.includes("fail") || (!code.includes("warn") && !code.includes("info"));
  });

  const hasUnsavedDraft = activeEditingId !== null || Object.keys(draftModules).length > 0;
  const canApprove = !isApproved && errorProblems.length === 0 && !hasUnsavedDraft && modules.length > 0;

  const handleStartEdit = (mod: PlanModuleSummary): void => {
    setActiveEditingId(mod.id);
    setActiveDraft({
      title: mod.title,
      description: mod.description,
      acceptance_criteria: [...(mod.acceptance_criteria ?? [])],
      allowed_paths: [...(mod.allowed_paths ?? [])],
      allowed_dependencies: [...(mod.allowed_dependencies ?? [])],
      risk_tags: [...(mod.risk_tags ?? [])],
    });
    setValidationError(null);
  };

  const handleCancelEdit = (): void => {
    setActiveEditingId(null);
    setActiveDraft(null);
    setValidationError(null);
  };

  const handleSaveModule = async (mod: PlanModuleSummary): Promise<void> => {
    if (!activeDraft || !targetProjectId) return;

    // Validate locally: each criteria >= 15 characters
    for (const crit of activeDraft.acceptance_criteria) {
      if (crit.trim().length < 15) {
        setValidationError("Acceptance criteria must each be at least 15 characters long.");
        return;
      }
    }

    setValidationError(null);

    // Compute diff: ONLY changed fields
    const patch: ModulePatchRequest = {};
    if (activeDraft.title !== mod.title) {
      patch.title = activeDraft.title;
    }
    if (activeDraft.description !== mod.description) {
      patch.description = activeDraft.description;
    }
    if (JSON.stringify(activeDraft.acceptance_criteria) !== JSON.stringify(mod.acceptance_criteria ?? [])) {
      patch.acceptance_criteria = activeDraft.acceptance_criteria;
    }
    if (JSON.stringify(activeDraft.allowed_paths) !== JSON.stringify(mod.allowed_paths ?? [])) {
      patch.allowed_paths = activeDraft.allowed_paths;
    }
    if (JSON.stringify(activeDraft.allowed_dependencies) !== JSON.stringify(mod.allowed_dependencies ?? [])) {
      patch.allowed_dependencies = activeDraft.allowed_dependencies;
    }
    if (JSON.stringify(activeDraft.risk_tags) !== JSON.stringify(mod.risk_tags ?? [])) {
      patch.risk_tags = activeDraft.risk_tags;
    }

    await editModule(targetProjectId, mod.id, patch);
    setActiveEditingId(null);
    setActiveDraft(null);
  };

  const handleToggleContractTests = async (moduleId: string): Promise<void> => {
    if (openContractDrawerId === moduleId) {
      setOpenContractDrawerId(null);
      return;
    }

    setOpenContractDrawerId(moduleId);
    if (!contractTestsData[moduleId] && targetProjectId) {
      setLoadingContracts(true);
      try {
        const res = await planningApi.contractTests(targetProjectId, moduleId);
        setContractTestsData((prev) => ({ ...prev, [moduleId]: res }));
      } finally {
        setLoadingContracts(false);
      }
    }
  };

  const handleApprovePlan = async (): Promise<void> => {
    if (!targetProjectId) return;
    await approvePlan(targetProjectId);
  };

  const handleJumpToModule = (index: number | null): void => {
    if (index === null) return;
    const el = document.getElementById(`plan-module-${index}`);
    el?.scrollIntoView({ behavior: "smooth" });
  };

  return (
    <div className={`space-y-6 p-4 bg-background text-foreground ${className ?? ""}`.trim()}>
      {/* Top Header: Title, Status Badge, Approve Action */}
      <div className="flex items-center justify-between border-b border-border pb-4">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-base font-bold text-foreground">Proposed Architecture Plan</h2>
            {isApproved ? (
              <Badge tone="success">Plan approved</Badge>
            ) : (
              <Badge tone="warning">Draft Plan</Badge>
            )}
          </div>
          <p className="mt-1 text-xs text-muted">
            Review decomposed modules, risk tags, dependencies, and verify validation problems.
          </p>
        </div>

        <div>
          <Button
            size="md"
            variant="primary"
            disabled={!canApprove}
            confirm={{
              title: "Approve Architecture Plan",
              body: `Approve plan with ${modules.length} modules? Initial ready modules will transition to READY execution status.`,
            }}
            onClick={() => void handleApprovePlan()}
          >
            Approve plan
          </Button>
        </div>
      </div>

      {/* Problems List at Top */}
      {problems.length > 0 && (
        <section aria-label="Plan problems" className="rounded-lg border border-border bg-card p-4 shadow-sm space-y-2">
          <h3 className="text-xs font-bold uppercase tracking-wider text-muted">
            Plan Problems ({problems.length})
          </h3>
          <ul className="space-y-1.5">
            {problems.map((prob, idx) => {
              const isErr = errorProblems.includes(prob);
              return (
                <li
                  key={`${prob.code}-${idx}`}
                  className="flex items-center justify-between rounded border border-border p-2 text-xs"
                >
                  <div className="flex items-center gap-2">
                    <Badge tone={isErr ? "danger" : "warning"}>{prob.code}</Badge>
                    <span className="text-foreground">{prob.message}</span>
                  </div>
                  {prob.module_index !== null && (
                    <button
                      type="button"
                      onClick={() => handleJumpToModule(prob.module_index)}
                      className="text-primary hover:underline text-xs font-medium"
                    >
                      Jump to module
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {/* Modules List */}
      <section aria-label="Plan modules" className="space-y-4">
        <h3 className="text-xs font-bold uppercase tracking-wider text-muted">
          Modules ({modules.length})
        </h3>

        {modules.map((mod) => {
          const isEditing = activeEditingId === mod.id;
          const isContractDrawerOpen = openContractDrawerId === mod.id;
          const contracts = contractTestsData[mod.id];

          return (
            <div
              key={mod.id}
              id={`plan-module-${mod.order_index}`}
              className="rounded-lg border border-border bg-card p-4 shadow-sm space-y-3"
            >
              {/* Module Header View */}
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2.5">
                  <span className="font-mono text-xs font-bold text-muted">
                    #{mod.order_index}
                  </span>
                  <h4 className="text-sm font-semibold text-foreground">{mod.title}</h4>
                  <Badge tone="info">{mod.kind}</Badge>
                  <Badge tone="neutral">Complexity: M</Badge>
                </div>

                {!isApproved && !isEditing && (
                  <Button size="sm" variant="ghost" onClick={() => handleStartEdit(mod)}>
                    Edit module
                  </Button>
                )}
              </div>

              {/* Module Body (Normal or Inline Edit Mode) */}
              {!isEditing ? (
                <div className="space-y-2 text-xs">
                  <p className="text-foreground/90">{mod.description}</p>

                  {/* Criteria */}
                  {mod.acceptance_criteria && mod.acceptance_criteria.length > 0 && (
                    <div>
                      <span className="font-semibold text-muted">Acceptance Criteria:</span>
                      <ol className="list-decimal pl-5 mt-1 space-y-0.5 text-foreground/80">
                        {mod.acceptance_criteria.map((c, i) => (
                          <li key={i}>{c}</li>
                        ))}
                      </ol>
                    </div>
                  )}

                  {/* Paths & Dependencies & Risk Tags */}
                  <div className="flex flex-wrap gap-2 pt-1 text-[0.6875rem]">
                    {mod.allowed_paths?.map((p) => (
                      <span key={p} className="rounded bg-muted-bg px-2 py-0.5 font-mono text-muted">
                        📁 {p}
                      </span>
                    ))}
                    {mod.allowed_dependencies?.map((d) => (
                      <span key={d} className="rounded bg-muted-bg px-2 py-0.5 text-muted">
                        📦 {d}
                      </span>
                    ))}
                    {mod.risk_tags?.map((t) => (
                      <Badge key={t} tone="warning">
                        {t}
                      </Badge>
                    ))}
                  </div>
                </div>
              ) : (
                /* Inline Editor Form */
                activeDraft && (
                  <div className="space-y-3 pt-2 border-t border-border">
                    {validationError && (
                      <div className="rounded bg-danger/10 border border-danger/30 p-2 text-xs text-danger font-medium">
                        {validationError}
                      </div>
                    )}

                    <div>
                      <label htmlFor={`edit-title-${mod.id}`} className="block text-xs font-medium text-foreground pb-1">
                        Title
                      </label>
                      <input
                        id={`edit-title-${mod.id}`}
                        name="title"
                        type="text"
                        value={activeDraft.title}
                        onChange={(e) =>
                          setActiveDraft((prev) => (prev ? { ...prev, title: e.target.value } : null))
                        }
                        className="w-full rounded border border-border bg-background px-2.5 py-1 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                      />
                    </div>

                    <div>
                      <label htmlFor={`edit-desc-${mod.id}`} className="block text-xs font-medium text-foreground pb-1">
                        Description
                      </label>
                      <textarea
                        id={`edit-desc-${mod.id}`}
                        name="description"
                        rows={2}
                        value={activeDraft.description}
                        onChange={(e) =>
                          setActiveDraft((prev) =>
                            prev ? { ...prev, description: e.target.value } : null,
                          )
                        }
                        className="w-full rounded border border-border bg-background px-2.5 py-1 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                      />
                    </div>

                    {/* Acceptance criteria reorderable list */}
                    <div>
                      <div className="flex items-center justify-between pb-1">
                        <span className="text-xs font-medium text-foreground">
                          Acceptance Criteria (min 15 chars)
                        </span>
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() =>
                            setActiveDraft((prev) =>
                              prev
                                ? {
                                    ...prev,
                                    acceptance_criteria: [
                                      ...prev.acceptance_criteria,
                                      "New criterion with at least 15 chars",
                                    ],
                                  }
                                : null,
                            )
                          }
                        >
                          + Add criterion
                        </Button>
                      </div>

                      <ol className="space-y-1.5" aria-label="Acceptance criteria list">
                        {activeDraft.acceptance_criteria.map((crit, idx) => (
                          <li key={idx} className="flex items-center gap-1.5">
                            <input
                              type="text"
                              aria-label={`Criterion ${idx + 1}`}
                              value={crit}
                              onChange={(e) => {
                                const nextList = [...activeDraft.acceptance_criteria];
                                nextList[idx] = e.target.value;
                                setActiveDraft((prev) =>
                                  prev ? { ...prev, acceptance_criteria: nextList } : null,
                                );
                              }}
                              className="flex-1 rounded border border-border bg-background px-2 py-1 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                            />
                            {/* Reorder Buttons (Keyboard Accessible) */}
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={idx === 0}
                              aria-label={`Move criterion ${idx + 1} up`}
                              onClick={() => {
                                const nextList = [...activeDraft.acceptance_criteria];
                                const temp = nextList[idx - 1]!;
                                nextList[idx - 1] = nextList[idx]!;
                                nextList[idx] = temp;
                                setActiveDraft((prev) =>
                                  prev ? { ...prev, acceptance_criteria: nextList } : null,
                                );
                              }}
                            >
                              ▲
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={idx === activeDraft.acceptance_criteria.length - 1}
                              aria-label={`Move criterion ${idx + 1} down`}
                              onClick={() => {
                                const nextList = [...activeDraft.acceptance_criteria];
                                const temp = nextList[idx + 1]!;
                                nextList[idx + 1] = nextList[idx]!;
                                nextList[idx] = temp;
                                setActiveDraft((prev) =>
                                  prev ? { ...prev, acceptance_criteria: nextList } : null,
                                );
                              }}
                            >
                              ▼
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              aria-label={`Remove criterion ${idx + 1}`}
                              onClick={() => {
                                const nextList = activeDraft.acceptance_criteria.filter(
                                  (_, i) => i !== idx,
                                );
                                setActiveDraft((prev) =>
                                  prev ? { ...prev, acceptance_criteria: nextList } : null,
                                );
                              }}
                            >
                              ✕
                            </Button>
                          </li>
                        ))}
                      </ol>
                    </div>

                    {/* Allowed Paths Chip Input */}
                    <div>
                      <label htmlFor={`edit-path-${mod.id}`} className="block text-xs font-medium text-foreground pb-1">
                        Allowed Paths
                      </label>
                      <div className="flex flex-wrap gap-1.5 pb-1.5">
                        {activeDraft.allowed_paths.map((p) => (
                          <span
                            key={p}
                            className="inline-flex items-center gap-1 rounded bg-muted-bg px-2 py-0.5 text-xs text-foreground font-mono"
                          >
                            {p}
                            <button
                              type="button"
                              aria-label={`Remove path ${p}`}
                              onClick={() =>
                                setActiveDraft((prev) =>
                                  prev
                                    ? {
                                        ...prev,
                                        allowed_paths: prev.allowed_paths.filter((x) => x !== p),
                                      }
                                    : null,
                                )
                              }
                              className="text-muted hover:text-danger"
                            >
                              ✕
                            </button>
                          </span>
                        ))}
                      </div>
                      <div className="flex gap-2">
                        <input
                          id={`edit-path-${mod.id}`}
                          type="text"
                          aria-label="Add allowed path"
                          value={newPathInput}
                          onChange={(e) => setNewPathInput(e.target.value)}
                          placeholder="e.g. backend/app/core"
                          className="flex-1 rounded border border-border bg-background px-2 py-1 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                        />
                        <Button
                          size="sm"
                          variant="secondary"
                          onClick={() => {
                            if (newPathInput.trim()) {
                              setActiveDraft((prev) =>
                                prev
                                  ? {
                                      ...prev,
                                      allowed_paths: [...prev.allowed_paths, newPathInput.trim()],
                                    }
                                  : null,
                              );
                              setNewPathInput("");
                            }
                          }}
                        >
                          Add path
                        </Button>
                      </div>
                    </div>

                    {/* Allowed Dependencies Chip Input */}
                    <div>
                      <label htmlFor={`edit-dep-${mod.id}`} className="block text-xs font-medium text-foreground pb-1">
                        Allowed Dependencies
                      </label>
                      <div className="flex flex-wrap gap-1.5 pb-1.5">
                        {activeDraft.allowed_dependencies.map((d) => (
                          <span
                            key={d}
                            className="inline-flex items-center gap-1 rounded bg-muted-bg px-2 py-0.5 text-xs text-foreground"
                          >
                            {d}
                            <button
                              type="button"
                              aria-label={`Remove dependency ${d}`}
                              onClick={() =>
                                setActiveDraft((prev) =>
                                  prev
                                    ? {
                                        ...prev,
                                        allowed_dependencies: prev.allowed_dependencies.filter(
                                          (x) => x !== d,
                                        ),
                                      }
                                    : null,
                                )
                              }
                              className="text-muted hover:text-danger"
                            >
                              ✕
                            </button>
                          </span>
                        ))}
                      </div>
                      <div className="flex gap-2">
                        <input
                          id={`edit-dep-${mod.id}`}
                          type="text"
                          aria-label="Add allowed dependency"
                          value={newDepInput}
                          onChange={(e) => setNewDepInput(e.target.value)}
                          placeholder="e.g. pydantic"
                          className="flex-1 rounded border border-border bg-background px-2 py-1 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                        />
                        <Button
                          size="sm"
                          variant="secondary"
                          onClick={() => {
                            if (newDepInput.trim()) {
                              setActiveDraft((prev) =>
                                prev
                                  ? {
                                      ...prev,
                                      allowed_dependencies: [
                                        ...prev.allowed_dependencies,
                                        newDepInput.trim(),
                                      ],
                                    }
                                  : null,
                              );
                              setNewDepInput("");
                            }
                          }}
                        >
                          Add dep
                        </Button>
                      </div>
                    </div>

                    {/* Risk Tags Multi-Select */}
                    <div>
                      <span className="block text-xs font-medium text-foreground pb-1">Risk Tags</span>
                      <div className="flex flex-wrap gap-2">
                        {FIXED_RISK_TAGS.map((tag) => {
                          const isSelected = activeDraft.risk_tags.includes(tag);
                          return (
                            <button
                              key={tag}
                              type="button"
                              aria-pressed={isSelected}
                              onClick={() => {
                                const nextTags = isSelected
                                  ? activeDraft.risk_tags.filter((t) => t !== tag)
                                  : [...activeDraft.risk_tags, tag];
                                setActiveDraft((prev) =>
                                  prev ? { ...prev, risk_tags: nextTags } : null,
                                );
                              }}
                              className={`rounded px-2 py-0.5 text-xs font-medium transition-colors ${
                                isSelected
                                  ? "bg-warning text-black font-semibold"
                                  : "bg-muted-bg text-muted hover:text-foreground"
                              }`}
                            >
                              {tag}
                            </button>
                          );
                        })}
                      </div>
                    </div>

                    {/* Editor Form Actions */}
                    <div className="flex justify-end gap-2 pt-2 border-t border-border">
                      <Button size="sm" variant="secondary" onClick={handleCancelEdit}>
                        Cancel
                      </Button>
                      <Button size="sm" variant="primary" onClick={() => void handleSaveModule(mod)}>
                        Save module
                      </Button>
                    </div>
                  </div>
                )
              )}

              {/* Module Footer Actions: Contract tests toggle */}
              <div className="flex items-center justify-between pt-2 border-t border-border text-xs">
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => void handleToggleContractTests(mod.id)}
                  aria-expanded={isContractDrawerOpen}
                >
                  {isContractDrawerOpen ? "Hide contract tests" : "Contract tests"}
                </Button>
              </div>

              {/* Read-Only Contract Tests Drawer */}
              {isContractDrawerOpen && (
                <div
                  aria-label={`Contract tests for module ${mod.title}`}
                  className="rounded border border-border bg-muted-bg p-3 text-xs space-y-2"
                >
                  <h5 className="font-semibold text-foreground">Contract Tests Specification</h5>
                  {loadingContracts ? (
                    <div className="text-muted">Loading contract tests...</div>
                  ) : contracts?.files && contracts.files.length > 0 ? (
                    <div className="space-y-2">
                      {contracts.files.map((file, fIdx) => (
                        <div key={fIdx} className="rounded bg-card border border-border p-2">
                          <span className="font-mono text-muted text-[0.6875rem] block pb-1">
                            {file.path}
                          </span>
                          <pre className="font-mono text-[0.6875rem] text-foreground bg-background p-2 rounded overflow-x-auto">
                            {file.content}
                          </pre>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="text-muted">No contract test files defined for this module.</div>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </section>
    </div>
  );
}
