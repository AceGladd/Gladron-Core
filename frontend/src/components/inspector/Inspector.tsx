/**
 * Inspector component providing read-only MonacoView (code & diff),
 * FindingsList with grouping/sorting/filtering/jump/copy, and Inspector tabs
 * (Prompt, Diff, Findings, Report) with zero CDN requests.
 */

import { useCallback, useEffect, useState, type ReactElement } from "react";
import * as monaco from "monaco-editor";
import { DiffEditor, Editor, loader } from "@monaco-editor/react";

import editorWorker from "monaco-editor/editor/editor.worker?worker";
import cssWorker from "monaco-editor/language/css/css.worker?worker";
import htmlWorker from "monaco-editor/language/html/html.worker?worker";
import jsonWorker from "monaco-editor/language/json/json.worker?worker";
import tsWorker from "monaco-editor/language/typescript/ts.worker?worker";

import {
  planning as planningApi,
  projects as projectsApi,
  verification as verificationApi,
} from "../../api/endpoints";
import type {
  FileDiff,
  GateResultView,
  ModuleDiffResponse,
  PreviewPromptResponse,
} from "../../api/types";
import { Badge, Button, Card, SafeMarkdown } from "../ui/primitives";
import { Tabs, type TabItem } from "../ui/primitives2";

// ============================================================================
// Monaco Local Loading & Environment Configuration (Rule U4: Zero CDN calls)
// ============================================================================

export const MONACO_LOADER_CONFIG = {
  monaco,
};

// Configure @monaco-editor/react to use pre-bundled local monaco instance
loader.config(MONACO_LOADER_CONFIG);

// Setup MonacoEnvironment for worker instantiation without CDN requests
if (typeof window !== "undefined") {
  (window as unknown as { MonacoEnvironment: unknown }).MonacoEnvironment = {
    getWorker(_: unknown, label: string) {
      if (label === "json") return new jsonWorker();
      if (label === "css" || label === "scss" || label === "less") return new cssWorker();
      if (label === "html" || label === "handlebars" || label === "razor") return new htmlWorker();
      if (label === "typescript" || label === "javascript") return new tsWorker();
      return new editorWorker();
    },
  };
}

// Setup window.matchMedia mock fallback for JSDOM / headless environments
if (typeof window !== "undefined" && !window.matchMedia) {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }),
  });
}

// Gladron Dark theme mapped from tokens.css
export const GLADRON_DARK_THEME: monaco.editor.IStandaloneThemeData = {
  base: "vs-dark",
  inherit: true,
  rules: [],
  colors: {
    "editor.background": "#0d1117",
    "editor.foreground": "#e6edf3",
    "editor.lineHighlightBackground": "#161b22",
    "editorLineNumber.foreground": "#8b949e",
    "editorLineNumber.activeForeground": "#e6edf3",
    "editor.selectionBackground": "#58a6ff33",
    "editor.inactiveSelectionBackground": "#58a6ff1a",
    "editorWidget.background": "#161b22",
    "editorWidget.border": "#30363d",
  },
};

try {
  monaco.editor.defineTheme("gladron-dark", GLADRON_DARK_THEME);
} catch {
  // Theme already defined or running in mock environment
}

// ============================================================================
// Language Extension Mapping
// ============================================================================

export function mapExtensionToLanguage(extOrPath: string): string {
  const raw = extOrPath.trim().toLowerCase();
  const ext = raw.includes(".") ? raw.slice(raw.lastIndexOf(".") + 1) : raw;
  switch (ext) {
    case "py":
      return "python";
    case "ts":
    case "tsx":
      return "typescript";
    case "js":
    case "jsx":
      return "javascript";
    case "md":
    case "markdown":
      return "markdown";
    case "json":
      return "json";
    case "toml":
      return "ini";
    case "yaml":
    case "yml":
      return "yaml";
    case "diff":
    case "patch":
      return "diff";
    case "css":
      return "css";
    case "html":
      return "html";
    case "sql":
      return "sql";
    default:
      if (
        [
          "python",
          "typescript",
          "javascript",
          "markdown",
          "json",
          "ini",
          "yaml",
          "diff",
          "css",
          "html",
          "sql",
        ].includes(raw)
      ) {
        return raw;
      }
      return "plaintext";
  }
}

