/**
 * Pipeline view component displaying module DAG, canonical gate chips,
 * and selected module details card with attempts history and actions.
 */

import { useState, type ReactElement } from "react";

import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { Badge, Button, Card, EmptyState } from "../ui/primitives";
import {
  layoutDag,
  type DagLayoutResult,
  type ModuleNode,
  type PositionedEdge,
  type PositionedNode,
} from "./layoutDag";

export { layoutDag };
export type { DagLayoutResult, ModuleNode, PositionedEdge, PositionedNode };

export const CANONICAL_GATES = [
  "P0",
  "G0",
  "G1",
  "G2",
  "G2R",
  "G2M",
  "G3",
  "G4",
  "G5",
  "G6",
  "G6R",
  "G7",
  "G8",
] as const;

export type CanonicalGate = (typeof CANONICAL_GATES)[number];

export interface GateResultRow {
  id?: string | undefined;
  attempt_id?: string | undefined;
  gate: string;
  status: string;
  duration_ms?: number | undefined;
  findings_count?: number | undefined;
  findings_json?: unknown[] | Record<string, unknown>[] | undefined;
  output_excerpt?: string | undefined;
  degraded_reason?: string | undefined;
}

export interface GateChipsProps {
  results?: GateResultRow[] | undefined;
  onOpenGate?: ((gate: string) => void) | undefined;
  className?: string | undefined;
}

export interface ModuleDagProps {
  modules: ModuleNode[];
  currentModuleId?: string | null | undefined;
  selectedModuleId?: string | null | undefined;
  onSelect?: ((moduleId: string) => void) | undefined;
  className?: string | undefined;
}

export interface PipelineViewProps {
  projectId?: string | undefined;
  modules?: ModuleNode[] | undefined;
  selectedModuleId?: string | null | undefined;
  onSelectModule?: ((moduleId: string) => void) | undefined;
  onOpenInspector?: ((moduleId: string) => void) | undefined;
  onViewHaltReport?: ((moduleId: string) => void) | undefined;
  className?: string | undefined;
}

export function formatModuleStatus(status?: string): {
  icon: string;
  text: string;
  label: string;
} {
  const s = (status ?? "PENDING").toUpperCase();
  switch (s) {
    case "PASSED":
      return { icon: "✔", text: "PASSED", label: "✔ PASSED" };
    case "HALTED":
      return { icon: "✖", text: "HALTED", label: "✖ HALTED" };
    case "DIRTY":
      return { icon: "⚠", text: "DIRTY", label: "⚠ DIRTY" };
    case "IN_PROGRESS":
    case "RUNNING":
      return { icon: "●", text: "IN_PROGRESS", label: "● IN_PROGRESS" };
    case "READY":
      return { icon: "▶", text: "READY", label: "▶ READY" };
    case "SKIPPED":
      return { icon: "⊘", text: "SKIPPED", label: "⊘ SKIPPED" };
    case "SUPERSEDED":
      return { icon: "↷", text: "SUPERSEDED", label: "↷ SUPERSEDED" };
    case "PENDING":
    default:
      return { icon: "○", text: s, label: `○ ${s}` };
  }
}

/**
 * Renders all 13 canonical verification gate chips in order.
 * Missing gates are displayed as '— not run'.
 * Failed gates render as clickable buttons invoking onOpenGate.
 * Degraded gates show a tooltip with degraded_reason.
 */
