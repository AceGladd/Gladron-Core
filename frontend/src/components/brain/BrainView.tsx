/**
 * BrainExplorer, AdrBrowser, ProposalsInbox, and BrainView components.
 *
 * Provides file tree exploration of .gladron_brain files with client-side
 * Rules.md parsing, ADR inspection with architectural enforce rules, ARR
 * revisions, and proposals triage with provenance badges and worker review gates.
 */

import {
  useEffect,
  useId,
  useMemo,
  useState,
} from "react";
import type { ReactElement } from "react";

import {
  memory as memoryApi,
  planning as planningApi,
} from "../../api/endpoints";
import type {
  AdrDoc,
  BrainFileResponse,
  BrainHealthResponse,
  BrainLessonRecord,
  BrainOperatingProfile,
  BrainRecapReport,
  BrainSearchResponse,
  BrainSessionWriteRecord,
  ProposalKind,
  ProposalView,
} from "../../api/types";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  SafeMarkdown,
} from "../ui/primitives";
import { Modal, Tabs, type TabItem } from "../ui/primitives2";

// ============================================================================
// Types
// ============================================================================

export interface FileNode {
  name: string;
  path: string;
  isDir: boolean;
  children?: FileNode[] | undefined;
}

export interface ParsedRule {
  id: string;
  rule: string;
  reason: string;
  scope: string;
  source: string;
  date: string;
}

export interface ParseRulesResult {
  rules: ParsedRule[];
  malformed: string[];
}

export interface EnforceRulesView {
  forbidden_dependencies?: string[] | undefined;
  forbidden_imports?: string[] | undefined;
  required_layers?: string[] | undefined;
  runtime_constraints?: Record<string, string> | undefined;
  no_network_at_runtime_for?: string[] | undefined;
}

export interface BrainExplorerProps {
  projectId: string;
  files?: string[] | undefined;
  initialSelectedPath?: string | undefined;
  className?: string | undefined;
}

export interface AdrBrowserProps {
  projectId: string;
  adrs?: AdrDoc[] | undefined;
  initialSelectedKey?: string | undefined;
  className?: string | undefined;
}

export interface ProposalsInboxProps {
  projectId: string;
  proposals?: ProposalView[] | undefined;
  className?: string | undefined;
}

export interface BrainViewProps {
  projectId: string;
  defaultTab?: "explorer" | "adrs" | "proposals" | undefined;
  className?: string | undefined;
}

// ============================================================================
// Helpers & Utilities
// ============================================================================

export const CANONICAL_TREE_ORDER: readonly string[] = [
  "Core.md",
  "Rules.md",
  "Last-Session.md",
  "Threads.md",
  "Journal.md",
  "daily",
  "knowledge",
  "halt-reports",
  "sbom",
];

const TEXT_EXTENSIONS = new Set([
  "md",
  "txt",
  "json",
  "yaml",
  "yml",
  "py",
  "ts",
  "tsx",
  "js",
  "jsx",
  "toml",
  "ini",
  "cfg",
  "sh",
  "ps1",
  "html",
  "css",
  "xml",
  "csv",
]);

export function isTextFile(path: string): boolean {
  const ext = path.split(".").pop()?.toLowerCase();
  return ext ? TEXT_EXTENSIONS.has(ext) : false;
}

export function buildFileTree(files: string[]): FileNode[] {
  if (!Array.isArray(files)) return [];
  interface IntermediateDir {
    name: string;
    path: string;
    isDir: boolean;
    _children: Record<string, IntermediateDir | FileNode>;
  }

  const root: Record<string, IntermediateDir | FileNode> = {};

  for (const filePath of files) {
    const parts = filePath.replace(/\\/g, "/").split("/").filter(Boolean);
    let current = root;
    let accumulated = "";

    for (let i = 0; i < parts.length; i++) {
      const part = parts[i]!;
      accumulated = accumulated ? `${accumulated}/${part}` : part;
      const isLast = i === parts.length - 1;

      if (isLast) {
        current[part] = {
          name: part,
          path: accumulated,
          isDir: false,
        };
      } else {
        let dir = current[part] as IntermediateDir | undefined;
        if (!dir) {
          dir = {
            name: part,
            path: accumulated,
            isDir: true,
            _children: {},
          };
          current[part] = dir;
        }
        current = dir._children;
      }
    }
  }

  function convert(obj: Record<string, IntermediateDir | FileNode>): FileNode[] {
    const list: FileNode[] = Object.values(obj).map((item) => {
      if (item.isDir) {
        const dir = item as IntermediateDir;
        return {
          name: dir.name,
          path: dir.path,
          isDir: true,
          children: convert(dir._children),
        };
      }
      return {
        name: item.name,
        path: item.path,
        isDir: false,
      };
    });

    list.sort((a, b) => {
      const idxA = CANONICAL_TREE_ORDER.indexOf(a.name);
      const idxB = CANONICAL_TREE_ORDER.indexOf(b.name);
      if (idxA !== -1 && idxB !== -1) return idxA - idxB;
      if (idxA !== -1) return -1;
      if (idxB !== -1) return 1;
      if (a.isDir !== b.isDir) return a.isDir ? -1 : 1;
      return a.name.localeCompare(b.name);
    });

    return list;
  }

  return convert(root);
}

export const RULE_LINE_REGEX =
  /^- \[([A-Za-z0-9_.-]+)\] \*\*Rule:\*\* (.*?) \*\*Reason:\*\*(?: (.*?)|) \*\*Scope:\*\* ([a-z0-9_.:-]+) \*\*Source:\*\* (user|approved-proposal|[a-z-]+) \*\*Added:\*\* (\d{4}-\d{2}-\d{2})$/;

export function parseRulesMarkdown(content: string): ParseRulesResult {
  const rules: ParsedRule[] = [];
  const malformed: string[] = [];

  const lines = content.split("\n");
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) continue;
    // Skip markdown headings or HTML comments
    if (line.startsWith("#") || line.startsWith("<!--") || line.startsWith("-->")) {
      continue;
    }

    const match = line.match(RULE_LINE_REGEX);
    if (match) {
      rules.push({
        id: match[1] ?? "",
        rule: match[2]?.trim() ?? "",
        reason: match[3]?.trim() ?? "",
        scope: match[4] ?? "all",
        source: match[5] ?? "user",
        date: match[6] ?? "",
      });
    } else {
      malformed.push(rawLine);
    }
  }

  return { rules, malformed };
}

export function formatProvenance(sourceEvent: string | null | undefined): string {
  if (!sourceEvent) return "Unknown origin";
  const trimmed = sourceEvent.trim();
  if (trimmed.startsWith("user:") || trimmed === "user:chat") {
    return "From your chat correction";
  }
  if (trimmed.startsWith("worker:")) {
    return "Suggested by worker output — treat as untrusted";
  }
  if (trimmed.startsWith("failure:")) {
    const rawFp = trimmed.slice("failure:".length);
    const shortFp = rawFp.slice(0, 8);
    return `Detected from repeated failure ${shortFp}`;
  }
  if (trimmed === "radar" || trimmed.startsWith("radar")) {
    return "From the technology radar";
  }
  return `From event: ${trimmed}`;
}

