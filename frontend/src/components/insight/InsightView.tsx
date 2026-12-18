/**
 * InsightView, CodeMapView, RadarView, and CostView components.
 *
 * Provides architectural code map inspection with isolated iframes,
 * technology lock intelligence and upgrade radar, and LLM budget and cost ledger tracking.
 */

import {
  useEffect,
  useId,
  useMemo,
  useState,
} from "react";
import type { ReactElement } from "react";

import {
  codemap as codemapApi,
  llm as llmApi,
  techintel as techintelApi,
} from "../../api/endpoints";
import type {
  ApplyAllProposalsResponse,
  BudgetStatus,
  PrivacyConfig,
  QueryResult,
} from "../../api/types";
import { useSettingsStore } from "../../store/settings";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  SafeMarkdown,
} from "../ui/primitives";
import { Modal, Tabs, type TabItem } from "../ui/primitives2";

// ============================================================================
// Types & Interfaces
// ============================================================================

export interface CodeMapStatus {
  provider?: string | null | undefined;
  version?: string | null | undefined;
  commit?: string | null | undefined;
  commit_sha?: string | null | undefined;
  built_at?: string | null | undefined;
  node_count?: number | undefined;
  edge_count?: number | undefined;
  nodes?: number | undefined;
  edges?: number | undefined;
  degraded?: boolean | undefined;
  degraded_notes?: string | null | undefined;
  notes?: string | null | undefined;
  state?: string | undefined;
  status?: string | undefined;
  has_report?: boolean | undefined;
}

function hasAvailableReport(status: CodeMapStatus | null | undefined): boolean {
  if (!status) return false;
  if (typeof status.has_report === "boolean") {
    return status.has_report;
  }
  return Boolean(
    status.provider ||
      status.state === "OK" ||
      status.state === "DEGRADED" ||
      status.built_at,
  );
}

export interface CodeMapViewProps {
  projectId: string;
  projectHead?: string | undefined;
  initialStatus?: CodeMapStatus | undefined;
  initialReport?: string | undefined;
  tokenSavings?: number | string | undefined;
  className?: string | undefined;
}

export interface WindowsArtifactInfo {
  binary_artifact?: boolean | undefined;
  native_build_required?: boolean | undefined;
}

export interface LockComponent {
  id: string;
  kind: string;
  pinned: string | null;
  pinned_released_at?: string | null | undefined;
  latest_stable: string | null;
  latest_released_at?: string | null | undefined;
  status: string; // CURRENT, BEHIND_*, EOL, DEPRECATED, YANKED, VULNERABLE, UNKNOWN
  license: string | null;
  windows?: WindowsArtifactInfo | undefined;
  vulns?: unknown[] | undefined;
  sources?: unknown[] | undefined;
  decision?: string | undefined;
  adr?: string | null | undefined;
}

export type ProposalSeverity = "SECURITY" | "EOL" | "PATCH" | "MINOR" | "MAJOR";

export interface UpdateProposalItem {
  id: string;
  project_id?: string | null | undefined;
  component_id: string;
  current_version: string | null;
  proposed_version: string;
  severity: ProposalSeverity;
  status: string;
  evidence_json?: unknown[] | undefined;
  created_at?: string | null | undefined;
}

export interface DependencyEvidenceItem {
  detail?: string | undefined;
  source?: string | undefined;
  url?: string | undefined;
  source_url?: string | undefined;
  link?: string | undefined;
}

export type ProfileVerdict = "TRUSTED" | "ACCEPTABLE" | "CAUTION" | "REJECTED";

export interface DependencyProfileData {
  id?: string | undefined;
  name: string;
  ecosystem: string;
  version?: string | null | undefined;
  verdict: ProfileVerdict;
  profile_json?: Record<string, unknown> | undefined;
  evidence_json?: DependencyEvidenceItem[] | undefined;
  created_at?: string | null | undefined;
}

export interface RadarViewProps {
  projectId: string;
  initialComponents?: Record<string, unknown> | LockComponent[] | undefined;
  initialProposals?: UpdateProposalItem[] | undefined;
  initialProfiles?: Record<string, unknown> | DependencyProfileData[] | undefined;
  initialStale?: boolean | undefined;
  initialRefreshedAt?: string | undefined;
  className?: string | undefined;
}

export interface ProviderUsageItem {
  provider: string;
  model: string;
  tokensIn: number;
  tokensOut: number;
  estimatedCostUsd: number;
}

export interface CostViewProps {
  projectId: string;
  initialBudget?: BudgetStatus | null | undefined;
  initialPrivacy?: PrivacyConfig | null | undefined;
  initialUsage?: ProviderUsageItem[] | undefined;
  pause?: Record<string, unknown> | null | undefined;
  className?: string | undefined;
}

export interface InsightViewProps {
  projectId: string;
  projectHead?: string | undefined;
  defaultTab?: "codemap" | "radar" | "cost" | undefined;
  initialCodeMapStatus?: CodeMapStatus | undefined;
  initialCodeMapReport?: string | undefined;
  tokenSavings?: number | string | undefined;
  initialComponents?: Record<string, unknown> | LockComponent[] | undefined;
  initialProposals?: UpdateProposalItem[] | undefined;
  initialProfiles?: Record<string, unknown> | DependencyProfileData[] | undefined;
  initialStale?: boolean | undefined;
  initialRefreshedAt?: string | undefined;
  initialBudget?: BudgetStatus | null | undefined;
  initialPrivacy?: PrivacyConfig | null | undefined;
  initialUsage?: ProviderUsageItem[] | undefined;
  pause?: Record<string, unknown> | null | undefined;
  className?: string | undefined;
}

// ============================================================================
// Helpers & Utilities
// ============================================================================

function toStr(val: unknown, fallback = ""): string {
  if (typeof val === "string") return val;
  if (typeof val === "number" || typeof val === "boolean") return String(val);
  return fallback;
}

function toStrOrNull(val: unknown): string | null {
  if (typeof val === "string") return val;
  if (typeof val === "number") return String(val);
  return null;
}

export function calculateAgeInDays(isoDate: string, nowMs = Date.now()): number {
  const then = new Date(isoDate).getTime();
  if (Number.isNaN(then)) return 0;
  return Math.max(0, Math.floor((nowMs - then) / (1000 * 60 * 60 * 24)));
}

export function formatRelativeTime(isoDate: string, nowMs = Date.now()): string {
  const then = new Date(isoDate).getTime();
  if (Number.isNaN(then)) return isoDate;
  const diffSec = Math.floor((nowMs - then) / 1000);
  if (diffSec < 60) return "just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHours = Math.floor(diffMin / 60);
  if (diffHours < 24) return `${diffHours}h ago`;
  const diffDays = Math.floor(diffHours / 24);
  if (diffDays < 30) return `${diffDays}d ago`;
  return new Date(then).toISOString().slice(0, 10);
}