// ============================================================================
// MonacoView Component
// ============================================================================

export interface MonacoViewProps {
  mode: "code" | "diff";
  original?: string | undefined;
  modified: string;
  language: string;
  revealLine?: number | undefined;
  ariaLabel: string;
  className?: string | undefined;
  height?: string | number | undefined;
}

const MAX_BYTES = 1024 * 1024; // 1 MB

export function MonacoView({
  mode,
  original,
  modified,
  language,
  revealLine,
  ariaLabel,
  className = "",
  height = "500px",
}: MonacoViewProps): ReactElement {
  const isTruncated =
    modified.length > MAX_BYTES ||
    (typeof original === "string" && original.length > MAX_BYTES);

  const displayModified = isTruncated ? modified.slice(0, MAX_BYTES) : modified;
  const displayOriginal =
    typeof original === "string"
      ? original.length > MAX_BYTES
        ? original.slice(0, MAX_BYTES)
        : original
      : undefined;

  const resolvedLanguage = mapExtensionToLanguage(language);

  const editorOptions: monaco.editor.IStandaloneEditorConstructionOptions = {
    readOnly: true,
    minimap: { enabled: false },
    scrollBeyondLastLine: false,
    fontSize: 13,
    lineNumbers: "on",
    automaticLayout: true,
  };

  const diffOptions: monaco.editor.IDiffEditorConstructionOptions = {
    readOnly: true,
    originalEditable: false,
    minimap: { enabled: false },
    scrollBeyondLastLine: false,
    fontSize: 13,
    lineNumbers: "on",
    automaticLayout: true,
  };

  const handleEditorMount = (editorInstance: monaco.editor.IStandaloneCodeEditor) => {
    if (revealLine && revealLine > 0) {
      editorInstance.revealLineInCenter(revealLine);
      editorInstance.setPosition({ lineNumber: revealLine, column: 1 });
    }
  };

  const handleDiffMount = (diffInstance: monaco.editor.IStandaloneDiffEditor) => {
    if (revealLine && revealLine > 0) {
      const modifiedEditor = diffInstance.getModifiedEditor();
      modifiedEditor.revealLineInCenter(revealLine);
      modifiedEditor.setPosition({ lineNumber: revealLine, column: 1 });
    }
  };

  return (
    <div
      role="region"
      aria-label={ariaLabel}
      className={`relative flex flex-col overflow-hidden rounded border border-border bg-[var(--color-bg)] ${className}`}
    >
      {isTruncated && (
        <div
          role="status"
          className="border-b border-warning/40 bg-warning/10 px-3 py-1.5 text-xs font-medium text-warning"
        >
          Content exceeds 1 MB and has been truncated for display
        </div>
      )}

      <div style={{ height }}>
        {mode === "diff" ? (
          <DiffEditor
            original={displayOriginal ?? ""}
            modified={displayModified}
            language={resolvedLanguage}
            theme="gladron-dark"
            options={diffOptions}
            height="100%"
            onMount={handleDiffMount}
          />
        ) : (
          <Editor
            value={displayModified}
            language={resolvedLanguage}
            theme="gladron-dark"
            options={editorOptions}
            height="100%"
            onMount={handleEditorMount}
          />
        )}
      </div>
    </div>
  );
}

// ============================================================================
// FindingsList Component
// ============================================================================

export interface FindingRow {
  gate: string;
  severity: string;
  rule_id: string;
  message: string;
  file?: string | null | undefined;
  line?: number | null | undefined;
}

export interface FindingsListProps {
  findings: FindingRow[];
  onJump: (file: string | null, line: number | null) => void;
  className?: string | undefined;
}

export function getSeverityRank(sev: string): number {
  const s = sev.toUpperCase();
  if (s === "CRITICAL" || s === "BLOCKER") return 4;
  if (s === "HIGH" || s === "ERROR") return 3;
  if (s === "MEDIUM" || s === "WARN" || s === "WARNING") return 2;
  if (s === "LOW" || s === "INFO") return 1;
  return 0;
}

