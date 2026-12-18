/**
 * TelemetryDock component rendering high-throughput streaming events using a custom virtual list.
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactElement,
  type UIEvent,
} from "react";

import { logs as logsApi } from "../../api/endpoints";
import type { FlightLogEntryDTO } from "../../api/types";
import {
  clearRecentUiEvents,
  getRecentUiEvents,
  logUiEvent,
  subscribeUiEvents,
  type UiFlightEvent,
} from "../../api/uiLogger";
import { useProjectsStore } from "../../store/projects";
import { getStreamClient, useSessionStore } from "../../store/session";
import {
  useTelemetryStore,
  type TelemetryLevel,
  type TelemetryLine,
  type TelemetrySource,
} from "../../store/telemetry";
import { Button } from "../ui/primitives";
import { useVirtualList } from "./useVirtualList";

export { useVirtualList } from "./useVirtualList";

export interface TelemetryDockProps {
  projectId?: string | null;
  onOpenFinding?: (line: TelemetryLine) => void;
  className?: string;
}

interface LevelConfig {
  level: TelemetryLevel;
  label: string;
  tag: string;
  icon: string;
  colorClass: string;
}

const LEVEL_CONFIGS: LevelConfig[] = [
  { level: "info", label: "Info", tag: "INFO", icon: "ℹ", colorClass: "text-muted" },
  { level: "warn", label: "Warn", tag: "WARN", icon: "⚠", colorClass: "text-warning" },
  { level: "error", label: "Error", tag: "ERR", icon: "✖", colorClass: "text-danger font-semibold" },
  { level: "success", label: "Success", tag: "OK", icon: "✔", colorClass: "text-success" },
];

const SOURCE_OPTIONS: { value: TelemetrySource | "all"; label: string }[] = [
  { value: "all", label: "All Sources" },
  { value: "worker", label: "Worker" },
  { value: "gate", label: "Gate" },
  { value: "finding", label: "Finding" },
  { value: "system", label: "System" },
  { value: "command", label: "Command" },
];

const EMPTY_LINES: TelemetryLine[] = [];

export function TelemetryDock({
  projectId,
  onOpenFinding,
  className,
}: TelemetryDockProps): ReactElement {
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const targetProjectId = projectId !== undefined ? projectId : activeProjectId;

  const wsStatus = useSessionStore((s) => s.wsStatus);
  const byProject = useTelemetryStore((s) => s.byProject);
  const filters = useTelemetryStore((s) => s.filters);
  const setFilters = useTelemetryStore((s) => s.setFilters);
  const setPaused = useTelemetryStore((s) => s.setPaused);
  const clear = useTelemetryStore((s) => s.clear);

  const projectTelemetry = targetProjectId ? byProject[targetProjectId] : null;
  const isPaused = projectTelemetry?.paused ?? false;
  const lines = projectTelemetry ? projectTelemetry.lines : EMPTY_LINES;
  const totalCount = lines.length;
  const errorCount = projectTelemetry?.counters.error ?? 0;

  const filteredLines = useMemo(() => {
    const { levels, sources, text } = filters;
    const filterText = text.trim().toLowerCase();
    if (levels.length === 0 && sources.length === 0 && filterText.length === 0) {
      return lines;
    }
    return lines.filter((line) => {
      if (levels.length > 0 && !levels.includes(line.level)) {
        return false;
      }
      if (sources.length > 0 && !sources.includes(line.source)) {
        return false;
      }
      if (filterText.length > 0 && !line.text.toLowerCase().includes(filterText)) {
        return false;
      }
      return true;
    });
  }, [lines, filters]);

  // Local state for view mode, search debounce, follow-tail, and clipboard toast
  const [activeTab, setActiveTab] = useState<"stream" | "flight">("stream");
  const [searchQuery, setSearchQuery] = useState(filters.text);
  const [followTail, setFollowTail] = useState(true);
  const [toast, setToast] = useState<{ message: string; isError?: boolean } | null>(null);

  const containerRef = useRef<HTMLDivElement | null>(null);

  // Debounce search input by 150 ms
  useEffect(() => {
    const timer = setTimeout(() => {
      if (useTelemetryStore.getState().filters.text !== searchQuery) {
        setFilters({ text: searchQuery });
      }
    }, 150);
    return () => clearTimeout(timer);
  }, [searchQuery, setFilters]);

  // Virtual list hook for 20 px row heights
  const virtualList = useVirtualList({
    count: filteredLines.length,
    itemHeight: 20,
    overscan: 5,
    containerRef,
  });

  // Follow-tail auto scroll behavior
  useEffect(() => {
    if (followTail && containerRef.current) {
      containerRef.current.scrollTop = containerRef.current.scrollHeight;
    }
  }, [filteredLines.length, followTail]);

  const handleScroll = (e: UIEvent<HTMLDivElement>): void => {
    virtualList.onScroll(e);
    const el = e.currentTarget;
    // Auto follow-tail turns off if user manually scrolls away from bottom
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (distanceFromBottom > 40 && followTail) {
      setFollowTail(false);
    }
  };

  const toggleLevelFilter = (level: TelemetryLevel): void => {
    const isPresent = filters.levels.includes(level);
    const next = isPresent
      ? filters.levels.filter((l) => l !== level)
      : [...filters.levels, level];
    setFilters({ levels: next });
  };

  const handleSourceChange = (val: string): void => {
    if (val === "all") {
      setFilters({ sources: [] });
    } else {
      setFilters({ sources: [val as TelemetrySource] });
    }
  };

  const handleCopy = async (): Promise<void> => {
    try {
      // Max 5000 lines copied as plain text
      const linesToCopy = filteredLines.slice(-5000);
      const plainText = linesToCopy.map((l) => l.text).join("\n");
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(plainText);
        setToast({ message: `Copied ${linesToCopy.length} lines` });
      } else {
        throw new Error("Clipboard API unavailable");
      }
    } catch {
      setToast({ message: "Failed to copy lines", isError: true });
    }
  };

  const handleClear = (): void => {
    if (targetProjectId) {
      clear(targetProjectId);
    }
  };

  const droppedCount = getStreamClient()?.stats.dropped ?? 0;

  // Window slice of virtual items
  const visibleItems = filteredLines.slice(virtualList.startIndex, virtualList.endIndex);

  const handleSelectTab = (tab: "stream" | "flight"): void => {
    if (tab === activeTab) {
      return;
    }
    setActiveTab(tab);
    logUiEvent({
      category: "telemetry.tab",
      level: "INFO",
      component: "TelemetryDock",
      message: `Switched telemetry tab to ${tab}`,
    });
  };

  return (
    <div
      className={`flex h-full flex-col border border-border bg-card text-foreground ${
        className ?? ""
      }`.trim()}
    >
      {/* Header with View Tabs, Filter Chips, Search, Controls & Error Counter */}
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-card px-3 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <div
            role="tablist"
            aria-label="Telemetry views"
            className="flex items-center gap-1 rounded border border-border bg-background p-0.5"
          >
            <button
              type="button"
              role="tab"
              data-testid="telemetry-tab-stream"
              aria-selected={activeTab === "stream"}
              onClick={() => handleSelectTab("stream")}
              className={`rounded px-2 py-0.5 text-xs font-medium transition-colors ${
                activeTab === "stream"
                  ? "bg-primary text-primary-fg"
                  : "text-muted hover:bg-muted-bg hover:text-foreground"
              }`}
            >
              Telemetry Stream
            </button>
            <button
              type="button"
              role="tab"
              data-testid="telemetry-tab-flight"
              aria-selected={activeTab === "flight"}
              onClick={() => handleSelectTab("flight")}
              className={`rounded px-2 py-0.5 text-xs font-medium transition-colors ${
                activeTab === "flight"
                  ? "bg-primary text-primary-fg"
                  : "text-muted hover:bg-muted-bg hover:text-foreground"
              }`}
            >
              Flight Recorder
            </button>
          </div>

          {activeTab === "stream" && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-muted font-medium mr-1">Levels:</span>
              {LEVEL_CONFIGS.map((cfg) => {
                const isPressed = filters.levels.includes(cfg.level);
                return (
                  <button
                    key={cfg.level}
                    type="button"
                    aria-pressed={isPressed}
                    onClick={() => toggleLevelFilter(cfg.level)}
                    className={`flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium transition-colors ${
                      isPressed
                        ? "bg-primary text-white"
                        : "bg-muted-bg text-muted hover:text-foreground"
                    }`}
                  >
                    <span>{cfg.icon}</span>
                    <span>{cfg.label}</span>
                  </button>
                );
              })}

              <div className="h-4 w-px bg-border mx-1" />

              {/* Source menu */}
              <label htmlFor="source-filter" className="sr-only">
                Filter by source
              </label>
              <select
                id="source-filter"
                aria-label="Filter by source"
                value={filters.sources[0] ?? "all"}
                onChange={(e) => handleSourceChange(e.target.value)}
                className="rounded border border-border bg-card px-2 py-0.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
              >
                {SOURCE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>
          )}
        </div>

        {/* Middle & Right: Search, Pause, Follow, Copy, Clear, Error Live Region */}
        {activeTab === "stream" && (
          <div className="flex flex-wrap items-center gap-2">
            {/* Search Input */}
            <input
              type="search"
              aria-label="Search logs"
              placeholder="Search logs..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="rounded border border-border bg-card px-2 py-0.5 text-xs text-foreground placeholder-muted focus:outline-none focus:ring-1 focus:ring-primary w-36"
            />

            {/* Pause / Resume Button */}
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                if (targetProjectId) {
                  setPaused(targetProjectId, !isPaused);
                }
              }}
            >
              {isPaused ? "Resume" : "Pause scroll"}
            </Button>

            {/* Follow Tail Toggle */}
            <button
              type="button"
              role="switch"
              aria-checked={followTail}
              onClick={() => setFollowTail((prev) => !prev)}
              className={`rounded px-2 py-0.5 text-xs font-medium transition-colors ${
                followTail
                  ? "bg-primary text-white"
                  : "bg-muted-bg text-muted hover:text-foreground"
              }`}
            >
              Follow tail
            </button>

            {/* Copy Button */}
            <Button size="sm" variant="ghost" onClick={() => void handleCopy()}>
              Copy
            </Button>

            {/* Clear Button */}
            <Button size="sm" variant="ghost" onClick={handleClear}>
              Clear
            </Button>

            {/* Polite live counter of new errors */}
            <span
              aria-live="polite"
              className="ml-2 font-semibold text-danger"
            >
              Errors: {errorCount}
            </span>
          </div>
        )}
      </header>

      {activeTab === "stream" ? (
        <>
          {/* Body: Virtualized Log Stream with role="log" and aria-live="off" */}
          <div
            role="log"
            aria-live="off"
            ref={containerRef}
            onScroll={handleScroll}
            className="relative flex-1 overflow-y-auto font-mono text-xs bg-card p-1 select-text"
          >
            <div style={{ height: `${virtualList.totalHeight}px`, width: "100%", position: "relative" }}>
              <div
                style={{
                  position: "absolute",
                  top: 0,
                  left: 0,
                  width: "100%",
                  transform: `translateY(${virtualList.offsetTop}px)`,
                }}
              >
                {visibleItems.map((line, idx) => {
                  const cfg = LEVEL_CONFIGS.find((c) => c.level === line.level) ?? LEVEL_CONFIGS[0]!;
                  const isFinding = line.source === "finding";
                  // Visually truncate at 2000 characters
                  const displayText =
                    line.text.length > 2000 ? `${line.text.slice(0, 2000)}…` : line.text;

                  return (
                    <div
                      key={`${line.id}-${virtualList.startIndex + idx}`}
                      role={isFinding ? "button" : undefined}
                      tabIndex={isFinding ? 0 : undefined}
                      onClick={isFinding ? () => onOpenFinding?.(line) : undefined}
                      onKeyDown={
                        isFinding
                          ? (e) => {
                              if (e.key === "Enter" || e.key === " ") {
                                e.preventDefault();
                                onOpenFinding?.(line);
                              }
                            }
                          : undefined
                      }
                      title={line.text}
                      className={`flex h-[20px] items-center px-2 leading-5 truncate transition-colors ${
                        isFinding ? "cursor-pointer hover:bg-muted-bg" : ""
                      }`}
                    >
                      <span className="mr-2 text-[0.625rem] text-muted select-none">
                        {line.ts ? line.ts.slice(11, 19) : ""}
                      </span>
                      <span className={`mr-2 font-bold select-none ${cfg.colorClass}`}>
                        <span aria-hidden="true" className="mr-1">{cfg.icon}</span>
                        <span>{cfg.tag}</span>
                      </span>
                      {/* Text rendered purely as text node (escaped by React, never HTML) */}
                      <span className="truncate text-foreground">{displayText}</span>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>

          {/* Status Footer: Connection state, counts, dropped stats & toast */}
          <footer className="flex items-center justify-between border-t border-border bg-card px-3 py-1 text-[0.6875rem] text-muted">
            <div className="flex items-center gap-3">
              <span>
                Connection: <strong className="text-foreground capitalize">{wsStatus}</strong>
              </span>
              <span>
                Total: <strong className="text-foreground">{totalCount}</strong>
              </span>
              <span>
                Visible: <strong className="text-foreground">{filteredLines.length}</strong>
              </span>
              <span>
                Dropped: <strong className="text-foreground">{droppedCount}</strong>
              </span>
            </div>

            {/* Toast Region */}
            {toast && (
              <div
                role="status"
                aria-live="polite"
                className={`font-semibold ${toast.isError ? "text-danger" : "text-primary"}`}
              >
                {toast.message}
              </div>
            )}
          </footer>
        </>
      ) : (
        <FlightRecorderPanel />
      )}
    </div>
  );
}

type FlightLevelFilter = "ALL" | "INFO" | "WARN" | "ERROR";

interface FlightDisplayRow {
  key: string;
  ts: string;
  level: "DEBUG" | "INFO" | "WARN" | "ERROR";
  source: "backend" | "frontend" | "worker" | "tauri" | "lifecycle";
  component: string;
  category: string;
  message: string;
}

const FLIGHT_LEVEL_FILTERS: readonly FlightLevelFilter[] = ["ALL", "INFO", "WARN", "ERROR"];

function getFlightLevelBadgeClass(level: FlightDisplayRow["level"]): string {
  switch (level) {
    case "ERROR":
      return "border border-danger/40 bg-danger/15 text-danger";
    case "WARN":
      return "border border-warning/40 bg-warning/15 text-warning";
    case "INFO":
      return "border border-primary/40 bg-primary/15 text-foreground";
    case "DEBUG":
      return "border border-border bg-muted-bg text-muted";
  }
}

function getFlightSourceBadgeClass(source: FlightDisplayRow["source"]): string {
  switch (source) {
    case "frontend":
      return "text-info";
    case "backend":
      return "text-foreground";
    case "lifecycle":
      return "text-success";
    case "worker":
      return "text-warning";
    case "tauri":
      return "text-primary";
  }
}

/**
 * Merges backend persisted flight log entries with live in-memory frontend UI events
 * in chronological order while de-duplicating entries that share `detail.client_event_id`.
 */
function mergeFlightEntries(
  backendEntries: readonly FlightLogEntryDTO[],
  uiEvents: readonly UiFlightEvent[],
): FlightDisplayRow[] {
  const seenClientIds = new Set<string>();
  const rows: FlightDisplayRow[] = [];

  backendEntries.forEach((entry, index) => {
    const rawId = entry.detail.client_event_id;
    const clientId = typeof rawId === "string" && rawId.length > 0 ? rawId : null;
    if (clientId !== null) {
      if (seenClientIds.has(clientId)) {
        return;
      }
      seenClientIds.add(clientId);
    }
    rows.push({
      key: `backend-${entry.seq}-${index}`,
      ts: entry.ts,
      level: entry.level,
      source: entry.source,
      component: entry.component,
      category: entry.category,
      message: entry.message,
    });
  });

  for (const ev of uiEvents) {
    const rawId = ev.detail?.client_event_id;
    const clientId = typeof rawId === "string" && rawId.length > 0 ? rawId : ev.id;
    if (seenClientIds.has(clientId)) {
      continue;
    }
    seenClientIds.add(clientId);
    rows.push({
      key: `ui-${ev.id}`,
      ts: ev.ts,
      level: ev.level,
      source: "frontend",
      component: ev.component,
      category: ev.category,
      message: ev.message,
    });
  }

  rows.sort((a, b) => {
    const ta = Date.parse(a.ts);
    const tb = Date.parse(b.ts);
    if (!Number.isNaN(ta) && !Number.isNaN(tb) && ta !== tb) {
      return ta - tb;
    }
    return a.ts.localeCompare(b.ts);
  });

  return rows;
}

/**
 * Unified Flight Recorder diagnostic panel combining live frontend UI flight events
 * with backend session flight log entries, filtering, clearing, and report export.
 */
function FlightRecorderPanel(): ReactElement {
  const uiEvents = useSyncExternalStore(
    subscribeUiEvents,
    getRecentUiEvents,
    getRecentUiEvents,
  );
  const [backendEntries, setBackendEntries] = useState<FlightLogEntryDTO[]>([]);
  const [levelFilter, setLevelFilter] = useState<FlightLevelFilter>("ALL");
  const [reportPath, setReportPath] = useState<string | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);
  const [isExporting, setIsExporting] = useState(false);

  const isMountedRef = useRef(true);

  const fetchBackendEntries = useCallback(async (): Promise<void> => {
    const response = await logsApi.listFlight({ limit: 200 }).catch(() => undefined);
    if (response && isMountedRef.current) {
      setBackendEntries(response.entries);
    }
  }, []);

  useEffect(() => {
    isMountedRef.current = true;
    void fetchBackendEntries();
    return () => {
      isMountedRef.current = false;
    };
  }, [fetchBackendEntries]);

  const mergedRows = useMemo(
    () => mergeFlightEntries(backendEntries, uiEvents),
    [backendEntries, uiEvents],
  );

  const filteredRows = useMemo(() => {
    if (levelFilter === "ALL") {
      return mergedRows;
    }
    return mergedRows.filter((row) => row.level === levelFilter);
  }, [mergedRows, levelFilter]);

  const handleClearFlight = (): void => {
    clearRecentUiEvents();
    setBackendEntries([]);
    setReportPath(null);
    setExportError(null);
    void logsApi.clearFlight().catch(() => undefined);
  };

  const handleExportReport = async (): Promise<void> => {
    setExportError(null);
    setIsExporting(true);
    try {
      const report = await logsApi.exportFlightReport();
      if (isMountedRef.current) {
        setReportPath(report.report_md_path);
      }
      logUiEvent({
        category: "flight.report",
        level: "INFO",
        component: "FlightRecorderPanel",
        message: "Exported diagnostic session report",
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to export diagnostic report";
      if (isMountedRef.current) {
        setExportError(msg);
      }
      logUiEvent({
        category: "flight.error",
        level: "ERROR",
        component: "FlightRecorderPanel",
        message: msg,
      });
    } finally {
      if (isMountedRef.current) {
        setIsExporting(false);
      }
    }
  };

  return (
    <div
      data-testid="flight-recorder-panel"
      className="flex min-h-0 flex-1 flex-col bg-card text-foreground"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-raised px-3 py-2 text-xs">
        <div className="flex items-center gap-1">
          {FLIGHT_LEVEL_FILTERS.map((level) => {
            const active = levelFilter === level;
            return (
              <button
                key={level}
                type="button"
                data-testid={`flight-level-${level.toLowerCase()}`}
                aria-pressed={active}
                onClick={() => setLevelFilter(level)}
                className={`rounded px-2 py-0.5 text-xs font-medium transition-colors ${
                  active
                    ? "bg-primary text-primary-fg"
                    : "bg-muted-bg text-muted hover:text-foreground"
                }`}
              >
                {level}
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="ghost"
            data-testid="flight-refresh-btn"
            onClick={() => void fetchBackendEntries()}
          >
            Refresh
          </Button>
          <Button
            size="sm"
            variant="ghost"
            data-testid="flight-clear-btn"
            onClick={handleClearFlight}
          >
            Clear
          </Button>
          <Button
            size="sm"
            variant="primary"
            disabled={isExporting}
            data-testid="flight-export-btn"
            onClick={() => void handleExportReport()}
          >
            Export Session Report
          </Button>
        </div>
      </div>

      {(reportPath !== null || exportError !== null) && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-card px-3 py-1.5 text-xs">
          {reportPath !== null && (
            <span
              data-testid="flight-report-path"
              role="status"
              className="rounded border border-success/40 bg-success/10 px-2 py-0.5 font-mono text-[0.6875rem] text-success"
            >
              Report saved: {reportPath}
            </span>
          )}
          {exportError !== null && (
            <span role="alert" className="text-xs text-danger">
              {exportError}
            </span>
          )}
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-auto font-mono text-xs">
        <table className="w-full border-collapse text-left">
          <thead className="sticky top-0 border-b border-border bg-raised text-[0.6875rem] uppercase tracking-wider text-muted">
            <tr>
              <th className="px-2 py-1.5 font-medium">Timestamp</th>
              <th className="px-2 py-1.5 font-medium">Level</th>
              <th className="px-2 py-1.5 font-medium">Source</th>
              <th className="px-2 py-1.5 font-medium">Component</th>
              <th className="px-2 py-1.5 font-medium">Category</th>
              <th className="px-2 py-1.5 font-medium">Message</th>
            </tr>
          </thead>
          <tbody>
            {filteredRows.length === 0 ? (
              <tr>
                <td colSpan={6} className="px-3 py-6 text-center text-xs text-muted">
                  No flight recorder entries matching filter.
                </td>
              </tr>
            ) : (
              filteredRows.map((row) => (
                <tr
                  key={row.key}
                  data-testid="flight-entry-row"
                  className="border-b border-border/60 hover:bg-raised/60"
                >
                  <td title={row.ts} className="whitespace-nowrap px-2 py-1 text-[0.6875rem] text-muted">
                    {row.ts ? row.ts.slice(11, 23) : ""}
                  </td>
                  <td className="whitespace-nowrap px-2 py-1">
                    <span
                      className={`inline-block rounded px-1.5 py-0.5 text-[0.625rem] font-semibold ${getFlightLevelBadgeClass(
                        row.level,
                      )}`}
                    >
                      {row.level}
                    </span>
                  </td>
                  <td
                    className={`whitespace-nowrap px-2 py-1 text-[0.6875rem] font-medium ${getFlightSourceBadgeClass(
                      row.source,
                    )}`}
                  >
                    {row.source}
                  </td>
                  <td className="whitespace-nowrap px-2 py-1 text-[0.6875rem] text-foreground">
                    {row.component}
                  </td>
                  <td className="whitespace-nowrap px-2 py-1 text-[0.6875rem] text-muted">
                    {row.category}
                  </td>
                  <td className="px-2 py-1 text-xs text-foreground break-words">
                    {row.message}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