function normalizeComponents(raw: unknown): LockComponent[] {
  if (Array.isArray(raw)) {
    return raw.map((item) => {
      const it = item as Record<string, unknown>;
      const dataJson = (it["data_json"] as Record<string, unknown>) || {};
      const windows = (it["windows"] || dataJson["windows"]) as WindowsArtifactInfo | undefined;
      const vulns = (it["vulns"] || dataJson["vulns"]) as unknown[] | undefined;
      const pinnedReleasedAt = toStrOrNull(it["pinned_released_at"] || dataJson["pinned_released_at"]);
      const latestReleasedAt = toStrOrNull(it["latest_released_at"] || dataJson["latest_released_at"]);

      return {
        id: toStr(it["component_id"] ?? it["id"]),
        kind: toStr(it["kind"], "unknown"),
        pinned: toStrOrNull(it["pinned"]),
        pinned_released_at: pinnedReleasedAt,
        latest_stable: toStrOrNull(it["latest_stable"]),
        latest_released_at: latestReleasedAt,
        status: toStr(it["status"], "UNKNOWN"),
        license: toStrOrNull(it["license"]),
        windows,
        vulns,
        sources: (it["sources"] || dataJson["sources"]) as unknown[] | undefined,
        decision: toStr(it["decision"] || dataJson["decision"]),
        adr: toStrOrNull(it["adr"] || dataJson["adr"]),
      };
    });
  }

  if (raw && typeof raw === "object") {
    const rawObj = raw as Record<string, unknown>;
    if (Array.isArray(rawObj["components"])) {
      return normalizeComponents(rawObj["components"]);
    }
  }

  return [];
}

function normalizeSeverity(raw: unknown): ProposalSeverity {
  const s = toStr(raw).toUpperCase();
  if (s === "SECURITY" || s === "EOL" || s === "PATCH" || s === "MINOR" || s === "MAJOR") {
    return s;
  }
  return "PATCH";
}

function normalizeVerdict(raw: unknown): ProfileVerdict {
  const v = toStr(raw).toUpperCase();
  if (v === "TRUSTED" || v === "ACCEPTABLE" || v === "CAUTION" || v === "REJECTED") {
    return v;
  }
  return "CAUTION";
}

function normalizeProposals(raw: unknown): UpdateProposalItem[] {
  if (!Array.isArray(raw)) return [];
  return raw.map((item) => {
    const it = item as Record<string, unknown>;
    return {
      id: toStr(it["id"]),
      project_id: toStrOrNull(it["project_id"]),
      component_id: toStr(it["component_id"]),
      current_version: toStrOrNull(it["current_version"]),
      proposed_version: toStr(it["proposed_version"]),
      severity: normalizeSeverity(it["severity"]),
      status: toStr(it["status"], "PENDING"),
      evidence_json: Array.isArray(it["evidence_json"]) ? it["evidence_json"] : undefined,
      created_at: toStrOrNull(it["created_at"]),
    };
  });
}

function normalizeProfiles(raw: unknown): DependencyProfileData[] {
  if (!Array.isArray(raw)) return [];
  return raw.map((item) => {
    const it = item as Record<string, unknown>;
    return {
      id: toStrOrNull(it["id"]) ?? undefined,
      name: toStr(it["name"]),
      ecosystem: toStr(it["ecosystem"]),
      version: toStrOrNull(it["version"]),
      verdict: normalizeVerdict(it["verdict"]),
      profile_json: (it["profile_json"] as Record<string, unknown>) ?? undefined,
      evidence_json: (it["evidence_json"] as DependencyEvidenceItem[]) ?? undefined,
      created_at: toStrOrNull(it["created_at"]),
    };
  });
}

// ============================================================================
// CodeMapView Component
// ============================================================================