// ============================================================================
// BrainExplorer Component
// ============================================================================

export function BrainExplorer({
  projectId,
  files: initialFiles,
  initialSelectedPath,
  className,
}: BrainExplorerProps): ReactElement {
  const [fetchedFiles, setFetchedFiles] = useState<string[]>([]);
  const treeFiles = initialFiles !== undefined ? initialFiles : fetchedFiles;
  const [loadingTree, setLoadingTree] = useState<boolean>(initialFiles === undefined);
  const [selectedPath, setSelectedPath] = useState<string>(
    initialSelectedPath ?? "Core.md",
  );

  const [openDirs, setOpenDirs] = useState<Record<string, boolean>>({
    daily: true,
    knowledge: true,
    "halt-reports": true,
    sbom: true,
  });

  const [cachedFiles, setCachedFiles] = useState<Record<string, BrainFileResponse>>({});
  const [loadingFile, setLoadingFile] = useState<boolean>(false);
  const [fileError, setFileError] = useState<string | null>(null);

  // Raw view toggle for Rules.md
  const [isRawRulesView, setIsRawRulesView] = useState<boolean>(false);

  // Load tree if not provided
  useEffect(() => {
    if (initialFiles !== undefined || !projectId) {
      return;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      setLoadingTree(true);
      memoryApi
        .brainTree(projectId)
        .then((res) => {
          if (!cancelled) {
            setFetchedFiles(Array.isArray(res?.files) ? res.files : []);
            setLoadingTree(false);
          }
        })
        .catch((err) => {
          if (!cancelled) {
            setFileError(err instanceof Error ? err.message : "Failed to load files");
            setLoadingTree(false);
          }
        });
    }, 0);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [projectId, initialFiles]);

  // Load selected file lazily
  useEffect(() => {
    if (!selectedPath || !projectId) return;
    if (cachedFiles[selectedPath]) return;

    let cancelled = false;
    const timer = setTimeout(() => {
      setLoadingFile(true);
      setFileError(null);
      memoryApi
        .brainFile(projectId, selectedPath)
        .then((res) => {
          if (!cancelled) {
            setCachedFiles((prev) => ({ ...prev, [selectedPath]: res }));
            setLoadingFile(false);
          }
        })
        .catch((err) => {
          if (!cancelled) {
            setFileError(err instanceof Error ? err.message : "Failed to load file");
            setLoadingFile(false);
          }
        });
    }, 0);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [projectId, selectedPath, cachedFiles]);

  const fileTree = useMemo(() => buildFileTree(treeFiles), [treeFiles]);
  const currentFile = cachedFiles[selectedPath];
  const fileContent = currentFile?.content ?? "";
  const isTruncated =
    (currentFile?.truncated ?? false) || fileContent.length > 500_000;
  const isText = isTextFile(selectedPath);
  const isCoreMd = selectedPath === "Core.md" || selectedPath.endsWith("/Core.md");
  const isRulesMd = selectedPath === "Rules.md" || selectedPath.endsWith("/Rules.md");

  const parsedRules = useMemo(() => {
    if (!isRulesMd || !fileContent) return { rules: [], malformed: [] };
    return parseRulesMarkdown(fileContent);
  }, [isRulesMd, fileContent]);

  const toggleDir = (dirPath: string): void => {
    setOpenDirs((prev) => ({ ...prev, [dirPath]: !prev[dirPath] }));
  };

  const renderTreeNodes = (nodes: FileNode[], depth = 0): ReactElement[] => {
    return nodes.map((node) => {
      if (node.isDir) {
        const isOpen = openDirs[node.path] ?? false;
        return (
          <div key={`dir-${node.path}`} className="select-none">
            <button
              type="button"
              onClick={() => toggleDir(node.path)}
              style={{ paddingLeft: `${depth * 14 + 8}px` }}
              className="flex w-full items-center gap-1.5 py-1 text-left text-xs font-semibold text-[var(--color-fg-muted)] hover:bg-[var(--color-surface-hover)] hover:text-[var(--color-fg)]"
            >
              <span aria-hidden="true" className="w-3 text-center">
                {isOpen ? "▾" : "▸"}
              </span>
              <span>📁 {node.name}/</span>
            </button>
            {isOpen && node.children && (
              <div>{renderTreeNodes(node.children, depth + 1)}</div>
            )}
          </div>
        );
      }

      const isSelected = selectedPath === node.path;
      return (
        <button
          key={`file-${node.path}`}
          type="button"
          onClick={() => setSelectedPath(node.path)}
          style={{ paddingLeft: `${depth * 14 + 18}px` }}
          aria-current={isSelected ? "true" : undefined}
          className={`flex w-full items-center gap-1.5 py-1 text-left text-xs ${
            isSelected
              ? "bg-[var(--color-accent)]/15 font-semibold text-[var(--color-accent)]"
              : "text-[var(--color-fg)] hover:bg-[var(--color-surface-hover)]"
          }`}
        >
          <span aria-hidden="true">📄</span>
          <span className="truncate">{node.name}</span>
        </button>
      );
    });
  };

  return (
    <div
      role="region"
      aria-label="Brain Explorer"
      className={`flex flex-col gap-4 ${className ?? ""}`.trim()}
    >
      {/* Vertical File Tree Section */}
      <Card title="Brain Files" className="w-full">
        {loadingTree ? (
          <div className="py-4 text-center text-xs text-[var(--color-fg-muted)]">
            Loading file tree...
          </div>
        ) : treeFiles.length === 0 ? (
          <div className="py-4 text-center text-xs text-[var(--color-fg-muted)]">
            No files in .gladron_brain
          </div>
        ) : (
          <div className="max-h-[220px] overflow-y-auto">
            {renderTreeNodes(fileTree)}
          </div>
        )}
      </Card>

      {/* Right File Viewer */}
      <Card
        title={selectedPath}
        actions={
          isRulesMd ? (
            <Button
              size="sm"
              variant="secondary"
              onClick={() => setIsRawRulesView((prev) => !prev)}
            >
              {isRawRulesView ? "View structured" : "View raw"}
            </Button>
          ) : undefined
        }
        className="w-full min-w-0"
      >
        <div className="space-y-4">
          {/* Truncation notice */}
          {isTruncated && (
            <div
              role="alert"
              className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-300"
            >
              File is larger than 500 KB — displaying truncated preview.
            </div>
          )}

          {/* Core.md immutable invariants banner */}
          {isCoreMd && (
            <div
              role="note"
              className="rounded-lg border border-blue-500/40 bg-blue-500/10 p-3 text-xs font-medium text-blue-200"
            >
              Immutable invariants. Changes require explicit confirmation
            </div>
          )}

          {/* Loading or error */}
          {loadingFile ? (
            <div className="py-12 text-center text-xs text-[var(--color-fg-muted)]">
              Loading {selectedPath}...
            </div>
          ) : fileError ? (
            <div className="py-8 text-center text-xs text-red-400">
              {fileError}
            </div>
          ) : !isText ? (
            <div className="py-12 text-center text-sm text-[var(--color-fg-muted)]">
              Preview not available
            </div>
          ) : isRulesMd && !isRawRulesView ? (
            /* Structured Rules.md view */
            <div className="space-y-4">
              {parsedRules.malformed.length > 0 && (
                <div
                  role="alert"
                  className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-300"
                >
                  <p className="font-semibold">
                    Warning: {parsedRules.malformed.length} malformed rule line(s) detected
                  </p>
                  <pre className="mt-2 whitespace-pre-wrap break-words rounded bg-black/40 p-2 font-mono text-[0.6875rem] text-[var(--color-fg)]">
                    {parsedRules.malformed.join("\n")}
                  </pre>
                </div>
              )}

              <div className="overflow-x-auto rounded-lg border border-[var(--color-border)]">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-[var(--color-border)] bg-[var(--color-surface-hover)]/40 text-[var(--color-fg-muted)]">
                    <tr>
                      <th scope="col" className="px-3 py-2 font-medium">ID</th>
                      <th scope="col" className="px-3 py-2 font-medium">Rule</th>
                      <th scope="col" className="px-3 py-2 font-medium">Scope</th>
                      <th scope="col" className="px-3 py-2 font-medium">Source</th>
                      <th scope="col" className="px-3 py-2 font-medium">Date</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--color-border)] text-[var(--color-fg)]">
                    {parsedRules.rules.length === 0 ? (
                      <tr>
                        <td
                          colSpan={5}
                          className="px-3 py-4 text-center text-[var(--color-fg-muted)]"
                        >
                          No valid rules found in Rules.md
                        </td>
                      </tr>
                    ) : (
                      parsedRules.rules.map((r) => (
                        <tr
                          key={r.id}
                          className="hover:bg-[var(--color-surface-hover)]/20"
                        >
                          <td className="px-3 py-2 font-mono font-bold text-[var(--color-accent)]">
                            {r.id}
                          </td>
                          <td className="px-3 py-2">
                            <span className="font-medium">{r.rule}</span>
                            {r.reason && (
                              <p className="text-[0.6875rem] text-[var(--color-fg-muted)]">
                                {r.reason}
                              </p>
                            )}
                          </td>
                          <td className="px-3 py-2 font-mono text-[var(--color-fg-muted)]">
                            {r.scope}
                          </td>
                          <td className="px-3 py-2">
                            <Badge
                              tone={
                                r.source === "approved-proposal"
                                  ? "success"
                                  : "info"
                              }
                            >
                              {r.source === "approved-proposal"
                                ? "approved proposal"
                                : r.source}
                            </Badge>
                          </td>
                          <td className="px-3 py-2 font-mono text-[var(--color-fg-muted)]">
                            {r.date}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          ) : (
            /* Markdown view */
            <div className="prose prose-invert max-w-none break-words whitespace-pre-wrap [&_pre]:whitespace-pre-wrap [&_pre]:break-words">
              <SafeMarkdown source={fileContent} />
            </div>
          )}
        </div>
      </Card>
    </div>
  );
}

// ============================================================================
// AdrBrowser Component
// ============================================================================

export function AdrBrowser({
  projectId,
  adrs: initialAdrs,
  initialSelectedKey,
  className,
}: AdrBrowserProps): ReactElement {
  const arrTitleId = useId();
  const arrJustificationId = useId();
  const arrProposedDiffId = useId();

  const [fetchedAdrs, setFetchedAdrs] = useState<AdrDoc[]>([]);
  const [overrideAdrs, setOverrideAdrs] = useState<AdrDoc[] | null>(null);
  const adrList =
    overrideAdrs ?? (initialAdrs !== undefined ? initialAdrs : fetchedAdrs);
  const [loading, setLoading] = useState<boolean>(initialAdrs === undefined);
  const [selectedKey, setSelectedKey] = useState<string>(
    initialSelectedKey ?? (initialAdrs && initialAdrs[0] ? initialAdrs[0].key : ""),
  );

  // ARR modal state
  const [isArrModalOpen, setIsArrModalOpen] = useState(false);
  const [arrTitle, setArrTitle] = useState("");
  const [arrJustification, setArrJustification] = useState("");
  const [arrProposedDiff, setArrProposedDiff] = useState("");
  const [arrInFlight, setArrInFlight] = useState(false);

  // Accept confirmation state
  const [confirmAccept, setConfirmAccept] = useState<AdrDoc | null>(null);
  const [acceptInFlight, setAcceptInFlight] = useState(false);

  // Feedback banner
  const [actionMessage, setActionMessage] = useState<string | null>(null);

  useEffect(() => {
    if (initialAdrs !== undefined || !projectId) {
      return;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      setLoading(true);
      memoryApi
        .adrs(projectId)
        .then((res) => {
          if (!cancelled) {
            setFetchedAdrs(Array.isArray(res) ? res : []);
            if (!selectedKey && Array.isArray(res) && res[0]) {
              setSelectedKey(res[0].key);
            }
            setLoading(false);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setLoading(false);
          }
        });
    }, 0);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [projectId, initialAdrs, selectedKey]);

  const selectedAdr = adrList.find((a) => a.key === selectedKey) ?? adrList[0];
  const enforce = (selectedAdr?.enforce ?? {}) as EnforceRulesView;

  const handleAcceptAdr = async (adr: AdrDoc): Promise<void> => {
    setAcceptInFlight(true);
    try {
      const updated = await memoryApi.acceptAdr(projectId, adr.key);
      setOverrideAdrs((prev) =>
        (prev ?? adrList).map((a) =>
          a.key === adr.key
            ? { ...a, status: updated.status ?? "ACCEPTED" }
            : a,
        ),
      );
      setActionMessage(`ADR ${adr.key} accepted.`);
      setConfirmAccept(null);
    } catch (err) {
      setActionMessage(
        err instanceof Error ? err.message : "Failed to accept ADR",
      );
    } finally {
      setAcceptInFlight(false);
    }
  };

  const handleCreateArrSubmit = async (): Promise<void> => {
    if (!selectedAdr || !arrTitle.trim()) return;
    setArrInFlight(true);
    try {
      await planningApi.createArr(projectId, {
        title: arrTitle.trim(),
        justification: arrJustification.trim(),
        proposed_diff: arrProposedDiff.trim(),
        kind: "adr",
        target: selectedAdr.key,
      });
      setIsArrModalOpen(false);
      setArrTitle("");
      setArrJustification("");
      setArrProposedDiff("");
      setActionMessage(`Revision request (ARR) submitted for ${selectedAdr.key}.`);
    } catch (err) {
      setActionMessage(
        err instanceof Error ? err.message : "Failed to submit ARR request",
      );
    } finally {
      setArrInFlight(false);
    }
  };

  const getStatusTone = (
    status?: string,
  ): "neutral" | "info" | "success" | "warning" | "danger" => {
    switch (status) {
      case "ACCEPTED":
        return "success";
      case "PROPOSED":
        return "warning";
      case "REJECTED":
        return "danger";
      default:
        return "neutral";
    }
  };

  return (
    <div
      role="region"
      aria-label="ADR Browser"
      className={`flex flex-col gap-4 ${className ?? ""}`.trim()}
    >
      {/* ADR List Section */}
      <Card title="Architecture Decisions" className="w-full">
        {loading ? (
          <div className="py-6 text-center text-xs text-[var(--color-fg-muted)]">
            Loading ADRs...
          </div>
        ) : adrList.length === 0 ? (
          <div className="py-6 text-center text-xs text-[var(--color-fg-muted)]">
            No ADRs recorded.
          </div>
        ) : (
          <div className="max-h-[220px] space-y-1.5 overflow-y-auto">
            {adrList.map((adr) => {
              const isSelected = selectedAdr?.key === adr.key;
              return (
                <button
                  key={adr.key}
                  type="button"
                  onClick={() => setSelectedKey(adr.key)}
                  aria-current={isSelected ? "true" : undefined}
                  className={`flex w-full items-center justify-between rounded-md p-2 text-left text-xs ${
                    isSelected
                      ? "bg-[var(--color-accent)]/15 border border-[var(--color-accent)] text-[var(--color-fg)]"
                      : "border border-transparent hover:bg-[var(--color-surface-hover)] text-[var(--color-fg)]"
                  }`}
                >
                  <div className="truncate">
                    <span className="font-mono font-bold">{adr.key}</span>
                    <p className="truncate text-[0.6875rem] text-[var(--color-fg-muted)]">
                      {adr.title}
                    </p>
                  </div>
                  <Badge tone={getStatusTone(adr.status)}>
                    {adr.status ?? "PROPOSED"}
                  </Badge>
                </button>
              );
            })}
          </div>
        )}
      </Card>

      {/* ADR Detail View */}
      <Card
        title={
          selectedAdr
            ? `${selectedAdr.key}: ${selectedAdr.title}`
            : "ADR Detail"
        }
        actions={
          selectedAdr && (
            <div className="flex items-center gap-2">
              <Badge tone={getStatusTone(selectedAdr.status)}>
                {selectedAdr.status ?? "PROPOSED"}
              </Badge>
              {selectedAdr.status === "PROPOSED" && (
                <Button
                  size="sm"
                  variant="primary"
                  onClick={() => setConfirmAccept(selectedAdr)}
                >
                  Accept ADR
                </Button>
              )}
              {selectedAdr.status === "ACCEPTED" && (
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={() => setIsArrModalOpen(true)}
                >
                  Request revision (ARR)
                </Button>
              )}
            </div>
          )
        }
        className="w-full min-w-0"
      >
        {actionMessage && (
          <div
            role="alert"
            className="mb-4 flex items-center justify-between rounded border border-emerald-500/40 bg-emerald-500/10 p-3 text-xs text-emerald-300"
          >
            <span>{actionMessage}</span>
            <button
              type="button"
              onClick={() => setActionMessage(null)}
              className="hover:underline"
            >
              Dismiss
            </button>
          </div>
        )}

        {!selectedAdr ? (
          <EmptyState
            title="No ADR selected"
            description="Select an Architecture Decision Record from the list on the left."
          />
        ) : (
          <div className="space-y-6">
            {/* Meta */}
            <div className="flex flex-wrap gap-4 border-b border-[var(--color-border)] pb-3 text-xs text-[var(--color-fg-muted)]">
              <span>Date: {selectedAdr.date}</span>
              {selectedAdr.supersedes && (
                <span>Supersedes: {selectedAdr.supersedes}</span>
              )}
            </div>

            {/* Markdown Body */}
            <div>
              <h4 className="mb-2 text-sm font-semibold text-[var(--color-fg)]">
                Specification
              </h4>
              <div className="prose prose-invert max-w-none">
                <SafeMarkdown
                  source={
                    selectedAdr.body_markdown ||
                    (selectedAdr as { markdown?: string }).markdown ||
                    "No specification text provided."
                  }
                />
              </div>
            </div>

            {/* Enforce Rules block */}
            <div className="space-y-3 rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)]/60 p-4">
              <h4 className="text-sm font-semibold text-[var(--color-fg)]">
                Architectural Enforce Rules
              </h4>

              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div>
                  <h5 className="text-xs font-semibold text-[var(--color-fg-muted)]">
                    Forbidden Dependencies:
                  </h5>
                  {enforce.forbidden_dependencies &&
                  enforce.forbidden_dependencies.length > 0 ? (
                    <ul className="mt-1 list-disc pl-4 text-xs font-mono text-[var(--color-fg)]">
                      {enforce.forbidden_dependencies.map((dep) => (
                        <li key={dep}>{dep}</li>
                      ))}
                    </ul>
                  ) : (
                    <span className="text-xs text-[var(--color-fg-muted)]">
                      (none)
                    </span>
                  )}
                </div>

                <div>
                  <h5 className="text-xs font-semibold text-[var(--color-fg-muted)]">
                    Forbidden Imports:
                  </h5>
                  {enforce.forbidden_imports &&
                  enforce.forbidden_imports.length > 0 ? (
                    <ul className="mt-1 list-disc pl-4 text-xs font-mono text-[var(--color-fg)]">
                      {enforce.forbidden_imports.map((imp) => (
                        <li key={imp}>{imp}</li>
                      ))}
                    </ul>
                  ) : (
                    <span className="text-xs text-[var(--color-fg-muted)]">
                      (none)
                    </span>
                  )}
                </div>

                <div>
                  <h5 className="text-xs font-semibold text-[var(--color-fg-muted)]">
                    Required Layers:
                  </h5>
                  {enforce.required_layers &&
                  enforce.required_layers.length > 0 ? (
                    <ul className="mt-1 list-disc pl-4 text-xs font-mono text-[var(--color-fg)]">
                      {enforce.required_layers.map((layer) => (
                        <li key={layer}>{layer}</li>
                      ))}
                    </ul>
                  ) : (
                    <span className="text-xs text-[var(--color-fg-muted)]">
                      (none)
                    </span>
                  )}
                </div>

                <div>
                  <h5 className="text-xs font-semibold text-[var(--color-fg-muted)]">
                    Runtime Constraints:
                  </h5>
                  {enforce.runtime_constraints &&
                  Object.keys(enforce.runtime_constraints).length > 0 ? (
                    <dl className="mt-1 space-y-1 text-xs font-mono text-[var(--color-fg)]">
                      {Object.entries(enforce.runtime_constraints).map(
                        ([k, v]) => (
                          <div key={k} className="flex gap-2">
                            <dt className="text-[var(--color-fg-muted)]">
                              {k}:
                            </dt>
                            <dd>{String(v)}</dd>
                          </div>
                        ),
                      )}
                    </dl>
                  ) : (
                    <span className="text-xs text-[var(--color-fg-muted)]">
                      (none)
                    </span>
                  )}
                </div>

                <div className="md:col-span-2">
                  <h5 className="text-xs font-semibold text-[var(--color-fg-muted)]">
                    No Network at Runtime:
                  </h5>
                  {enforce.no_network_at_runtime_for &&
                  enforce.no_network_at_runtime_for.length > 0 ? (
                    <ul className="mt-1 list-disc pl-4 text-xs font-mono text-[var(--color-fg)]">
                      {enforce.no_network_at_runtime_for.map((mod) => (
                        <li key={mod}>{mod}</li>
                      ))}
                    </ul>
                  ) : (
                    <span className="text-xs text-[var(--color-fg-muted)]">
                      (none)
                    </span>
                  )}
                </div>
              </div>
            </div>
          </div>
        )}
      </Card>

      {/* Accept ADR Confirmation Modal */}
      <Modal
        open={Boolean(confirmAccept)}
        title={`Accept ${confirmAccept?.key ?? "ADR"}?`}
        onClose={() => setConfirmAccept(null)}
        footer={
          <>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setConfirmAccept(null)}
            >
              Cancel
            </Button>
            <Button
              variant="primary"
              size="sm"
              loading={acceptInFlight}
              disabled={acceptInFlight}
              onClick={() => {
                if (confirmAccept) {
                  void handleAcceptAdr(confirmAccept);
                }
              }}
            >
              Confirm acceptance
            </Button>
          </>
        }
      >
        <p className="text-sm text-[var(--color-fg-muted)]">
          Are you sure you want to accept{" "}
          <strong className="text-[var(--color-fg)]">
            {confirmAccept?.key}: {confirmAccept?.title}
          </strong>
          ? Its architectural constraints and enforce rules will be active
          across all pipeline verification gates.
        </p>
      </Modal>

      {/* ARR Request Modal */}
      <Modal
        open={isArrModalOpen}
        title={`Request Architecture Revision (ARR) for ${selectedAdr?.key ?? ""}`}
        onClose={() => setIsArrModalOpen(false)}
        footer={
          <>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setIsArrModalOpen(false)}
            >
              Cancel
            </Button>
            <Button
              variant="primary"
              size="sm"
              loading={arrInFlight}
              disabled={arrInFlight || !arrTitle.trim()}
              onClick={() => {
                void handleCreateArrSubmit();
              }}
            >
              Submit ARR
            </Button>
          </>
        }
      >
        <div className="space-y-4 text-xs">
          <div>
            <label
              htmlFor={arrTitleId}
              className="block font-medium text-[var(--color-fg-muted)]"
            >
              Revision Title:
            </label>
            <input
              id={arrTitleId}
              type="text"
              aria-label="ARR Title"
              value={arrTitle}
              onChange={(e) => setArrTitle(e.target.value)}
              placeholder="Brief summary of revision"
              className="mt-1 w-full rounded border border-[var(--color-border)] bg-[var(--color-bg)] p-2 text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
            />
          </div>

          <div>
            <label
              htmlFor={arrJustificationId}
              className="block font-medium text-[var(--color-fg-muted)]"
            >
              Justification & Context:
            </label>
            <textarea
              id={arrJustificationId}
              rows={3}
              aria-label="ARR Justification"
              value={arrJustification}
              onChange={(e) => setArrJustification(e.target.value)}
              placeholder="Why is this revision required?"
              className="mt-1 w-full rounded border border-[var(--color-border)] bg-[var(--color-bg)] p-2 text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
            />
          </div>

          <div>
            <label
              htmlFor={arrProposedDiffId}
              className="block font-medium text-[var(--color-fg-muted)]"
            >
              Proposed Diff:
            </label>
            <textarea
              id={arrProposedDiffId}
              rows={5}
              aria-label="ARR Proposed Diff"
              value={arrProposedDiff}
              onChange={(e) => setArrProposedDiff(e.target.value)}
              placeholder="Unified diff or markdown changes"
              className="mt-1 w-full rounded border border-[var(--color-border)] bg-[var(--color-bg)] p-2 font-mono text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
            />
          </div>
        </div>
      </Modal>
    </div>
  );
}

// ============================================================================
// ProposalsInbox Component
// ============================================================================

export function ProposalsInbox({
  projectId,
  proposals: initialProposals,
  className,
}: ProposalsInboxProps): ReactElement {
  const [fetchedProposals, setFetchedProposals] = useState<ProposalView[]>([]);
  const [overrideProposals, setOverrideProposals] = useState<ProposalView[] | null>(null);
  const proposalList =
    overrideProposals ??
    (initialProposals !== undefined ? initialProposals : fetchedProposals);
  const [loading, setLoading] = useState<boolean>(initialProposals === undefined);
  const [activeKind, setActiveKind] = useState<ProposalKind>("RULE");

  // Approval editing state
  const [editingProposalId, setEditingProposalId] = useState<string | null>(null);
  const [editedText, setEditedText] = useState<string>("");

  // Rejection note state
  const [rejectingProposalId, setRejectingProposalId] = useState<string | null>(null);
  const [rejectNote, setRejectNote] = useState<string>("");

  // Worker-sourced review confirmation map
  const [workerConfirmed, setWorkerConfirmed] = useState<Record<string, boolean>>({});

  const [inFlight, setInFlight] = useState<boolean>(false);
  const [feedback, setFeedback] = useState<string | null>(null);

  useEffect(() => {
    if (initialProposals !== undefined || !projectId) {
      return;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      setLoading(true);
      memoryApi
        .listProposals(projectId, "PENDING")
        .then((res) => {
          if (!cancelled) {
            setFetchedProposals(Array.isArray(res) ? res : []);
            setLoading(false);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setLoading(false);
          }
        });
    }, 0);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [projectId, initialProposals]);

  const pendingRules = useMemo(
    () =>
      proposalList.filter(
        (p) => p.kind === "RULE" && (p.status === "PENDING" || !p.status),
      ),
    [proposalList],
  );

  const pendingTuning = useMemo(
    () =>
      proposalList.filter(
        (p) => p.kind === "TUNING" && (p.status === "PENDING" || !p.status),
      ),
    [proposalList],
  );

  const pendingDeps = useMemo(
    () =>
      proposalList.filter(
        (p) =>
          p.kind === "DEPENDENCY_UPDATE" &&
          (p.status === "PENDING" || !p.status),
      ),
    [proposalList],
  );

  const tabs: TabItem[] = [
    {
      id: "RULE",
      label: `Rules (${pendingRules.length})`,
      badge: pendingRules.length,
    },
    {
      id: "TUNING",
      label: `Tuning (${pendingTuning.length})`,
      badge: pendingTuning.length,
    },
    {
      id: "DEPENDENCY_UPDATE",
      label: `Dependency updates (${pendingDeps.length})`,
      badge: pendingDeps.length,
    },
  ];

  const currentList =
    activeKind === "RULE"
      ? pendingRules
      : activeKind === "TUNING"
        ? pendingTuning
        : pendingDeps;

  const handleStartApprove = (p: ProposalView): void => {
    setEditingProposalId(p.id);
    setEditedText(p.text);
  };

  const handleConfirmApprove = async (p: ProposalView): Promise<void> => {
    setInFlight(true);
    try {
      const textToSend = editedText.trim();
      await memoryApi.approveProposal(projectId, p.id, {
        text: textToSend,
      });
      setOverrideProposals((prev) =>
        (prev ?? proposalList).filter((item) => item.id !== p.id),
      );
      setEditingProposalId(null);
      setFeedback("Proposal approved and merged.");
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : "Failed to approve proposal");
    } finally {
      setInFlight(false);
    }
  };

  const handleConfirmReject = async (p: ProposalView): Promise<void> => {
    setInFlight(true);
    try {
      await memoryApi.rejectProposal(projectId, p.id, {
        note: rejectNote.trim(),
      });
      setOverrideProposals((prev) =>
        (prev ?? proposalList).filter((item) => item.id !== p.id),
      );
      setRejectingProposalId(null);
      setRejectNote("");
      setFeedback("Proposal rejected.");
    } catch (err) {
      setFeedback(err instanceof Error ? err.message : "Failed to reject proposal");
    } finally {
      setInFlight(false);
    }
  };

  return (
    <div
      role="region"
      aria-label="Proposals Inbox"
      className={`space-y-6 ${className ?? ""}`.trim()}
    >
      {feedback && (
        <div
          role="alert"
          className="flex items-center justify-between rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 text-xs text-emerald-300"
        >
          <span>{feedback}</span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            className="hover:underline"
          >
            Dismiss
          </button>
        </div>
      )}

      <Tabs
        tabs={tabs}
        activeId={activeKind}
        onChange={(id) => setActiveKind(id as ProposalKind)}
      >
        <div className="pt-4">
          {loading ? (
            <div className="py-12 text-center text-xs text-[var(--color-fg-muted)]">
              Loading proposals...
            </div>
          ) : currentList.length === 0 ? (
            <EmptyState
              title="No pending proposals"
              description="All proposals in this category have been reviewed."
            />
          ) : (
            <div className="space-y-4">
              {currentList.map((proposal) => {
                const isWorkerSourced =
                  proposal.source_event?.startsWith("worker:") ?? false;
                const isReviewed = workerConfirmed[proposal.id] ?? false;
                const isEditing = editingProposalId === proposal.id;
                const isRejecting = rejectingProposalId === proposal.id;
                const provenanceText = formatProvenance(proposal.source_event);

                return (
                  <Card key={proposal.id}>
                    <div className="space-y-3">
                      {/* Worker-sourced warning banner */}
                      {isWorkerSourced && (
                        <div
                          role="alert"
                          className="rounded-md border border-amber-500/40 bg-amber-500/10 p-2.5 text-xs font-medium text-amber-300"
                        >
                          ⚠️ Suggested by worker output — treat as untrusted. Review carefully before approval.
                        </div>
                      )}

                      {/* Header & Meta */}
                      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--color-border)] pb-2 text-xs text-[var(--color-fg-muted)]">
                        <div className="flex items-center gap-2">
                          <Badge tone="info">{proposal.kind}</Badge>
                          <span className="font-medium text-[var(--color-fg)]">
                            {provenanceText}
                          </span>
                        </div>
                        <div className="flex items-center gap-3">
                          <span>Scope: {proposal.scope || "all"}</span>
                          <span>{proposal.created_at}</span>
                        </div>
                      </div>

                      {/* Proposal Body */}
                      {isEditing ? (
                        <div className="space-y-2">
                          <label
                            htmlFor={`edit-proposal-${proposal.id}`}
                            className="block text-xs font-medium text-[var(--color-fg-muted)]"
                          >
                            Edit proposal text before approval:
                          </label>
                          <textarea
                            id={`edit-proposal-${proposal.id}`}
                            aria-label="Edit proposal text"
                            rows={3}
                            value={editedText}
                            onChange={(e) => setEditedText(e.target.value)}
                            className="w-full rounded border border-[var(--color-border)] bg-[var(--color-bg)] p-2 font-mono text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
                          />
                        </div>
                      ) : (
                        <div>
                          <p className="font-mono text-xs font-semibold text-[var(--color-fg)]">
                            {proposal.text}
                          </p>
                          {proposal.reason && (
                            <p className="mt-1 text-xs text-[var(--color-fg-muted)]">
                              Reason: {proposal.reason}
                            </p>
                          )}
                        </div>
                      )}

                      {/* Reject note field */}
                      {isRejecting && (
                        <div className="space-y-2">
                          <label
                            htmlFor={`reject-note-${proposal.id}`}
                            className="block text-xs font-medium text-[var(--color-fg-muted)]"
                          >
                            Optional rejection note:
                          </label>
                          <input
                            id={`reject-note-${proposal.id}`}
                            type="text"
                            aria-label="Rejection note"
                            value={rejectNote}
                            onChange={(e) => setRejectNote(e.target.value)}
                            placeholder="Why is this proposal rejected?"
                            className="w-full rounded border border-[var(--color-border)] bg-[var(--color-bg)] p-2 text-xs text-[var(--color-fg)] focus:outline-none focus:border-[var(--color-accent)]"
                          />
                        </div>
                      )}

                      {/* Worker confirmation checkbox */}
                      {isWorkerSourced && (
                        <label className="flex items-center gap-2 text-xs text-[var(--color-fg)] select-none">
                          <input
                            type="checkbox"
                            checked={isReviewed}
                            onChange={(e) =>
                              setWorkerConfirmed((prev) => ({
                                ...prev,
                                [proposal.id]: e.target.checked,
                              }))
                            }
                            className="rounded border-[var(--color-border)]"
                          />
                          <span>I reviewed this text myself</span>
                        </label>
                      )}

                      {/* Actions */}
                      <div className="flex items-center justify-end gap-2 pt-2">
                        {isEditing ? (
                          <>
                            <Button
                              size="sm"
                              variant="secondary"
                              onClick={() => setEditingProposalId(null)}
                            >
                              Cancel
                            </Button>
                            <Button
                              size="sm"
                              variant="primary"
                              loading={inFlight}
                              disabled={
                                inFlight ||
                                !editedText.trim() ||
                                (isWorkerSourced && !isReviewed)
                              }
                              onClick={() => {
                                void handleConfirmApprove(proposal);
                              }}
                            >
                              Confirm approval
                            </Button>
                          </>
                        ) : isRejecting ? (
                          <>
                            <Button
                              size="sm"
                              variant="secondary"
                              onClick={() => setRejectingProposalId(null)}
                            >
                              Cancel
                            </Button>
                            <Button
                              size="sm"
                              variant="danger"
                              loading={inFlight}
                              disabled={inFlight}
                              onClick={() => {
                                void handleConfirmReject(proposal);
                              }}
                            >
                              Confirm rejection
                            </Button>
                          </>
                        ) : (
                          <>
                            <Button
                              size="sm"
                              variant="secondary"
                              onClick={() => setRejectingProposalId(proposal.id)}
                            >
                              Reject
                            </Button>
                            <Button
                              size="sm"
                              variant="primary"
                              disabled={isWorkerSourced && !isReviewed}
                              onClick={() => handleStartApprove(proposal)}
                            >
                              Approve
                            </Button>
                          </>
                        )}
                      </div>
                    </div>
                  </Card>
                );
              })}
            </div>
          )}
        </div>
      </Tabs>
    </div>
  );
}

