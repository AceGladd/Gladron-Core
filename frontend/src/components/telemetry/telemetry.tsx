/**
 * TelemetryDock component rendering high-throughput streaming events using a custom virtual list.
 */

import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactElement,
  type UIEvent,
} from "react";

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

  // Local state for search debounce, follow-tail, and clipboard toast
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

  return (
    <div
      className={`flex h-full flex-col border border-border bg-card text-foreground ${
        className ?? ""
      }`.trim()}
    >
      {/* Header with Filter Chips, Search, Controls & Error Counter */}
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-card px-3 py-2 text-xs">
        {/* Left: Level chips & Source menu */}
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

        {/* Middle & Right: Search, Pause, Follow, Copy, Clear, Error Live Region */}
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
      </header>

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
                  <span className="mr-2 text-[10px] text-muted select-none">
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
      <footer className="flex items-center justify-between border-t border-border bg-card px-3 py-1 text-[11px] text-muted">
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
    </div>
  );
}