export function CodeMapView({
  projectId,
  projectHead,
  initialStatus,
  initialReport,
  tokenSavings,
  className,
}: CodeMapViewProps): ReactElement {
  const [fetchedStatus, setFetchedStatus] = useState<CodeMapStatus | null>(null);
  const [refreshedStatus, setRefreshedStatus] = useState<CodeMapStatus | null>(null);
  const status: CodeMapStatus | null = refreshedStatus ?? initialStatus ?? fetchedStatus;

  const [fetchedReport, setFetchedReport] = useState<string | null>(null);
  const [refreshedReport, setRefreshedReport] = useState<string | null>(null);
  const report: string | null = refreshedReport ?? initialReport ?? fetchedReport;

  const [isRefreshing, setIsRefreshing] = useState(false);

  // Query Box state
  const [activeQueryTab, setActiveQueryTab] = useState<"query" | "path" | "explain">("query");
  const [queryInput, setQueryInput] = useState("");
  const [sourceInput, setSourceInput] = useState("");
  const [targetInput, setTargetInput] = useState("");
  const [symbolInput, setSymbolInput] = useState("");
  const [queryResultText, setQueryResultText] = useState<string | null>(null);
  const [queryLoading, setQueryLoading] = useState(false);
  const [queryError, setQueryError] = useState<string | null>(null);

  const questionInputId = useId();
  const sourceInputId = useId();
  const targetInputId = useId();
  const symbolInputId = useId();

  // Load status and report on mount if not provided (avoid 404 on /report before first build)
  useEffect(() => {
    let isMounted = true;
    void (async () => {
      let activeStatus: CodeMapStatus | undefined = initialStatus;
      if (initialStatus === undefined) {
        try {
          const res = await codemapApi.status(projectId);
          if (!isMounted) return;
          setFetchedStatus(res);
          activeStatus = res;
        } catch {
          return;
        }
      }
      if (initialReport === undefined && hasAvailableReport(activeStatus)) {
        try {
          const repRes = await codemapApi.report(projectId);
          if (isMounted) setFetchedReport(repRes.report);
        } catch {
          // Fallback handled in UI
        }
      }
    })();
    return () => {
      isMounted = false;
    };
  }, [projectId, initialStatus, initialReport]);

  const handleRefresh = async (): Promise<void> => {
    setIsRefreshing(true);
    try {
      try {
        await codemapApi.refresh(projectId);
      } catch {
        return;
      }
      try {
        const newStatus = await codemapApi.status(projectId);
        setRefreshedStatus(newStatus);
        if (hasAvailableReport(newStatus)) {
          const newReport = await codemapApi.report(projectId);
          setRefreshedReport(newReport.report);
        }
      } catch {
        // Fallback handled in UI
      }
    } finally {
      setIsRefreshing(false);
    }
  };

  const handleRunQuery = async (): Promise<void> => {
    setQueryLoading(true);
    setQueryError(null);
    try {
      let res: QueryResult;
      if (activeQueryTab === "query") {
        res = await codemapApi.query(projectId, { question: queryInput });
      } else if (activeQueryTab === "path") {
        res = await codemapApi.path(projectId, {
          source: sourceInput,
          target: targetInput,
        });
      } else {
        res = await codemapApi.explain(projectId, { symbol: symbolInput });
      }
      setQueryResultText(res.text);
    } catch (err) {
      setQueryError(err instanceof Error ? err.message : "Query execution failed");
      setQueryResultText(null);
    } finally {
      setQueryLoading(false);
    }
  };

  // Status values
  const provider = toStr(status?.provider, "unknown");
  const version = toStr(status?.version, "-");
  const commit = toStr(status?.commit ?? status?.commit_sha);
  const commitShort = commit ? commit.slice(0, 7) : "-";
  const builtAtText = status?.built_at ? formatRelativeTime(toStr(status.built_at)) : "-";
  const nodeCount = status?.node_count ?? status?.nodes ?? 0;
  const edgeCount = status?.edge_count ?? status?.edges ?? 0;
  const isDegraded = Boolean(
    status?.degraded || status?.state === "DEGRADED" || status?.status === "DEGRADED"
  );
  const degradedNotes = toStr(status?.degraded_notes ?? status?.notes);

  // Freshness check: map commit equals project's base head
  const isFresh = projectHead ? Boolean(commit && commit === projectHead) : true;

  return (
    <div className={`space-y-6 ${className ?? ""}`} data-testid="codemap-view">
      {/* Status Card & Freshness */}
      <Card
        title="Code Map Status"
        actions={
          <div className="flex items-center gap-3">
            {/* Freshness Indicator */}
            <div
              data-testid="codemap-freshness"
              className={`inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded-full border ${
                isFresh
                  ? "bg-emerald-950/60 text-emerald-400 border-emerald-800"
                  : "bg-amber-950/60 text-amber-400 border-amber-800"
              }`}
            >
              <span
                className={`w-2 h-2 rounded-full ${
                  isFresh ? "bg-emerald-400" : "bg-amber-400"
                }`}
                aria-hidden="true"
              />
              <span>{isFresh ? "Up to date" : "Stale"}</span>
            </div>

            {/* Refresh Button */}
            <Button
              variant="secondary"
              size="sm"
              loading={isRefreshing}
              disabled={isRefreshing}
              onClick={() => {
                void handleRefresh();
              }}
            >
              Refresh map
            </Button>
          </div>
        }
      >
        <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-6 gap-4 text-sm">
          <div>
            <div className="text-xs text-[var(--color-fg-muted)]">Provider</div>
            <div className="font-medium text-[var(--color-fg)]" data-testid="status-provider">
              {provider}
            </div>
          </div>
          <div>
            <div className="text-xs text-[var(--color-fg-muted)]">Version</div>
            <div className="font-medium text-[var(--color-fg)]" data-testid="status-version">
              {version}
            </div>
          </div>
          <div>
            <div className="text-xs text-[var(--color-fg-muted)]">Commit</div>
            <div
              className="font-mono font-medium text-[var(--color-fg)]"
              data-testid="status-commit"
              title={commit}
            >
              {commitShort}
            </div>
          </div>
          <div>
            <div className="text-xs text-[var(--color-fg-muted)]">Built</div>
            <div className="font-medium text-[var(--color-fg)]" data-testid="status-built-at">
              {builtAtText}
            </div>
          </div>
          <div>
            <div className="text-xs text-[var(--color-fg-muted)]">Nodes</div>
            <div className="font-medium text-[var(--color-fg)]" data-testid="status-nodes">
              {nodeCount}
            </div>
          </div>
          <div>
            <div className="text-xs text-[var(--color-fg-muted)]">Edges</div>
            <div className="font-medium text-[var(--color-fg)]" data-testid="status-edges">
              {edgeCount}
            </div>
          </div>
        </div>

        {/* Degraded Alert with Notes */}
        {isDegraded && (
          <div
            data-testid="codemap-degraded-card"
            className="mt-4 p-3 bg-amber-950/40 border border-amber-800/80 rounded-md flex items-start gap-2.5 text-sm"
          >
            <Badge tone="warning">Degraded</Badge>
            <div className="text-amber-200" data-testid="degraded-notes">
              {degradedNotes || "Code map is running in a degraded state with partial index."}
            </div>
          </div>
        )}

        {/* Measured token savings from skeleton selection if provided */}
        {tokenSavings !== undefined && tokenSavings !== null && (
          <div
            data-testid="token-savings-line"
            className="mt-3 text-xs text-[var(--color-fg-muted)] font-mono"
          >
            Measured token savings from skeleton selection: {tokenSavings} tokens
          </div>
        )}
      </Card>

      {/* Query Box with Tabs */}
      <Card title="Code Map Queries">
        <div className="space-y-4">
          <div className="flex border-b border-[var(--color-border)] gap-2">
            <button
              type="button"
              className={`px-3 py-1.5 text-xs font-medium border-b-2 transition-colors ${
                activeQueryTab === "query"
                  ? "border-[var(--color-accent)] text-[var(--color-accent)]"
                  : "border-transparent text-[var(--color-fg-muted)] hover:text-[var(--color-fg)]"
              }`}
              onClick={() => setActiveQueryTab("query")}
            >
              Query
            </button>
            <button
              type="button"
              className={`px-3 py-1.5 text-xs font-medium border-b-2 transition-colors ${
                activeQueryTab === "path"
                  ? "border-[var(--color-accent)] text-[var(--color-accent)]"
                  : "border-transparent text-[var(--color-fg-muted)] hover:text-[var(--color-fg)]"
              }`}
              onClick={() => setActiveQueryTab("path")}
            >
              Path
            </button>
            <button
              type="button"
              className={`px-3 py-1.5 text-xs font-medium border-b-2 transition-colors ${
                activeQueryTab === "explain"
                  ? "border-[var(--color-accent)] text-[var(--color-accent)]"
                  : "border-transparent text-[var(--color-fg-muted)] hover:text-[var(--color-fg)]"
              }`}
              onClick={() => setActiveQueryTab("explain")}
            >
              Explain
            </button>
          </div>

          {activeQueryTab === "query" && (
            <div className="space-y-2">
              <label htmlFor={questionInputId} className="block text-xs font-medium text-[var(--color-fg-muted)]">
                Semantic question
              </label>
              <div className="flex gap-2">
                <input
                  id={questionInputId}
                  type="text"
                  aria-label="Code map question"
                  value={queryInput}
                  onChange={(e) => setQueryInput(e.target.value)}
                  placeholder="Ask a question about the codebase architecture..."
                  className="flex-1 px-3 py-1.5 text-sm bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                />
                <Button
                  variant="primary"
                  size="sm"
                  loading={queryLoading}
                  disabled={queryLoading || queryInput.trim().length === 0}
                  onClick={() => {
                    void handleRunQuery();
                  }}
                >
                  Run query
                </Button>
              </div>
            </div>
          )}

          {activeQueryTab === "path" && (
            <div className="space-y-2">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                <div>
                  <label htmlFor={sourceInputId} className="block text-xs font-medium text-[var(--color-fg-muted)]">
                    Source symbol
                  </label>
                  <input
                    id={sourceInputId}
                    type="text"
                    aria-label="Source symbol"
                    value={sourceInput}
                    onChange={(e) => setSourceInput(e.target.value)}
                    placeholder="e.g. app.core.auth.TokenAuth"
                    className="w-full px-3 py-1.5 text-sm bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                  />
                </div>
                <div>
                  <label htmlFor={targetInputId} className="block text-xs font-medium text-[var(--color-fg-muted)]">
                    Target symbol
                  </label>
                  <input
                    id={targetInputId}
                    type="text"
                    aria-label="Target symbol"
                    value={targetInput}
                    onChange={(e) => setTargetInput(e.target.value)}
                    placeholder="e.g. app.db.models_core.Project"
                    className="w-full px-3 py-1.5 text-sm bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                  />
                </div>
              </div>
              <div className="flex justify-end pt-1">
                <Button
                  variant="primary"
                  size="sm"
                  loading={queryLoading}
                  disabled={queryLoading || !sourceInput.trim() || !targetInput.trim()}
                  onClick={() => {
                    void handleRunQuery();
                  }}
                >
                  Find path
                </Button>
              </div>
            </div>
          )}

          {activeQueryTab === "explain" && (
            <div className="space-y-2">
              <label htmlFor={symbolInputId} className="block text-xs font-medium text-[var(--color-fg-muted)]">
                Symbol name
              </label>
              <div className="flex gap-2">
                <input
                  id={symbolInputId}
                  type="text"
                  aria-label="Symbol to explain"
                  value={symbolInput}
                  onChange={(e) => setSymbolInput(e.target.value)}
                  placeholder="e.g. CodeMapService"
                  className="flex-1 px-3 py-1.5 text-sm bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                />
                <Button
                  variant="primary"
                  size="sm"
                  loading={queryLoading}
                  disabled={queryLoading || !symbolInput.trim()}
                  onClick={() => {
                    void handleRunQuery();
                  }}
                >
                  Explain symbol
                </Button>
              </div>
            </div>
          )}

          {/* Query Output */}
          {queryError && (
            <div
              role="alert"
              className="p-3 bg-red-950/50 border border-red-800 rounded text-xs text-red-200"
            >
              {queryError}
            </div>
          )}
          {queryResultText !== null && (
            <div className="space-y-1">
              <div className="text-xs font-medium text-[var(--color-fg-muted)]">Result</div>
              <pre
                role="region"
                aria-label="Query result"
                data-testid="query-result-pre"
                className="p-3 bg-zinc-950 text-zinc-200 border border-zinc-800 rounded text-xs font-mono whitespace-pre-wrap overflow-x-auto max-h-80"
              >
                {queryResultText}
              </pre>
            </div>
          )}
        </div>
      </Card>

      {/* Graph Report Markdown */}
      {report && (
        <Card title="Code Map Report (GRAPH_REPORT.md)">
          <div data-testid="graph-report-markdown" className="prose prose-invert max-w-none text-sm">
            <SafeMarkdown source={report} />
          </div>
        </Card>
      )}
    </div>
  );
}