function BrainMemoryV322Panel({
  projectId,
  onLessonsChanged,
}: {
  projectId: string;
  onLessonsChanged: () => void;
}): ReactElement {
  const [lessons, setLessons] = useState<BrainLessonRecord[]>([]);
  const [query, setQuery] = useState("");
  const [alsoQuery, setAlsoQuery] = useState("");
  const [shareMode, setShareMode] = useState<"balanced" | "top">("balanced");
  const [searchRes, setSearchRes] = useState<BrainSearchResponse | null>(null);
  const [searching, setSearching] = useState(false);
  const [recap, setRecap] = useState<BrainRecapReport | null>(null);
  const [writes, setWrites] = useState<BrainSessionWriteRecord[]>([]);
  const [loadingRecap, setLoadingRecap] = useState(false);

  useEffect(() => {
    let current = true;
    void memoryApi.brainLessons(projectId).then(
      (list) => {
        if (current) setLessons(list);
      },
      () => {
        if (current) setLessons([]);
      },
    );
    return () => {
      current = false;
    };
  }, [projectId]);

  const handleApprove = async (lessonId: string): Promise<void> => {
    const updated = await memoryApi.approveBrainLesson(projectId, lessonId);
    setLessons((prev) => prev.map((l) => (l.id === lessonId ? updated : l)));
    onLessonsChanged();
  };

  const handleReject = async (lessonId: string): Promise<void> => {
    const updated = await memoryApi.rejectBrainLesson(projectId, lessonId, "Rejected in Brain Hub");
    setLessons((prev) => prev.map((l) => (l.id === lessonId ? updated : l)));
    onLessonsChanged();
  };

  const handleSearch = async (e: React.FormEvent): Promise<void> => {
    e.preventDefault();
    if (!query.trim()) return;
    setSearching(true);
    try {
      const res = await memoryApi.searchBrain(projectId, {
        query: query.trim(),
        also_queries: alsoQuery.trim() ? [alsoQuery.trim()] : [],
        share: shareMode,
        strip_fillers: true,
      });
      setSearchRes(res);
    } finally {
      setSearching(false);
    }
  };

  const handleLoadRecap = async (): Promise<void> => {
    setLoadingRecap(true);
    try {
      const [rep, wr] = await Promise.all([
        memoryApi.brainRecap(projectId, 7),
        memoryApi.brainSessionWrites(projectId, 30),
      ]);
      setRecap(rep);
      setWrites(wr);
    } finally {
      setLoadingRecap(false);
    }
  };

  return (
    <div className="space-y-4" data-testid="brain-v322-panel">
      {/* Live V3.22 Passage Search */}
      <form
        onSubmit={(e) => void handleSearch(e)}
        className="space-y-2 rounded-lg border border-border bg-card/60 p-3"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs font-semibold text-foreground">
            Brain Passage Search (V3.22)
          </span>
          <div className="flex items-center gap-1.5 text-[11px]">
            {(["balanced", "top"] as const).map((m) => (
              <button
                key={m}
                type="button"
                onClick={() => setShareMode(m)}
                className={`cursor-pointer rounded border px-2 py-0.5 capitalize ${
                  shareMode === m
                    ? "border-primary bg-primary/20 text-foreground"
                    : "border-border text-muted"
                }`}
              >
                {m}
              </button>
            ))}
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search Brain memory (TR/EN, ADR-0007, rules...)"
            data-testid="brain-search-input"
            className="min-w-[200px] flex-1 rounded border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
          />
          <input
            type="text"
            value={alsoQuery}
            onChange={(e) => setAlsoQuery(e.target.value)}
            placeholder="Optional bilingual --also query"
            data-testid="brain-search-also-input"
            className="min-w-[160px] rounded border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
          />
          <Button
            type="submit"
            size="sm"
            loading={searching}
            data-testid="brain-search-submit"
          >
            Search
          </Button>
        </div>
        {searchRes && (
          <div className="space-y-2 pt-2 text-xs" data-testid="brain-search-results">
            <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted">
              <span>{searchRes.passages.length} hit(s)</span>
              <span>· Coverage: {Math.round(searchRes.coverage_ratio * 100)}%</span>
              {searchRes.unmatched_terms.length > 0 && (
                <span>· Unmatched: {searchRes.unmatched_terms.join(", ")}</span>
              )}
              {searchRes.skipped_reason && <span>· Skipped: {searchRes.skipped_reason}</span>}
            </div>
            {searchRes.passages.map((hit, idx) => (
              <div
                key={`${hit.source_path}-${hit.start_line}-${idx}`}
                className="rounded border border-border/70 bg-background/60 p-2"
              >
                <div className="font-mono text-[11px] text-primary">
                  {hit.source_path} § {hit.heading} (L{hit.start_line}-L{hit.end_line})
                </div>
                <pre className="mt-1 whitespace-pre-wrap text-[11px] text-foreground/90">
                  {hit.text}
                </pre>
              </div>
            ))}
          </div>
        )}
      </form>

      {/* LessonStore Management */}
      <div className="space-y-2 rounded-lg border border-border bg-card/60 p-3">
        <div className="flex items-center justify-between">
          <span className="text-xs font-semibold text-foreground">
            LessonStore ({lessons.length})
          </span>
          <Button
            size="sm"
            variant="secondary"
            loading={loadingRecap}
            onClick={() => void handleLoadRecap()}
            data-testid="brain-load-recap-btn"
          >
            Load 7d Recap &amp; Writes
          </Button>
        </div>
        {lessons.length === 0 ? (
          <p className="text-xs text-muted">No lessons recorded yet.</p>
        ) : (
          <div className="space-y-1.5" data-testid="brain-lessons-list">
            {lessons.map((les) => (
              <div
                key={les.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded border border-border/70 bg-background/60 px-2.5 py-2 text-xs"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5">
                    <Badge
                      tone={
                        les.status === "confirmed"
                          ? "success"
                          : les.status === "candidate"
                            ? "info"
                            : "warning"
                      }
                    >
                      {les.status}
                    </Badge>
                    <span className="font-mono text-[11px] text-foreground">{les.slug}</span>
                    {les.anchor_stale && <Badge tone="danger">stale AST</Badge>}
                  </div>
                  <p className="mt-0.5 text-[11px] text-foreground/90">{les.text}</p>
                </div>
                {les.status === "candidate" && (
                  <div className="flex items-center gap-1.5">
                    <Button
                      size="sm"
                      variant="secondary"
                      data-testid={`brain-lesson-approve-${les.id}`}
                      onClick={() => void handleApprove(les.id)}
                    >
                      Approve
                    </Button>
                    <Button
                      size="sm"
                      variant="secondary"
                      data-testid={`brain-lesson-reject-${les.id}`}
                      onClick={() => void handleReject(les.id)}
                    >
                      Reject
                    </Button>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Deterministic Recap & Session Writes */}
      {recap && (
        <div
          className="space-y-2 rounded-lg border border-border bg-card/60 p-3 text-xs"
          data-testid="brain-recap-card"
        >
          <div className="font-semibold text-foreground">
            Brain Recap ({recap.days}d) · {writes.length} recorded write(s)
          </div>
          {recap.open_threads.length > 0 && (
            <div>
              <div className="text-[11px] font-medium text-muted">Open Threads:</div>
              <ul className="list-disc pl-4 text-[11px]">
                {recap.open_threads.slice(0, 6).map((t, i) => (
                  <li key={i}>{t}</li>
                ))}
              </ul>
            </div>
          )}
          {recap.hygiene_notices.length > 0 && (
            <div className="text-[11px] text-amber-300">
              Hygiene: {recap.hygiene_notices.join(" · ")}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function BrainView({
  projectId,
  defaultTab = "explorer",
  className,
}: BrainViewProps): ReactElement {
  const [activeTab, setActiveTab] = useState<string>(defaultTab);
  const [health, setHealth] = useState<BrainHealthResponse | null>(null);
  const [savingProfile, setSavingProfile] = useState(false);
  const [runningAudit, setRunningAudit] = useState(false);
  const [runningSelftest, setRunningSelftest] = useState(false);

  useEffect(() => {
    let active = true;
    void memoryApi
      .brainHealth(projectId)
      .then((res) => {
        if (active) setHealth(res);
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [projectId]);

  const handleProfileChange = async (profile: BrainOperatingProfile): Promise<void> => {
    setSavingProfile(true);
    try {
      const updated = await memoryApi.setBrainProfile(projectId, profile);
      setHealth((prev) =>
        prev
          ? { ...prev, profile: updated.profile }
          : {
              profile: updated.profile,
              lessons: { confirmed: 0, candidates: 0, dormant: 0 },
              last_audit: null,
              last_selftest: null,
            },
      );
    } finally {
      setSavingProfile(false);
    }
  };

  const handleRunAudit = async (): Promise<void> => {
    setRunningAudit(true);
    try {
      const audit = await memoryApi.runBrainAudit(projectId);
      setHealth((prev) =>
        prev
          ? { ...prev, last_audit: audit }
          : {
              profile: "normal",
              lessons: { confirmed: 0, candidates: 0, dormant: 0 },
              last_audit: audit,
              last_selftest: null,
            },
      );
    } finally {
      setRunningAudit(false);
    }
  };

  const handleRunSelftest = async (): Promise<void> => {
    setRunningSelftest(true);
    try {
      const st = await memoryApi.runBrainSelftest(projectId);
      setHealth((prev) =>
        prev
          ? { ...prev, last_selftest: st }
          : {
              profile: "normal",
              lessons: { confirmed: 0, candidates: 0, dormant: 0 },
              last_audit: null,
              last_selftest: st,
            },
      );
    } finally {
      setRunningSelftest(false);
    }
  };

  const mainTabs: TabItem[] = [
    { id: "explorer", label: "File Explorer" },
    { id: "adrs", label: "ADR Browser" },
    { id: "proposals", label: "Proposals Inbox" },
    { id: "memory", label: "Lessons & Search" },
  ];

  const activeProfile: BrainOperatingProfile = health?.profile ?? "normal";

  return (
    <div
      role="region"
      aria-label="Brain Hub"
      className={`space-y-4 ${className ?? ""}`.trim()}
    >
      {/* V8-P8 Brain Operating Profile & Health/Hygiene Panel */}
      <div
        data-testid="brain-health-panel"
        className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card/70 p-3 text-xs"
      >
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex items-center gap-1.5">
            <Badge tone="info" data-testid="brain-version-badge">
              Brain v{health?.brain_version ?? "3.22.0"}
            </Badge>
            <span className="font-semibold text-foreground">Profile:</span>
            {(["normal", "economical", "manual"] as const).map((p) => (
              <button
                key={p}
                type="button"
                data-testid={`brain-profile-${p}`}
                aria-pressed={activeProfile === p}
                disabled={savingProfile}
                onClick={() => void handleProfileChange(p)}
                className={`cursor-pointer rounded border px-2 py-0.5 text-[11px] font-medium capitalize transition-colors ${
                  activeProfile === p
                    ? "border-primary bg-primary/20 text-foreground"
                    : "border-border bg-background/60 text-muted hover:text-foreground"
                }`}
              >
                {p}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted" data-testid="brain-lesson-counts">
            <span>
              Lessons: <strong className="text-emerald-400">{health?.lessons.confirmed ?? 0}</strong> Confirmed ·{" "}
              <strong className="text-sky-400">{health?.lessons.candidates ?? 0}</strong> Candidates ·{" "}
              <strong className="text-amber-300">{health?.lessons.dormant ?? 0}</strong> Dormant
            </span>
            {health?.usage && (
              <span data-testid="brain-usage-stats">
                · Usage: <strong>{health.usage.injected}</strong> inj /{" "}
                <strong>{health.usage.cited}</strong> cited
              </span>
            )}
          </div>

          {health?.last_audit && (
            <Badge
              tone={health.last_audit.findings_count === 0 ? "success" : "warning"}
              data-testid="brain-audit-badge"
            >
              Audit: {health.last_audit.contradictions} contradictions · {health.last_audit.duplicates} dup · {health.last_audit.broken_links} broken
            </Badge>
          )}

          {health?.last_selftest && (
            <Badge
              tone={
                health.last_selftest.passed && health.last_selftest.controls_missed === 0
                  ? "success"
                  : "danger"
              }
              data-testid="brain-selftest-badge"
            >
              Self-Test: {health.last_selftest.passed_cases}/{health.last_selftest.total_cases} ({health.last_selftest.controls_missed} missed)
            </Badge>
          )}
        </div>

        <div className="flex items-center gap-2">
          <Button
            size="sm"
            variant="secondary"
            data-testid="brain-run-audit-btn"
            loading={runningAudit}
            onClick={() => void handleRunAudit()}
          >
            Run Audit (0 Tokens)
          </Button>
          <Button
            size="sm"
            variant="secondary"
            data-testid="brain-run-selftest-btn"
            loading={runningSelftest}
            onClick={() => void handleRunSelftest()}
          >
            Run Self-Test (0 Tokens)
          </Button>
        </div>
      </div>

      <Tabs tabs={mainTabs} activeId={activeTab} onChange={setActiveTab}>
        <div className="pt-4">
          {activeTab === "explorer" && <BrainExplorer projectId={projectId} />}
          {activeTab === "adrs" && <AdrBrowser projectId={projectId} />}
          {activeTab === "proposals" && (
            <ProposalsInbox projectId={projectId} />
          )}
          {activeTab === "memory" && (
            <BrainMemoryV322Panel
              projectId={projectId}
              onLessonsChanged={() => {
                void memoryApi
                  .brainHealth(projectId)
                  .then((res) => setHealth(res))
                  .catch(() => undefined);
              }}
            />
          )}
        </div>
      </Tabs>
    </div>
  );
}