export function formatSeverityBadge(sev: string): { icon: string; text: string; tone: "danger" | "warning" | "info" | "neutral" } {
  const s = sev.toUpperCase();
  if (s === "CRITICAL" || s === "BLOCKER" || s === "HIGH" || s === "ERROR") {
    return { icon: "✖", text: s, tone: "danger" };
  }
  if (s === "MEDIUM" || s === "WARN" || s === "WARNING") {
    return { icon: "⚠", text: s, tone: "warning" };
  }
  if (s === "LOW" || s === "INFO") {
    return { icon: "ℹ", text: s, tone: "info" };
  }
  return { icon: "○", text: s, tone: "neutral" };
}

export function FindingsList({
  findings,
  onJump,
  className = "",
}: FindingsListProps): ReactElement {
  const [selectedGate, setSelectedGate] = useState<string>("all");
  const [selectedSeverity, setSelectedSeverity] = useState<string>("all");
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});
  const [copied, setCopied] = useState<boolean>(false);

  // Available unique gates and severities
  const uniqueGates = Array.from(new Set(findings.map((f) => f.gate))).sort();
  const uniqueSeverities = Array.from(
    new Set(findings.map((f) => f.severity.toUpperCase()))
  ).sort((a, b) => getSeverityRank(b) - getSeverityRank(a));

  // Filter findings
  const filtered = findings.filter((f) => {
    if (selectedGate !== "all" && f.gate !== selectedGate) return false;
    if (selectedSeverity !== "all" && f.severity.toUpperCase() !== selectedSeverity)
      return false;
    return true;
  });

  // Group by file
  const grouped = new Map<string, FindingRow[]>();
  for (const f of filtered) {
    const fileKey = f.file ?? "General";
    if (!grouped.has(fileKey)) {
      grouped.set(fileKey, []);
    }
    grouped.get(fileKey)!.push(f);
  }

  // Sort each group by severity rank
  for (const group of grouped.values()) {
    group.sort((a, b) => getSeverityRank(b.severity) - getSeverityRank(a.severity));
  }

  const toggleGroup = (fileKey: string): void => {
    setCollapsedGroups((prev) => ({
      ...prev,
      [fileKey]: !prev[fileKey],
    }));
  };

  const handleCopyMarkdown = async (): Promise<void> => {
    const lines = [
      `### Findings (${filtered.length})`,
      "",
      ...filtered.map(
        (f) =>
          `- [${f.gate} ${f.severity.toUpperCase()}] \`${f.rule_id}\` at \`${
            f.file ?? "unspecified"
          }${f.line ? `:${f.line}` : ""}\`: ${f.message}`
      ),
    ];
    await navigator.clipboard.writeText(lines.join("\n"));
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className={`space-y-4 ${className}`}>
      {/* Header Controls: Filters & Copy */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/40 pb-3">
        <div className="flex flex-wrap items-center gap-2">
          {/* Gate Filter */}
          <label htmlFor="findings-gate-filter" className="text-xs font-semibold text-muted">
            Gate:
          </label>
          <select
            id="findings-gate-filter"
            value={selectedGate}
            onChange={(e) => setSelectedGate(e.target.value)}
            className="rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-xs text-foreground focus:outline-none"
          >
            <option value="all">All Gates</option>
            {uniqueGates.map((g) => (
              <option key={g} value={g}>
                {g}
              </option>
            ))}
          </select>

          {/* Severity Filter */}
          <label htmlFor="findings-severity-filter" className="ml-2 text-xs font-semibold text-muted">
            Severity:
          </label>
          <select
            id="findings-severity-filter"
            value={selectedSeverity}
            onChange={(e) => setSelectedSeverity(e.target.value)}
            className="rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-xs text-foreground focus:outline-none"
          >
            <option value="all">All Severities</option>
            {uniqueSeverities.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </div>

        <Button
          variant="secondary"
          size="sm"
          onClick={() => {
            void handleCopyMarkdown();
          }}
        >
          {copied ? "Copied markdown!" : "Copy as Markdown"}
        </Button>
      </div>

      {/* Findings Groups */}
      {filtered.length === 0 ? (
        <p className="py-6 text-center text-xs text-muted">No findings matching criteria.</p>
      ) : (
        <div className="space-y-3">
          {Array.from(grouped.entries()).map(([fileKey, rows]) => {
            const isCollapsed = collapsedGroups[fileKey] === true;

            return (
              <div
                key={fileKey}
                className="overflow-hidden rounded border border-border bg-[var(--color-surface)]"
              >
                {/* Group Header */}
                <button
                  type="button"
                  onClick={() => toggleGroup(fileKey)}
                  aria-expanded={!isCollapsed}
                  aria-label={`Toggle findings for ${fileKey}`}
                  className="flex w-full items-center justify-between px-3 py-2 text-left text-xs font-semibold hover:bg-[var(--color-surface-hover)] focus:outline-none"
                >
                  <span className="font-mono text-foreground">{fileKey}</span>
                  <span className="text-muted">
                    {rows.length} {rows.length === 1 ? "finding" : "findings"}{" "}
                    {isCollapsed ? "▼" : "▲"}
                  </span>
                </button>

                {/* Group Rows */}
                {!isCollapsed && (
                  <ul className="divide-y divide-border/20 border-t border-border/40">
                    {rows.map((f, i) => {
                      const sevBadge = formatSeverityBadge(f.severity);

                      return (
                        <li
                          key={i}
                          className="flex flex-wrap items-start justify-between gap-3 p-3 text-xs"
                        >
                          <div className="space-y-1">
                            <div className="flex items-center gap-2">
                              <Badge tone="neutral">[{f.gate}]</Badge>
                              <Badge tone={sevBadge.tone}>
                                {sevBadge.icon} {sevBadge.text}
                              </Badge>
                              <span className="font-mono font-semibold text-primary">
                                {f.rule_id}
                              </span>
                            </div>
                            <p className="text-foreground">{f.message}</p>
                          </div>

                          {/* Jump to File:Line button */}
                          <button
                            type="button"
                            onClick={() => onJump(f.file ?? null, f.line ?? null)}
                            aria-label={`Jump to ${f.file ?? "file"}:${f.line ?? 1}`}
                            className="shrink-0 font-mono text-xs text-accent underline hover:text-accent/80 focus:outline-none"
                          >
                            {f.file ?? "file"}
                            {typeof f.line === "number" ? `:${f.line}` : ""}
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ============================================================================
// Inspector Component
// ============================================================================

export type InspectorTabId = "prompt" | "diff" | "findings" | "report";

export interface InspectorProps {
  projectId: string;
  moduleId: string;
  attemptId?: string | undefined;
  initialTab?: InspectorTabId | undefined;
  className?: string | undefined;
}

export function Inspector({
  projectId,
  moduleId,
  attemptId,
  initialTab = "prompt",
  className = "",
}: InspectorProps): ReactElement {
  const [activeTab, setActiveTab] = useState<InspectorTabId>(initialTab);

  // Prompt state
  const [promptLevel, setPromptLevel] = useState<number>(1);
  const [promptData, setPromptData] = useState<PreviewPromptResponse | null>(null);
  const [promptLoading, setPromptLoading] = useState<boolean>(false);
  const [promptError, setPromptError] = useState<string | null>(null);

  // Diff state
  const [diffPickerA, setDiffPickerA] = useState<string>("checkpoint");
  const [diffPickerB, setDiffPickerB] = useState<string>(attemptId ?? "latest");
  const [diffData, setDiffData] = useState<ModuleDiffResponse | null>(null);
  const [selectedFileIndex, setSelectedFileIndex] = useState<number>(0);
  const [diffLoading, setDiffLoading] = useState<boolean>(false);
  const [diffError, setDiffError] = useState<string | null>(null);
  const [revealLine, setRevealLine] = useState<number | undefined>(undefined);

  // Findings state
  const [findingsData, setFindingsData] = useState<FindingRow[]>([]);
  const [findingsLoading, setFindingsLoading] = useState<boolean>(false);
  const [findingsError, setFindingsError] = useState<string | null>(null);

  // Report state
  const [reportText, setReportText] = useState<string>("");
  const [reportLoading, setReportLoading] = useState<boolean>(false);
  const [reportError, setReportError] = useState<string | null>(null);

  // 1. Load Prompt
  const fetchPrompt = useCallback(async (): Promise<void> => {
    setPromptLoading(true);
    setPromptError(null);
    try {
      const res = await planningApi.previewPrompt(
        projectId,
        moduleId,
        undefined,
        promptLevel
      );
      setPromptData(res);
    } catch (err: unknown) {
      setPromptError(
        err instanceof Error ? err.message : "Failed to load attempt prompt"
      );
    } finally {
      setPromptLoading(false);
    }
  }, [projectId, moduleId, promptLevel]);

  // 2. Load Diff
  const fetchDiff = useCallback(async (): Promise<void> => {
    setDiffLoading(true);
    setDiffError(null);
    try {
      const res = await projectsApi.diff(projectId, moduleId);
      setDiffData(res);
    } catch (err: unknown) {
      setDiffError(
        err instanceof Error ? err.message : "Failed to load module diff"
      );
    } finally {
      setDiffLoading(false);
    }
  }, [projectId, moduleId]);

  // 3. Load Findings
  const fetchFindings = useCallback(async (): Promise<void> => {
    if (!attemptId) return;
    setFindingsLoading(true);
    setFindingsError(null);
    try {
      const gates: GateResultView[] = await verificationApi.gates(attemptId);
      const rows: FindingRow[] = [];
      for (const g of gates) {
        if (Array.isArray(g.findings_json)) {
          for (const item of g.findings_json) {
            rows.push({
              gate: g.gate,
              severity: typeof item["severity"] === "string" ? item["severity"] : "HIGH",
              rule_id: typeof item["rule_id"] === "string" ? item["rule_id"] : "UNKNOWN_RULE",
              message: typeof item["message"] === "string" ? item["message"] : "",
              file: typeof item["file"] === "string" ? item["file"] : null,
              line: typeof item["line"] === "number" ? item["line"] : null,
            });
          }
        }
      }
      setFindingsData(rows);
    } catch (err: unknown) {
      setFindingsError(
        err instanceof Error ? err.message : "Failed to load verification findings"
      );
    } finally {
      setFindingsLoading(false);
    }
  }, [attemptId]);

  // 4. Load Report
  const fetchReport = useCallback(async (): Promise<void> => {
    if (!attemptId) return;
    setReportLoading(true);
    setReportError(null);
    try {
      const res = await verificationApi.report(attemptId);
      setReportText(res.report);
    } catch (err: unknown) {
      setReportError(
        err instanceof Error ? err.message : "Failed to load verification report"
      );
    } finally {
      setReportLoading(false);
    }
  }, [attemptId]);

  // Fetch when tab becomes active via deferred microtask to avoid cascading synchronous render
  useEffect(() => {
    const timer = setTimeout(() => {
      if (activeTab === "prompt") {
        void fetchPrompt();
      } else if (activeTab === "diff") {
        void fetchDiff();
      } else if (activeTab === "findings") {
        void fetchFindings();
      } else if (activeTab === "report") {
        void fetchReport();
      }
    }, 0);

    return () => {
      clearTimeout(timer);
    };
  }, [activeTab, fetchPrompt, fetchDiff, fetchFindings, fetchReport]);

  const handleJump = (file: string | null, line: number | null): void => {
    setActiveTab("diff");
    if (line) {
      setRevealLine(line);
    }
    if (file && diffData?.files) {
      const idx = diffData.files.findIndex((f) => f.path === file);
      if (idx >= 0) {
        setSelectedFileIndex(idx);
      }
    }
  };

  const tabs: TabItem[] = [
    { id: "prompt", label: "Prompt" },
    { id: "diff", label: "Diff" },
    { id: "findings", label: "Findings", badge: findingsData.length },
    { id: "report", label: "Report" },
  ];

  return (
    <Card className={`flex flex-col p-5 ${className}`}>
      <div className="mb-4 flex items-center justify-between border-b border-border/40 pb-3">
        <h2 className="text-base font-semibold text-foreground">
          Module Inspector
        </h2>
        <span className="font-mono text-xs text-muted">
          Module: {moduleId} {attemptId ? `| Attempt: ${attemptId}` : ""}
        </span>
      </div>

      <Tabs
        tabs={tabs}
        activeId={activeTab}
        onChange={(id) => setActiveTab(id as InspectorTabId)}
      >
        {/* ================================================================= */}
        {/* Tab 1: Prompt */}
        {/* ================================================================= */}
        {activeTab === "prompt" && (
          <div className="space-y-4 pt-3">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <label
                  htmlFor="prompt-level-select"
                  className="text-xs font-semibold text-muted"
                >
                  Ladder Level:
                </label>
                <select
                  id="prompt-level-select"
                  value={promptLevel}
                  onChange={(e) => setPromptLevel(Number(e.target.value))}
                  className="rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-xs text-foreground focus:outline-none"
                >
                  {[1, 2, 3, 4, 5].map((lvl) => (
                    <option key={lvl} value={lvl}>
                      Level {lvl}
                    </option>
                  ))}
                </select>

                {promptLevel > 1 && (
                  <Badge tone="warning">PREVIEW</Badge>
                )}
              </div>

              {promptData && (
                <div className="flex items-center gap-3 text-xs text-muted">
                  <span className="font-medium text-foreground">
                    {promptData.tokens} tokens
                  </span>
                  <span className="font-mono">
                    SHA: {promptData.sha256.slice(0, 10)}…
                  </span>
                </div>
              )}
            </div>

            {promptData?.truncated_sections &&
              promptData.truncated_sections.length > 0 && (
                <div className="rounded border border-warning/40 bg-warning/10 p-2 text-xs text-warning">
                  <span className="font-semibold">Truncated sections: </span>
                  {promptData.truncated_sections.join(", ")}
                </div>
              )}

            {promptError && (
              <div
                role="alert"
                className="flex items-center justify-between gap-3 rounded border border-danger/40 bg-danger/10 p-3 text-xs text-danger"
              >
                <span>{promptError}</span>
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => {
                    void fetchPrompt();
                  }}
                >
                  Retry
                </Button>
              </div>
            )}

            {promptLoading ? (
              <div className="p-8 text-center text-xs text-muted">
                Loading prompt preview...
              </div>
            ) : promptData ? (
              <MonacoView
                mode="code"
                modified={promptData.text}
                language="markdown"
                ariaLabel="Attempt prompt markdown"
                height="550px"
              />
            ) : null}
          </div>
        )}

        {/* ================================================================= */}
        {/* Tab 2: Diff */}
        {/* ================================================================= */}
        {activeTab === "diff" && (
          <div className="space-y-4 pt-3">
            {/* Diff Pickers & File selector */}
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-xs">
                <span className="font-semibold text-muted">Compare:</span>
                <select
                  value={diffPickerA}
                  onChange={(e) => setDiffPickerA(e.target.value)}
                  aria-label="Diff Base"
                  className="rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-xs text-foreground focus:outline-none"
                >
                  <option value="checkpoint">checkpoint</option>
                  {attemptId && <option value={attemptId}>{attemptId}</option>}
                </select>

                <span className="text-muted">vs</span>

                <select
                  value={diffPickerB}
                  onChange={(e) => setDiffPickerB(e.target.value)}
                  aria-label="Diff Target"
                  className="rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-xs text-foreground focus:outline-none"
                >
                  <option value={attemptId ?? "latest"}>
                    {attemptId ?? "latest"}
                  </option>
                </select>
              </div>

              {diffData?.files && diffData.files.length > 1 && (
                <div className="flex items-center gap-2 text-xs">
                  <span className="font-semibold text-muted">File:</span>
                  <select
                    value={selectedFileIndex}
                    onChange={(e) => setSelectedFileIndex(Number(e.target.value))}
                    className="rounded border border-border bg-[var(--color-surface)] px-2 py-1 text-xs text-foreground focus:outline-none"
                  >
                    {diffData.files.map((f, i) => (
                      <option key={f.path} value={i}>
                        {f.path}
                      </option>
                    ))}
                  </select>
                </div>
              )}
            </div>

            {diffError && (
              <div
                role="alert"
                className="flex items-center justify-between gap-3 rounded border border-danger/40 bg-danger/10 p-3 text-xs text-danger"
              >
                <span>{diffError}</span>
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => {
                    void fetchDiff();
                  }}
                >
                  Retry
                </Button>
              </div>
            )}

            {diffLoading ? (
              <div className="p-8 text-center text-xs text-muted">
                Loading module diff...
              </div>
            ) : diffData?.files && diffData.files.length > 0 ? (
              (() => {
                const activeFile: FileDiff | undefined = diffData.files[selectedFileIndex] ?? diffData.files[0];
                if (!activeFile) return null;

                const hasOriginal = typeof activeFile.old_content === "string";
                const hasModified = typeof activeFile.new_content === "string";

                if (hasOriginal || hasModified) {
                  return (
                    <MonacoView
                      mode="diff"
                      original={activeFile.old_content ?? ""}
                      modified={activeFile.new_content ?? ""}
                      language={mapExtensionToLanguage(activeFile.path)}
                      revealLine={revealLine}
                      ariaLabel={`Diff for ${activeFile.path}`}
                      height="550px"
                    />
                  );
                }

                // If only unified patch is available
                return (
                  <figure className="space-y-2">
                    <figcaption className="text-xs text-muted">
                      Showing unified diff patch
                    </figcaption>
                    <MonacoView
                      mode="code"
                      modified=""
                      language="diff"
                      revealLine={revealLine}
                      ariaLabel="Unified diff patch"
                      height="550px"
                    />
                  </figure>
                );
              })()
            ) : !diffLoading && !diffError ? (
              <p className="py-8 text-center text-xs text-muted">
                No changed files found for this attempt.
              </p>
            ) : null}
          </div>
        )}

        {/* ================================================================= */}
        {/* Tab 3: Findings */}
        {/* ================================================================= */}
        {activeTab === "findings" && (
          <div className="space-y-4 pt-3">
            {findingsError && (
              <div
                role="alert"
                className="flex items-center justify-between gap-3 rounded border border-danger/40 bg-danger/10 p-3 text-xs text-danger"
              >
                <span>{findingsError}</span>
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => {
                    void fetchFindings();
                  }}
                >
                  Retry
                </Button>
              </div>
            )}

            {findingsLoading ? (
              <div className="p-8 text-center text-xs text-muted">
                Loading verification findings...
              </div>
            ) : (
              <FindingsList findings={findingsData} onJump={handleJump} />
            )}
          </div>
        )}

        {/* ================================================================= */}
        {/* Tab 4: Report */}
        {/* ================================================================= */}
        {activeTab === "report" && (
          <div className="space-y-4 pt-3">
            {reportError && (
              <div
                role="alert"
                className="flex items-center justify-between gap-3 rounded border border-danger/40 bg-danger/10 p-3 text-xs text-danger"
              >
                <span>{reportError}</span>
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => {
                    void fetchReport();
                  }}
                >
                  Retry
                </Button>
              </div>
            )}

            {reportLoading ? (
              <div className="p-8 text-center text-xs text-muted">
                Loading attempt report...
              </div>
            ) : reportText ? (
              <div className="prose prose-invert max-w-none rounded border border-border bg-[var(--color-surface)] p-5 text-xs text-foreground">
                <SafeMarkdown source={reportText} />
              </div>
            ) : (
              <p className="py-8 text-center text-xs text-muted">
                No attempt report generated yet.
              </p>
            )}
          </div>
        )}
      </Tabs>
    </Card>
  );
}