export function GateChips({
  results = [],
  onOpenGate,
  className = "",
}: GateChipsProps): ReactElement {
  const resultMap = new Map<string, GateResultRow>();
  for (const r of results) {
    resultMap.set(r.gate, r);
  }

  return (
    <div
      role="group"
      aria-label="Verification gates"
      className={`flex flex-wrap items-center gap-1.5 ${className}`}
    >
      {CANONICAL_GATES.map((gate) => {
        const res = resultMap.get(gate);
        const rawStatus = res?.status;
        const isNotRun = !res || !rawStatus || rawStatus.toLowerCase() === "not run";
        const status = rawStatus?.toUpperCase() ?? "NOT RUN";

        const isFailed = status === "FAILED";
        const isDegraded = status === "DEGRADED" || status === "SKIPPED_DEGRADED";
        const isPassed = status === "PASSED";
        const isAdvisory = status === "ADVISORY";

        const findingsCount =
          res?.findings_count ??
          (Array.isArray(res?.findings_json) ? res.findings_json.length : 0);
        const durationText =
          typeof res?.duration_ms === "number" ? `${res.duration_ms}ms` : undefined;

        if (isNotRun) {
          return (
            <span
              key={gate}
              className="inline-flex items-center gap-1 rounded border border-border/40 bg-muted/20 px-2 py-0.5 text-xs text-muted"
            >
              <span className="font-semibold">{gate}</span>
              <span>— not run</span>
            </span>
          );
        }

        if (isFailed) {
          return (
            <button
              key={gate}
              type="button"
              onClick={() => onOpenGate?.(gate)}
              aria-label={`Open gate ${gate} failures`}
              className="inline-flex items-center gap-1 rounded border border-destructive/50 bg-destructive/10 px-2 py-0.5 text-xs font-medium text-destructive transition-colors hover:bg-destructive/20 focus:outline-none focus:ring-1 focus:ring-destructive"
            >
              <span className="font-semibold">{gate}</span>
              <span>✖ FAILED</span>
              {findingsCount > 0 && <span>({findingsCount} findings)</span>}
              {durationText && <span className="opacity-75">{durationText}</span>}
            </button>
          );
        }

        let badgeClass = "border-border/60 bg-muted/30 text-foreground";
        let iconText = `○ ${status}`;
        if (isPassed) {
          badgeClass = "border-success/40 bg-success/10 text-success";
          iconText = "✔ PASSED";
        } else if (isDegraded) {
          badgeClass = "border-warning/40 bg-warning/10 text-warning";
          iconText = "⚠ DEGRADED";
        } else if (isAdvisory) {
          badgeClass = "border-info/40 bg-info/10 text-info";
          iconText = "ℹ ADVISORY";
        }

        const degradedReason = isDegraded
          ? res?.degraded_reason ?? "Gate was degraded"
          : undefined;

        return (
          <span
            key={gate}
            title={degradedReason}
            className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 text-xs font-medium ${badgeClass}`}
          >
            <span className="font-semibold">{gate}</span>
            <span>{iconText}</span>
            {findingsCount > 0 && <span>({findingsCount} findings)</span>}
            {durationText && <span className="opacity-75">{durationText}</span>}
          </span>
        );
      })}
    </div>
  );
}

/**
 * Hand-rolled SVG Module DAG diagram.
 * Supports keyboard navigation, status icons, attempt count badges,
 * manual override badges, and visually hidden table alternative.
 */
export function ModuleDag({
  modules,
  currentModuleId,
  selectedModuleId,
  onSelect,
  className = "",
}: ModuleDagProps): ReactElement {
  const layout = layoutDag(modules);

  const svgWidth = Math.max(layout.width, 360);
  const svgHeight = Math.max(layout.height, 140);

  return (
    <div className={`relative overflow-auto ${className}`}>
      {/* Visually hidden accessible table alternative */}
      <table className="sr-only">
        <caption>Module dependency graph details</caption>
        <thead>
          <tr>
            <th scope="col">Order</th>
            <th scope="col">Module</th>
            <th scope="col">Status</th>
            <th scope="col">Dependencies</th>
          </tr>
        </thead>
        <tbody>
          {modules.map((m) => (
            <tr key={m.id}>
              <td>#{m.order_index}</td>
              <td>{m.title}</td>
              <td>{m.status ?? "PENDING"}</td>
              <td>
                {m.dependencies && m.dependencies.length > 0
                  ? m.dependencies.join(", ")
                  : "None"}
              </td>
            </tr>
          ))}
        </tbody>
      </table>

      {/* SVG DAG */}
      <svg
        role="img"
        aria-label={`Module dependency graph: ${modules.length} modules, ${layout.edges.length} dependencies`}
        width={svgWidth}
        height={svgHeight}
        viewBox={`0 0 ${svgWidth} ${svgHeight}`}
        className="block select-none"
      >
        <defs>
          <marker
            id="dag-arrow"
            viewBox="0 0 10 10"
            refX="8"
            refY="5"
            markerWidth="6"
            markerHeight="6"
            orient="auto-start-reverse"
          >
            <path d="M 0 1 L 10 5 L 0 9 z" fill="currentColor" opacity="0.6" />
          </marker>
        </defs>

        {/* Dependency Edges */}
        <g aria-label="Dependency edges" className="text-border">
          {layout.edges.map((edge) => (
            <path
              key={`${edge.from}->${edge.to}`}
              d={edge.path}
              fill="none"
              stroke="currentColor"
              strokeWidth={1.5}
              markerEnd="url(#dag-arrow)"
            />
          ))}
        </g>

        {/* Positioned Module Nodes */}
        <g aria-label="Modules">
          {layout.nodes.map((node) => {
            const isSelected = selectedModuleId === node.id;
            const isCurrent = currentModuleId === node.id;
            const statusInfo = formatModuleStatus(node.status);

            const displayTitle =
              node.title.length > 18 ? `${node.title.slice(0, 16)}…` : node.title;

            // Border color / styling
            let strokeColor = "#374151";
            let strokeWidth = 1;
            let bgColor = "#1f2937";

            if (isSelected) {
              strokeColor = "#60a5fa";
              strokeWidth = 2;
              bgColor = "#1e293b";
            }
            if (isCurrent) {
              strokeColor = "#3b82f6";
              strokeWidth = 2.5;
            }

            return (
              <g
                key={node.id}
                role="button"
                tabIndex={0}
                aria-label={`Module #${node.order_index}: ${node.title}, Status: ${statusInfo.label}`}
                aria-pressed={isSelected}
                data-current={isCurrent ? "true" : undefined}
                onClick={() => onSelect?.(node.id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onSelect?.(node.id);
                  }
                }}
                className="cursor-pointer focus:outline-none"
                transform={`translate(${node.x}, ${node.y})`}
              >
                <title>{node.title}</title>
                <rect
                  width={node.width}
                  height={node.height}
                  rx={6}
                  fill={bgColor}
                  stroke={strokeColor}
                  strokeWidth={strokeWidth}
                />

                {/* Module Order & Title */}
                <text
                  x={10}
                  y={18}
                  fill="#93c5fd"
                  fontSize="11"
                  fontFamily="monospace"
                  fontWeight="bold"
                >
                  #{node.order_index}
                </text>
                <text
                  x={36}
                  y={18}
                  fill="#f3f4f6"
                  fontSize="12"
                  fontWeight="600"
                >
                  {displayTitle}
                </text>

                {/* Status Icon + Text */}
                <text
                  x={10}
                  y={34}
                  fill="#d1d5db"
                  fontSize="11"
                  fontWeight="500"
                >
                  {statusInfo.label}
                </text>

                {/* Attempt Badge */}
                {typeof node.code_attempts === "number" && node.code_attempts > 0 && (
                  <text
                    x={10}
                    y={48}
                    fill="#9ca3af"
                    fontSize="10"
                  >
                    attempt {node.code_attempts}/5
                  </text>
                )}

                {/* Manual Override Badge */}
                {node.manual_override === true && (
                  <text
                    x={86}
                    y={48}
                    fill="#f59e0b"
                    fontSize="10"
                    fontWeight="500"
                  >
                    manual override
                  </text>
                )}
              </g>
            );
          })}
        </g>
      </svg>
    </div>
  );
}