// ============================================================================
// RadarView Component
// ============================================================================

export function RadarView({
  projectId,
  initialComponents,
  initialProposals,
  initialProfiles,
  initialStale = false,
  initialRefreshedAt,
  className,
}: RadarViewProps): ReactElement {
  const [refreshedComponents, setRefreshedComponents] = useState<LockComponent[] | null>(null);
  const components = useMemo(() => {
    if (refreshedComponents !== null) return refreshedComponents;
    return normalizeComponents(initialComponents);
  }, [refreshedComponents, initialComponents]);

  const [refreshedProposals, setRefreshedProposals] = useState<UpdateProposalItem[] | null>(null);
  const [approvedProposalIds, setApprovedProposalIds] = useState<Set<string>>(new Set());

  const proposals = useMemo(() => {
    const base = refreshedProposals !== null ? refreshedProposals : normalizeProposals(initialProposals);
    if (approvedProposalIds.size === 0) return base;
    return base.map((p) =>
      approvedProposalIds.has(p.id) ? { ...p, status: "APPROVED" } : p
    );
  }, [refreshedProposals, initialProposals, approvedProposalIds]);

  const [refreshedProfiles, setRefreshedProfiles] = useState<DependencyProfileData[] | null>(null);
  const profiles = useMemo(() => {
    if (refreshedProfiles !== null) return refreshedProfiles;
    return normalizeProfiles(initialProfiles);
  }, [refreshedProfiles, initialProfiles]);

  const [refreshedAt, setRefreshedAt] = useState<string | null>(initialRefreshedAt ?? null);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [isApplyingAll, setIsApplyingAll] = useState(false);
  const [applyAllResult, setApplyAllResult] = useState<ApplyAllProposalsResponse | null>(null);
  const [radarError, setRadarError] = useState<string | null>(null);

  // Shared Global Doctor state from Zustand
  const doctorResults = useSettingsStore((s) => s.doctorResults);
  const doctorLoading = useSettingsStore((s) => s.loading.doctor);
  const doctorFixing = useSettingsStore((s) => s.doctorFixing);
  const runDoctor = useSettingsStore((s) => s.runDoctor);
  const fixDoctor = useSettingsStore((s) => s.fixDoctor);

  // Filter & Sort state
  const [statusFilter, setStatusFilter] = useState<string>("ALL");
  const [sortField, setSortField] = useState<"id" | "status" | "age">("id");
  const [sortAsc, setSortAsc] = useState<boolean>(true);

  // Selected Profile for Drawer
  const [selectedProfile, setSelectedProfile] = useState<DependencyProfileData | null>(null);

  // Maintenance Module Modal
  const [selectedProposalToMaint, setSelectedProposalToMaint] = useState<UpdateProposalItem | null>(null);
  const [isCreatingMaint, setIsCreatingMaint] = useState(false);

  // Initial fetch if data not provided
  useEffect(() => {
    let isMounted = true;
    if (initialComponents === undefined) {
      void (async () => {
        try {
          const comps = await techintelApi.components(projectId);
          if (isMounted) setRefreshedComponents(normalizeComponents(comps));
        } catch {
          // Handled gracefully
        }
      })();
    }
    if (initialProposals === undefined) {
      void (async () => {
        try {
          const propsRes = await techintelApi.updates(projectId);
          if (isMounted) setRefreshedProposals(normalizeProposals(propsRes));
        } catch {
          // Handled gracefully
        }
      })();
    }
    if (initialProfiles === undefined) {
      void (async () => {
        try {
          const profsRes = await techintelApi.profiles(projectId);
          if (isMounted) setRefreshedProfiles(normalizeProfiles(profsRes));
        } catch {
          // Handled gracefully
        }
      })();
    }
    return () => {
      isMounted = false;
    };
  }, [projectId, initialComponents, initialProposals, initialProfiles]);

  const handleForceRefresh = async (): Promise<void> => {
    setIsRefreshing(true);
    setRadarError(null);
    try {
      await techintelApi.refresh({ project_id: projectId, force: true });
      const nowIso = new Date().toISOString();
      setRefreshedAt(nowIso);

      const [compsRes, propsRes, profsRes] = await Promise.allSettled([
        techintelApi.components(projectId),
        techintelApi.updates(projectId),
        techintelApi.profiles(projectId),
      ]);
      if (compsRes.status === "fulfilled") {
        setRefreshedComponents(normalizeComponents(compsRes.value));
      }
      if (propsRes.status === "fulfilled") {
        setRefreshedProposals(normalizeProposals(propsRes.value));
      }
      if (profsRes.status === "fulfilled") {
        setRefreshedProfiles(normalizeProfiles(profsRes.value));
      }
    } catch (err: unknown) {
      setRadarError(err instanceof Error ? err.message : "Failed to refresh Tech Radar");
    } finally {
      setIsRefreshing(false);
    }
  };

  const handleApplyAllAutoVerify = async (): Promise<void> => {
    setIsApplyingAll(true);
    setRadarError(null);
    try {
      const res = await techintelApi.applyAll({ project_id: projectId });
      setApplyAllResult(res);
      if (res.applied.length > 0) {
        setApprovedProposalIds((prev) => {
          const next = new Set(prev);
          for (const item of res.applied) {
            next.add(item.proposal_id);
          }
          return next;
        });
      }
      const [compsRes, propsRes] = await Promise.allSettled([
        techintelApi.components(projectId),
        techintelApi.updates(projectId),
      ]);
      if (compsRes.status === "fulfilled") {
        setRefreshedComponents(normalizeComponents(compsRes.value));
      }
      if (propsRes.status === "fulfilled") {
        setRefreshedProposals(normalizeProposals(propsRes.value));
      }
    } catch (err: unknown) {
      setRadarError(
        err instanceof Error ? err.message : "Failed to apply updates with auto-verify",
      );
    } finally {
      setIsApplyingAll(false);
    }
  };

  const handleConfirmMaint = async (): Promise<void> => {
    if (!selectedProposalToMaint) return;
    setIsCreatingMaint(true);
    setRadarError(null);
    try {
      await techintelApi.maint({
        project_id: projectId,
        update_proposal_id: selectedProposalToMaint.id,
      });
      setApprovedProposalIds((prev) => new Set(prev).add(selectedProposalToMaint.id));
      setSelectedProposalToMaint(null);
    } catch (err: unknown) {
      setRadarError(
        err instanceof Error ? err.message : "Failed to create maintenance module",
      );
      setSelectedProposalToMaint(null);
    } finally {
      setIsCreatingMaint(false);
    }
  };

  // Filtered and sorted components
  const filteredComponents = useMemo(() => {
    let list = components;
    if (statusFilter !== "ALL") {
      if (statusFilter === "BEHIND") {
        list = list.filter((c) => c.status.startsWith("BEHIND"));
      } else {
        list = list.filter((c) => c.status.toUpperCase() === statusFilter);
      }
    }

    return [...list].sort((a, b) => {
      let cmp = 0;
      if (sortField === "id") {
        cmp = a.id.localeCompare(b.id);
      } else if (sortField === "status") {
        cmp = a.status.localeCompare(b.status);
      } else if (sortField === "age") {
        const ageA = a.pinned_released_at ? calculateAgeInDays(a.pinned_released_at) : -1;
        const ageB = b.pinned_released_at ? calculateAgeInDays(b.pinned_released_at) : -1;
        cmp = ageA - ageB;
      }
      return sortAsc ? cmp : -cmp;
    });
  }, [components, statusFilter, sortField, sortAsc]);

  const renderStatusBadge = (status: string): ReactElement => {
    const s = status.toUpperCase();
    if (s === "CURRENT") {
      return (
        <Badge tone="success" icon={<span className="text-xs">✓</span>}>
          CURRENT
        </Badge>
      );
    }
    if (s.startsWith("BEHIND")) {
      return (
        <Badge tone="warning" icon={<span className="text-xs">⏱</span>}>
          {status}
        </Badge>
      );
    }
    if (s === "VULNERABLE" || s === "EOL" || s === "YANKED") {
      return (
        <Badge tone="danger" icon={<span className="text-xs">⚠</span>}>
          {status}
        </Badge>
      );
    }
    if (s === "DEPRECATED") {
      return (
        <Badge tone="warning" icon={<span className="text-xs">!</span>}>
          DEPRECATED
        </Badge>
      );
    }
    return (
      <Badge tone="neutral" icon={<span className="text-xs">?</span>}>
        {status}
      </Badge>
    );
  };

  const renderSeverityBadge = (severity: string): ReactElement => {
    const sev = severity.toUpperCase();
    if (sev === "SECURITY" || sev === "EOL") {
      return <Badge tone="danger">{severity}</Badge>;
    }
    if (sev === "MAJOR") {
      return <Badge tone="warning">{severity}</Badge>;
    }
    if (sev === "MINOR") {
      return <Badge tone="info">{severity}</Badge>;
    }
    return <Badge tone="neutral">{severity}</Badge>;
  };

  return (
    <div className={`space-y-6 ${className ?? ""}`} data-testid="radar-view">
      {/* Header controls: Refresh and Staleness indicator */}
      <div className="flex flex-wrap items-center justify-between gap-4 p-4 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md">
        <div className="flex items-center gap-3">
          <div className="text-sm font-medium text-[var(--color-fg)]">Tech Radar Status</div>
          {initialStale && (
            <span data-testid="stale-indicator">
              <Badge tone="warning">offline/stale</Badge>
            </span>
          )}
          <span className="text-xs text-[var(--color-fg-muted)]" data-testid="radar-refreshed-at">
            Last refreshed: {refreshedAt ? formatRelativeTime(refreshedAt) : "Never"}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="primary"
            size="sm"
            data-testid="radar-update-all-btn"
            loading={isApplyingAll}
            disabled={isApplyingAll || isRefreshing}
            onClick={() => {
              void handleApplyAllAutoVerify();
            }}
          >
            Update All (Auto-Verify)
          </Button>
          <Button
            variant="secondary"
            size="sm"
            loading={isRefreshing}
            disabled={isRefreshing || isApplyingAll}
            onClick={() => {
              void handleForceRefresh();
            }}
          >
            Refresh now (force)
          </Button>
        </div>
      </div>

      {applyAllResult && (
        <div
          role="status"
          data-testid="radar-apply-all-result"
          className={`rounded-md border px-3 py-2.5 text-xs space-y-1 ${
            applyAllResult.status === "rolled_back"
              ? "border-amber-500/40 bg-amber-950/30 text-amber-200"
              : "border-emerald-500/40 bg-emerald-950/30 text-emerald-200"
          }`}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold">{applyAllResult.summary}</span>
            <Badge
              tone={
                applyAllResult.status === "rolled_back"
                  ? "warning"
                  : applyAllResult.llm_tokens_used === 0
                    ? "success"
                    : "info"
              }
            >
              {applyAllResult.llm_tokens_used === 0
                ? "0 LLM tokens"
                : `${applyAllResult.llm_tokens_used} LLM tokens`}
            </Badge>
          </div>
          {applyAllResult.skipped.length > 0 && (
            <div className="text-[11px] opacity-90">
              Skipped vulnerable: {applyAllResult.skipped.map((s) => s.component_id).join(", ")}
            </div>
          )}
          {applyAllResult.rolled_back.length > 0 && (
            <div className="text-[11px] opacity-90">
              Rolled back: {applyAllResult.rolled_back.map((r) => r.component_id).join(", ")}
            </div>
          )}
        </div>
      )}

      {/* Shared Global Doctor & System Health */}
      <Card
        title="Global System Health (Doctor)"
        actions={
          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              data-testid="radar-doctor-run-btn"
              loading={doctorLoading && !doctorFixing}
              disabled={doctorLoading}
              onClick={() => void runDoctor()}
            >
              Run Diagnostics
            </Button>
            <Button
              variant="primary"
              size="sm"
              data-testid="radar-doctor-fix-btn"
              loading={doctorFixing}
              disabled={doctorLoading || doctorFixing}
              onClick={() => void fixDoctor()}
            >
              Fix Safe Issues
            </Button>
          </div>
        }
      >
        <div data-testid="radar-global-doctor-panel" className="text-xs space-y-2">
          {doctorResults ? (
            <div className="flex flex-wrap items-center gap-2">
              <Badge
                tone={
                  doctorResults.overall === "FAIL"
                    ? "danger"
                    : doctorResults.overall === "WARN"
                      ? "warning"
                      : "success"
                }
              >
                Overall: {doctorResults.overall ?? (doctorResults.ok ? "OK" : "FAIL")}
              </Badge>
              <span className="text-[var(--color-fg-muted)]">
                {doctorResults.checks.filter((c) => c.status === "OK").length} OK ·{" "}
                {doctorResults.checks.filter((c) => c.status === "WARN").length} WARN ·{" "}
                {doctorResults.checks.filter((c) => c.status === "FAIL").length} FAIL
              </span>
            </div>
          ) : (
            <p className="text-[var(--color-fg-muted)]">
              Shared global diagnostics across all projects, CLIs, and runtimes. Click Run Diagnostics to inspect.
            </p>
          )}
        </div>
      </Card>

      {radarError && (
        <div
          role="alert"
          data-testid="radar-error-banner"
          className="rounded-md border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300"
        >
          {radarError}
        </div>
      )}

      {/* Lock Components Table */}
      <Card
        title="Lock Components"
        actions={
          <div className="flex items-center gap-2">
            {/* Status Filter */}
            <select
              aria-label="Filter components by status"
              data-testid="status-filter-select"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              className="text-xs px-2.5 py-1 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
            >
              <option value="ALL">All statuses</option>
              <option value="CURRENT">CURRENT</option>
              <option value="BEHIND">BEHIND_*</option>
              <option value="VULNERABLE">VULNERABLE</option>
              <option value="EOL">EOL</option>
              <option value="DEPRECATED">DEPRECATED</option>
              <option value="YANKED">YANKED</option>
              <option value="UNKNOWN">UNKNOWN</option>
            </select>
          </div>
        }
      >
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs border-collapse">
            <thead>
              <tr className="border-b border-[var(--color-border)] text-[var(--color-fg-muted)]">
                <th
                  className="py-2 px-3 font-semibold cursor-pointer hover:text-[var(--color-fg)]"
                  onClick={() => {
                    if (sortField === "id") setSortAsc(!sortAsc);
                    else {
                      setSortField("id");
                      setSortAsc(true);
                    }
                  }}
                >
                  Component {sortField === "id" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="py-2 px-3 font-semibold">Kind</th>
                <th className="py-2 px-3 font-semibold">Pinned</th>
                <th className="py-2 px-3 font-semibold">Latest Stable</th>
                <th
                  className="py-2 px-3 font-semibold cursor-pointer hover:text-[var(--color-fg)]"
                  onClick={() => {
                    if (sortField === "age") setSortAsc(!sortAsc);
                    else {
                      setSortField("age");
                      setSortAsc(true);
                    }
                  }}
                >
                  Age {sortField === "age" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th
                  className="py-2 px-3 font-semibold cursor-pointer hover:text-[var(--color-fg)]"
                  onClick={() => {
                    if (sortField === "status") setSortAsc(!sortAsc);
                    else {
                      setSortField("status");
                      setSortAsc(true);
                    }
                  }}
                >
                  Status {sortField === "status" ? (sortAsc ? "▲" : "▼") : ""}
                </th>
                <th className="py-2 px-3 font-semibold">License</th>
                <th className="py-2 px-3 font-semibold">Windows</th>
                <th className="py-2 px-3 font-semibold">Vulns</th>
                <th className="py-2 px-3 font-semibold text-right">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--color-border)] text-[var(--color-fg)]">
              {filteredComponents.length === 0 ? (
                <tr>
                  <td colSpan={10} className="py-6 text-center text-[var(--color-fg-muted)]">
                    No components match the selected status filter.
                  </td>
                </tr>
              ) : (
                filteredComponents.map((comp) => {
                  const ageDays = comp.pinned_released_at
                    ? calculateAgeInDays(comp.pinned_released_at)
                    : null;
                  const vulnLen = comp.vulns ? comp.vulns.length : 0;
                  const isWindowsArtifact = Boolean(comp.windows?.binary_artifact);

                  return (
                    <tr
                      key={comp.id}
                      className="hover:bg-[var(--color-surface-hover)] transition-colors"
                      data-testid={`component-row-${comp.id}`}
                    >
                      <td className="py-2 px-3 font-medium font-mono">{comp.id}</td>
                      <td className="py-2 px-3 text-[var(--color-fg-muted)]">{comp.kind}</td>
                      <td className="py-2 px-3 font-mono">{comp.pinned ?? "-"}</td>
                      <td className="py-2 px-3 font-mono">{comp.latest_stable ?? "-"}</td>
                      <td className="py-2 px-3 font-mono">
                        {ageDays !== null ? `${ageDays}d` : "-"}
                      </td>
                      <td className="py-2 px-3">{renderStatusBadge(comp.status)}</td>
                      <td className="py-2 px-3 text-[var(--color-fg-muted)]">
                        {comp.license ?? "-"}
                      </td>
                      <td className="py-2 px-3 font-medium">
                        {isWindowsArtifact ? (
                          <span className="text-emerald-400">Yes</span>
                        ) : (
                          <span className="text-[var(--color-fg-muted)]">No</span>
                        )}
                      </td>
                      <td className="py-2 px-3">
                        {vulnLen > 0 ? (
                          <span className="font-semibold text-red-400">{vulnLen}</span>
                        ) : (
                          <span className="text-[var(--color-fg-muted)]">0</span>
                        )}
                      </td>
                      <td className="py-2 px-3 text-right">
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => {
                            // Find matching profile or create temporary view
                            const match = profiles.find(
                              (p) => p.name.toLowerCase() === comp.id.toLowerCase()
                            );
                            setSelectedProfile(
                              match ?? {
                                name: comp.id,
                                ecosystem: comp.kind,
                                version: comp.pinned,
                                verdict: comp.status === "CURRENT" ? "TRUSTED" : "CAUTION",
                                profile_json: {
                                  reasons: [
                                    `Tracked in tech-lock with status ${comp.status}.`,
                                    comp.decision ? `Decision: ${comp.decision}` : undefined,
                                  ].filter(Boolean),
                                },
                                evidence_json: [],
                              }
                            );
                          }}
                        >
                          Profile
                        </Button>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </Card>

      {/* Update Proposals Section */}
      <Card title="Update Proposals">
        {proposals.length === 0 ? (
          <EmptyState
            title="No update proposals"
            description="All locked dependencies are up-to-date and compliant with policies."
          />
        ) : (
          <div className="space-y-3" data-testid="proposals-list">
            {proposals.map((prop) => (
              <div
                key={prop.id}
                data-testid={`proposal-card-${prop.id}`}
                className="p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md flex flex-wrap items-center justify-between gap-3 text-xs"
              >
                <div className="space-y-1">
                  <div className="flex items-center gap-2">
                    <span className="font-mono font-medium text-sm text-[var(--color-fg)]">
                      {prop.component_id}
                    </span>
                    {renderSeverityBadge(prop.severity)}
                    <Badge tone={prop.status === "APPROVED" ? "success" : "neutral"}>
                      {prop.status}
                    </Badge>
                  </div>
                  <div className="text-[var(--color-fg-muted)] font-mono">
                    {prop.current_version ?? "unpinned"} →{" "}
                    <span className="text-emerald-400 font-semibold">{prop.proposed_version}</span>
                  </div>
                </div>

                <div>
                  <Button
                    variant="primary"
                    size="sm"
                    disabled={prop.status === "APPROVED"}
                    onClick={() => setSelectedProposalToMaint(prop)}
                  >
                    {prop.status === "APPROVED" ? "Module created" : "Create maintenance module"}
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </Card>

      {/* Dependency Profile Drawer / Modal */}
      <Modal
        open={selectedProfile !== null}
        title={selectedProfile ? `Dependency Profile: ${selectedProfile.name}` : ""}
        onClose={() => setSelectedProfile(null)}
        footer={
          <div className="flex justify-end">
            <Button variant="secondary" onClick={() => setSelectedProfile(null)}>
              Close
            </Button>
          </div>
        }
      >
        {selectedProfile && (
          <div className="space-y-4 text-xs" data-testid="profile-drawer">
            <div className="flex items-center justify-between p-3 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded-md">
              <div>
                <div className="text-[var(--color-fg-muted)] font-mono">
                  {selectedProfile.ecosystem} @ {selectedProfile.version ?? "latest"}
                </div>
                <div className="text-base font-semibold text-[var(--color-fg)]">
                  {selectedProfile.name}
                </div>
              </div>
              <div>
                <Badge
                  tone={
                    selectedProfile.verdict === "TRUSTED"
                      ? "success"
                      : selectedProfile.verdict === "REJECTED"
                      ? "danger"
                      : "warning"
                  }
                >
                  {selectedProfile.verdict}
                </Badge>
              </div>
            </div>

            {/* Reasons */}
            <div className="space-y-1.5">
              <div className="font-semibold text-[var(--color-fg)]">Reasons &amp; Policies</div>
              {Array.isArray(selectedProfile.profile_json?.["reasons"]) ? (
                <ul className="list-disc pl-5 space-y-1 text-[var(--color-fg-muted)]" data-testid="profile-reasons">
                  {(selectedProfile.profile_json["reasons"] as string[]).map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              ) : (
                <div className="text-[var(--color-fg-muted)]" data-testid="profile-reasons">
                  No policy infractions or warnings recorded for this dependency.
                </div>
              )}
            </div>

            {/* Evidence items with clickable external links */}
            <div className="space-y-1.5">
              <div className="font-semibold text-[var(--color-fg)]">Evidence &amp; Provenance</div>
              {selectedProfile.evidence_json && selectedProfile.evidence_json.length > 0 ? (
                <div className="space-y-2" data-testid="profile-evidence-list">
                  {selectedProfile.evidence_json.map((ev, idx) => {
                    const url = ev.url ?? ev.source_url ?? ev.link;
                    return (
                      <div
                        key={idx}
                        className="p-2.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded space-y-1"
                      >
                        {ev.detail && <div className="text-[var(--color-fg)]">{ev.detail}</div>}
                        {url && (
                          <div className="pt-0.5">
                            <a
                              href={url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="text-[var(--color-accent)] hover:underline break-all"
                            >
                              {url}
                            </a>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div className="text-[var(--color-fg-muted)]">No external evidence records collected.</div>
              )}
            </div>
          </div>
        )}
      </Modal>

      {/* Confirm Maintenance Module Creation Modal */}
      <Modal
        open={selectedProposalToMaint !== null}
        title="Create Maintenance Module?"
        onClose={() => setSelectedProposalToMaint(null)}
        footer={
          <div className="flex justify-end gap-2">
            <Button
              variant="secondary"
              disabled={isCreatingMaint}
              onClick={() => setSelectedProposalToMaint(null)}
            >
              Cancel
            </Button>
            <Button
              variant="primary"
              loading={isCreatingMaint}
              disabled={isCreatingMaint}
              onClick={() => {
                void handleConfirmMaint();
              }}
            >
              Create module
            </Button>
          </div>
        }
      >
        <p className="text-sm text-[var(--color-fg-muted)] leading-relaxed">
          Create an automated <code>MAINT</code> module to upgrade{" "}
          <strong>{selectedProposalToMaint?.component_id}</strong> to{" "}
          <strong>{selectedProposalToMaint?.proposed_version}</strong>?
          This will update the project lockfile and trigger verification gates.
        </p>
      </Modal>
    </div>
  );
}

// ============================================================================
// CostView Component
// ============================================================================

export function CostView({
  projectId,
  initialBudget,
  initialPrivacy,
  initialUsage,
  pause,
  className,
}: CostViewProps): ReactElement {
  const [fetchedBudget, setFetchedBudget] = useState<BudgetStatus | null>(null);
  const budget: BudgetStatus | null = initialBudget !== undefined ? initialBudget : fetchedBudget;

  const [fetchedPrivacy, setFetchedPrivacy] = useState<PrivacyConfig | null>(null);
  const privacy: PrivacyConfig | null = initialPrivacy !== undefined ? initialPrivacy : fetchedPrivacy;

  const [usage] = useState<ProviderUsageItem[]>(initialUsage ?? []);

  // Fetch initial budget and privacy if not passed as props
  useEffect(() => {
    let isMounted = true;
    if (initialBudget === undefined) {
      void (async () => {
        try {
          const b = await llmApi.budget(projectId);
          if (isMounted) setFetchedBudget(b);
        } catch {
          // Handled gracefully
        }
      })();
    }
    if (initialPrivacy === undefined) {
      void (async () => {
        try {
          const p = await llmApi.getPrivacy(projectId);
          if (isMounted) setFetchedPrivacy(p);
        } catch {
          // Handled gracefully
        }
      })();
    }
    return () => {
      isMounted = false;
    };
  }, [projectId, initialBudget, initialPrivacy]);

  // Quota pause check
  const pauseReason = toStr(pause?.["reason"]);
  const pauseUntilVal = pause ? pause["until"] : undefined;
  const isPausedForQuota = Boolean(pause && (pauseReason === "quota" || pauseUntilVal !== undefined));
  const pauseUntil = pauseUntilVal !== undefined ? toStr(pauseUntilVal) : null;

  // Budget calculations
  const spentToday = budget?.spent_today ?? 0;
  const dailyBudget = budget?.budget ?? null;
  const shareUsed = budget?.share_used ?? 0;
  const percentUsed = Math.round(shareUsed * 100);

  // Tone thresholds: ≥100% danger, ≥80% warning, else normal
  const isDanger = shareUsed >= 1.0;
  const isWarning = shareUsed >= 0.8 && !isDanger;

  // Acknowledged providers
  const acknowledged =
    privacy?.acknowledged_providers ??
    ((privacy as unknown as Record<string, unknown>)?.["acknowledged_free_tier"] as string[]) ??
    [];

  return (
    <div className={`space-y-6 ${className ?? ""}`} data-testid="cost-view">
      {/* Quota Pause Banner */}
      {isPausedForQuota && (
        <div
          role="alert"
          data-testid="quota-pause-banner"
          className="p-4 bg-red-950/60 border border-red-800 rounded-md text-red-200 text-sm font-medium flex items-center gap-2"
        >
          <span className="text-base">⏸</span>
          <span>PAUSED until {pauseUntil ?? "quota resets"}</span>
        </div>
      )}

      {/* Budget Progress Bar */}
      <Card title="Daily LLM Budget & Spend">
        <div className="space-y-3" data-testid="budget-section">
          {dailyBudget === null ? (
            /* Distinct 'no budget set' state */
            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs">
                <span className="text-[var(--color-fg-muted)]">Daily budget:</span>
                <span className="font-medium text-[var(--color-fg)]" data-testid="no-budget-label">
                  no budget set
                </span>
              </div>
              <div className="w-full bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded-full h-3 overflow-hidden">
                <div
                  className="bg-zinc-600 h-full w-0"
                  role="progressbar"
                  aria-valuenow={0}
                  aria-valuemin={0}
                  aria-valuemax={100}
                />
              </div>
              <div className="text-xs text-[var(--color-fg-muted)]">
                Spent today: <span className="font-mono text-[var(--color-fg)]">${spentToday.toFixed(2)}</span>
              </div>
            </div>
          ) : (
            /* Active daily budget progress */
            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs">
                <span className="text-[var(--color-fg-muted)]">Spend progress:</span>
                <span
                  className="font-medium font-mono text-[var(--color-fg)]"
                  data-testid="budget-progress-text"
                >
                  ${spentToday.toFixed(2)} of ${dailyBudget.toFixed(2)} — {percentUsed}%
                </span>
              </div>
              <div className="w-full bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded-full h-3 overflow-hidden">
                <div
                  data-testid="budget-progress-bar"
                  role="progressbar"
                  aria-valuenow={Math.min(100, percentUsed)}
                  aria-valuemin={0}
                  aria-valuemax={100}
                  style={{ width: `${Math.min(100, percentUsed)}%` }}
                  className={`h-full transition-all duration-300 ${
                    isDanger
                      ? "bg-red-500"
                      : isWarning
                      ? "bg-amber-500"
                      : "bg-emerald-500"
                  }`}
                />
              </div>
              <div className="flex justify-between text-xs text-[var(--color-fg-muted)]">
                <span>
                  Remaining:{" "}
                  <span className="font-mono text-[var(--color-fg)]">
                    ${Math.max(0, dailyBudget - spentToday).toFixed(2)}
                  </span>
                </span>
                {isDanger && (
                  <span className="text-red-400 font-medium">Daily budget exceeded</span>
                )}
                {isWarning && (
                  <span className="text-amber-400 font-medium">Warning: 80% threshold reached</span>
                )}
              </div>
            </div>
          )}
        </div>
      </Card>

      {/* Per-Provider / Per-Model Usage Table */}
      <Card title="Provider & Model Token Usage">
        {usage.length === 0 ? (
          <EmptyState
            title="No token usage recorded"
            description="Token and cost transactions for this project will appear here."
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs border-collapse" data-testid="usage-table">
              <thead>
                <tr className="border-b border-[var(--color-border)] text-[var(--color-fg-muted)]">
                  <th className="py-2 px-3 font-semibold">Provider</th>
                  <th className="py-2 px-3 font-semibold">Model</th>
                  <th className="py-2 px-3 font-semibold text-right">Tokens In</th>
                  <th className="py-2 px-3 font-semibold text-right">Tokens Out</th>
                  <th className="py-2 px-3 font-semibold text-right">Estimated Cost ($)</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--color-border)] text-[var(--color-fg)]">
                {usage.map((item, idx) => (
                  <tr
                    key={idx}
                    className="hover:bg-[var(--color-surface-hover)] transition-colors"
                    data-testid={`usage-row-${item.provider}-${item.model}`}
                  >
                    <td className="py-2 px-3 font-medium">{item.provider}</td>
                    <td className="py-2 px-3 font-mono text-[var(--color-fg-muted)]">{item.model}</td>
                    <td className="py-2 px-3 text-right font-mono">
                      {item.tokensIn.toLocaleString()}
                    </td>
                    <td className="py-2 px-3 text-right font-mono">
                      {item.tokensOut.toLocaleString()}
                    </td>
                    <td className="py-2 px-3 text-right font-mono font-medium">
                      ${item.estimatedCostUsd.toFixed(4)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {/* Privacy Settings Summary */}
      <Card title="Privacy Settings Summary">
        <div className="space-y-4 text-xs" data-testid="privacy-summary">
          <div className="flex items-center justify-between p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md">
            <span className="text-[var(--color-fg)]">Local-only inference policy:</span>
            <span className="font-semibold" data-testid="privacy-local-only">
              local only: {privacy?.local_only ? "on" : "off"}
            </span>
          </div>

          <div className="space-y-1.5">
            <div className="text-[var(--color-fg-muted)]">Acknowledged free-tier providers:</div>
            {acknowledged.length > 0 ? (
              <div className="flex flex-wrap gap-1.5" data-testid="acknowledged-providers">
                {acknowledged.map((p) => (
                  <Badge key={p} tone="neutral">
                    {p}
                  </Badge>
                ))}
              </div>
            ) : (
              <div className="text-[var(--color-fg-muted)]" data-testid="no-acknowledged-providers">
                None
              </div>
            )}
          </div>
        </div>
      </Card>
    </div>
  );
}

// ============================================================================
// InsightView Component
// ============================================================================

export function InsightView({
  projectId,
  projectHead,
  defaultTab = "codemap",
  initialCodeMapStatus,
  initialCodeMapReport,
  tokenSavings,
  initialComponents,
  initialProposals,
  initialProfiles,
  initialStale,
  initialRefreshedAt,
  initialBudget,
  initialPrivacy,
  initialUsage,
  pause,
  className,
}: InsightViewProps): ReactElement {
  const [activeTab, setActiveTab] = useState<string>(defaultTab);

  const tabItems: TabItem[] = [
    { id: "codemap", label: "Code Map" },
    { id: "radar", label: "Tech Radar" },
    { id: "cost", label: "Cost & Budget" },
  ];

  return (
    <div className={`p-4 ${className ?? ""}`} data-testid="insight-view">
      <Tabs tabs={tabItems} activeId={activeTab} onChange={setActiveTab}>
        {activeTab === "codemap" && (
          <CodeMapView
            projectId={projectId}
            projectHead={projectHead}
            initialStatus={initialCodeMapStatus}
            initialReport={initialCodeMapReport}
            tokenSavings={tokenSavings}
          />
        )}
        {activeTab === "radar" && (
          <RadarView
            projectId={projectId}
            initialComponents={initialComponents}
            initialProposals={initialProposals}
            initialProfiles={initialProfiles}
            initialStale={initialStale}
            initialRefreshedAt={initialRefreshedAt}
          />
        )}
        {activeTab === "cost" && (
          <CostView
            projectId={projectId}
            initialBudget={initialBudget}
            initialPrivacy={initialPrivacy}
            initialUsage={initialUsage}
            pause={pause}
          />
        )}
      </Tabs>
    </div>
  );
}