/**
 * Pipeline view rendering the module DAG with status legend on the left,
 * and the selected module details card with attempts history and actions on the right.
 */
export function PipelineView({
  projectId,
  modules: propModules,
  selectedModuleId: propSelectedModuleId,
  onSelectModule,
  onOpenInspector,
  onViewHaltReport,
  className = "",
}: PipelineViewProps): ReactElement {
  const activeProjectId = useProjectsStore(
    (s) => projectId ?? s.activeProjectId ?? ""
  );
  const runSnapshot = useRunStore((s) =>
    activeProjectId ? s.byProject[activeProjectId] : undefined
  );
  const plan = usePlanningStore((s) => s.plan);
  const loadState = useRunStore((s) => s.loadState);
  const loading = useRunStore((s) => s.loading);

  const [internalSelectedId, setInternalSelectedId] = useState<string | null>(null);

  // Resolve active modules
  let resolvedModules: ModuleNode[] = [];
  if (propModules) {
    resolvedModules = propModules;
  } else if (runSnapshot?.modules && runSnapshot.modules.length > 0) {
    resolvedModules = runSnapshot.modules.map((m) => {
      const planMod = plan?.modules?.find((pm) => pm.id === m.id);
      const deps = plan?.dependencies
        ?.filter((d) => d.module_id === m.id)
        .map((d) => d.depends_on_module_id);

      return {
        id: m.id,
        order_index: m.order_index,
        title: m.title,
        status: m.status,
        code_attempts: m.code_attempts,
        kind: m.kind,
        dependencies: deps,
        risk_tags: planMod?.risk_tags,
        acceptance_criteria: planMod?.acceptance_criteria,
      };
    });
  } else if (plan?.modules && plan.modules.length > 0) {
    resolvedModules = plan.modules.map((pm) => {
      const deps = plan.dependencies
        ?.filter((d) => d.module_id === pm.id)
        .map((d) => d.depends_on_module_id);

      return {
        id: pm.id,
        order_index: pm.order_index,
        title: pm.title,
        status: pm.status,
        kind: pm.kind,
        dependencies: deps,
        risk_tags: pm.risk_tags,
        acceptance_criteria: pm.acceptance_criteria,
      };
    });
  }

  const effectiveSelectedId =
    propSelectedModuleId ??
    internalSelectedId ??
    runSnapshot?.currentModuleId ??
    resolvedModules[0]?.id ??
    null;

  const selectedModule =
    resolvedModules.find((m) => m.id === effectiveSelectedId) ?? null;

  const handleSelect = (id: string): void => {
    setInternalSelectedId(id);
    onSelectModule?.(id);
  };

  const handleRefresh = (): void => {
    if (activeProjectId) {
      void loadState(activeProjectId);
    }
  };

  if (resolvedModules.length === 0) {
    return (
      <div className={`p-6 ${className}`}>
        <EmptyState
          title="No pipeline modules"
          description="Plan has not been approved or has no modules yet."
          action={
            <Button
              variant="secondary"
              size="sm"
              loading={loading}
              onClick={handleRefresh}
            >
              Refresh
            </Button>
          }
        />
      </div>
    );
  }

  const attempts = (
    selectedModule ? runSnapshot?.attempts[selectedModule.id] ?? [] : []
  ) as Array<{
    id: string;
    number: number;
    ladder_level: number;
    passed: boolean | null;
    failure_class: string | null;
    failure_fingerprint: string | null;
    worker_adapter?: string | null | undefined;
    adapter?: string | null | undefined;
    commit_sha?: string | null | undefined;
    commit?: string | null | undefined;
    gate_results?: GateResultRow[] | undefined;
  }>;

  const latestAttempt = attempts.length > 0 ? attempts[attempts.length - 1] : undefined;
  const statusInfo = formatModuleStatus(selectedModule?.status);

  return (
    <div className={`grid grid-cols-1 gap-6 lg:grid-cols-12 ${className}`}>
      {/* Left Column: Module DAG & Status Legend */}
      <section
        aria-label="Module pipeline graph"
        className="flex flex-col gap-4 lg:col-span-7"
      >
        <Card className="flex flex-col p-4">
          <div className="mb-4 flex items-center justify-between border-b border-border/40 pb-3">
            <div>
              <h2 className="text-base font-semibold text-foreground">
                Pipeline DAG
              </h2>
              <p className="text-xs text-muted">
                {resolvedModules.length} modules, {layoutDag(resolvedModules).edges.length} dependencies
              </p>
            </div>
            <Button
              variant="secondary"
              size="sm"
              loading={loading}
              onClick={handleRefresh}
            >
              Refresh
            </Button>
          </div>

          <ModuleDag
            modules={resolvedModules}
            currentModuleId={runSnapshot?.currentModuleId}
            selectedModuleId={effectiveSelectedId}
            onSelect={handleSelect}
          />

          {/* Status Legend */}
          <div
            role="region"
            aria-label="Status legend"
            className="mt-4 flex flex-wrap items-center gap-3 border-t border-border/40 pt-3 text-xs text-muted"
          >
            <span className="font-semibold text-foreground">Status Legend:</span>
            <span>✔ PASSED</span>
            <span>● IN_PROGRESS</span>
            <span>▶ READY</span>
            <span>○ PENDING</span>
            <span>✖ HALTED</span>
            <span>⚠ DIRTY</span>
            <span>⊘ SKIPPED</span>
            <span>↷ SUPERSEDED</span>
          </div>
        </Card>
      </section>

      {/* Right Column: Selected Module Card */}
      <section
        aria-label="Selected module details"
        className="flex flex-col gap-4 lg:col-span-5"
      >
        {selectedModule ? (
          <Card className="flex flex-col p-5">
            <div className="flex items-start justify-between border-b border-border/40 pb-3">
              <div>
                <span className="font-mono text-xs font-bold text-primary">
                  #{selectedModule.order_index}
                </span>
                <h3 className="text-lg font-semibold text-foreground">
                  {selectedModule.title}
                </h3>
              </div>
              <div className="flex items-center gap-2">
                <Badge tone="neutral">{selectedModule.kind ?? "CODE"}</Badge>
                <Badge
                  tone={
                    selectedModule.status === "PASSED"
                      ? "success"
                      : selectedModule.status === "HALTED"
                      ? "danger"
                      : "neutral"
                  }
                >
                  {statusInfo.label}
                </Badge>
              </div>
            </div>

            <div className="mt-4 space-y-3 text-xs">
              <div>
                <span className="font-semibold text-muted">Ladder Level: </span>
                <span className="text-foreground">
                  Level {selectedModule.ladder_level ?? latestAttempt?.ladder_level ?? 1}
                </span>
              </div>

              <div>
                <span className="font-semibold text-muted">Tags: </span>
                <span className="text-foreground">
                  {selectedModule.risk_tags && selectedModule.risk_tags.length > 0
                    ? selectedModule.risk_tags.join(", ")
                    : "None"}
                </span>
              </div>

              <div>
                <span className="font-semibold text-muted">Dependencies: </span>
                <span className="text-foreground">
                  {selectedModule.dependencies && selectedModule.dependencies.length > 0
                    ? selectedModule.dependencies.join(", ")
                    : "None"}
                </span>
              </div>

              <div>
                <span className="font-semibold text-muted">Acceptance Criteria: </span>
                {selectedModule.acceptance_criteria &&
                selectedModule.acceptance_criteria.length > 0 ? (
                  <ul className="mt-1 list-disc pl-4 text-foreground">
                    {selectedModule.acceptance_criteria.map((c, i) => (
                      <li key={i}>{c}</li>
                    ))}
                  </ul>
                ) : (
                  <span className="text-muted">No acceptance criteria defined</span>
                )}
              </div>
            </div>

            {/* Verification Attempts */}
            <div className="mt-5 border-t border-border/40 pt-4">
              <h4 className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted">
                Attempts ({attempts.length})
              </h4>
              {attempts.length > 0 ? (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-border/40 text-muted">
                        <th className="pb-1">#</th>
                        <th className="pb-1">Level</th>
                        <th className="pb-1">Adapter</th>
                        <th className="pb-1">Commit</th>
                        <th className="pb-1">Result</th>
                        <th className="pb-1">Fingerprint</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border/20">
                      {attempts.map((att) => {
                        const adapterStr =
                          typeof att.worker_adapter === "string"
                            ? att.worker_adapter
                            : typeof att.adapter === "string"
                            ? att.adapter
                            : "—";
                        const rawCommit =
                          typeof att.commit_sha === "string"
                            ? att.commit_sha
                            : typeof att.commit === "string"
                            ? att.commit
                            : undefined;
                        const commitStr = rawCommit
                          ? rawCommit.slice(0, 7)
                          : "—";
                        const resultStr =
                          att.passed === true
                            ? "PASSED"
                            : att.passed === false
                            ? att.failure_class ?? "FAILED"
                            : "RUNNING";
                        const fingerprint =
                          typeof att.failure_fingerprint === "string"
                            ? att.failure_fingerprint
                            : "—";

                        return (
                          <tr key={att.id}>
                            <td className="py-1 font-mono">#{att.number}</td>
                            <td className="py-1">L{att.ladder_level}</td>
                            <td className="py-1">{adapterStr}</td>
                            <td className="py-1 font-mono">{commitStr}</td>
                            <td className="py-1 font-medium">{resultStr}</td>
                            <td className="py-1 font-mono">{fingerprint}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-xs text-muted">No attempts recorded yet</p>
              )}
            </div>

            {/* Latest Attempt Gate Chips */}
            <div className="mt-5 border-t border-border/40 pt-4">
              <h4 className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted">
                Latest Attempt Gates
              </h4>
              <GateChips results={latestAttempt?.gate_results ?? []} />
            </div>

            {/* Actions */}
            <div className="mt-6 flex flex-wrap items-center gap-3 border-t border-border/40 pt-4">
              <Button
                variant="secondary"
                size="sm"
                onClick={() => onOpenInspector?.(selectedModule.id)}
              >
                Open inspector
              </Button>
              {selectedModule.status === "HALTED" && (
                <Button
                  variant="danger"
                  size="sm"
                  onClick={() => onViewHaltReport?.(selectedModule.id)}
                >
                  View halt report
                </Button>
              )}
            </div>
          </Card>
        ) : (
          <Card className="p-6 text-center text-xs text-muted">
            Select a module to view details and attempts.
          </Card>
        )}
      </section>
    </div>
  );
}
