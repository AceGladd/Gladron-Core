import { cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { StreamEvent } from "../../api/events";
import { useProjectsStore } from "../../store/projects";
import { useSessionStore } from "../../store/session";
import {
  useTelemetryStore,
  type TelemetryLine,
} from "../../store/telemetry";
import { TelemetryDock, useVirtualList } from "./telemetry";

beforeAll(() => {
  if (typeof ResizeObserver === "undefined") {
    class MockResizeObserver {
      observe(): void {}
      unobserve(): void {}
      disconnect(): void {}
    }
    Object.defineProperty(globalThis, "ResizeObserver", {
      writable: true,
      configurable: true,
      value: MockResizeObserver,
    });
  }
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function createMockLine(id: number, level: TelemetryLine["level"] = "info", text?: string): TelemetryLine {
  return {
    id,
    ts: "2026-11-08T12:00:00.000Z",
    level,
    source: "worker",
    text: text ?? `Line ${id} log text`,
  };
}

describe("TelemetryDock & Virtual List", () => {
  beforeEach(() => {
    useSessionStore.setState({
      status: "ready",
      wsStatus: "open",
      lastSeq: 0,
      error: null,
    });

    useProjectsStore.setState({
      projects: [
        {
          id: "p1",
          name: "Project 1",
          repo_path: "C:/p1",
          base_branch: "master",
          created_at: "2026-11-08T00:00:00Z",
        },
      ],
      activeProjectId: "p1",
      loading: false,
      error: null,
    });

    useTelemetryStore.setState({
      byProject: {
        p1: {
          lines: [
            createMockLine(1, "info", "Starting compile process"),
            createMockLine(2, "warn", "Unused variable detected"),
            createMockLine(3, "error", "Syntax error at line 42"),
            createMockLine(4, "success", "Build completed successfully"),
          ],
          queue: [],
          paused: false,
          counters: {
            info: 1,
            warn: 1,
            error: 1,
            success: 1,
          },
        },
      },
      filters: {
        levels: [],
        sources: [],
        text: "",
      },
    });
  });

  describe("Virtual List Math for 100,000 Rows", () => {
    it("renders only a small window (< 80 DOM rows) and scrolling changes window", () => {
      const hugeLines: TelemetryLine[] = [];
      for (let i = 1; i <= 100000; i++) {
        hugeLines.push(createMockLine(i, "info", `Log event sequence #${i}`));
      }

      useTelemetryStore.setState({
        byProject: {
          p1: {
            lines: hugeLines,
            queue: [],
            paused: false,
            counters: { info: 100000, warn: 0, error: 0, success: 0 },
          },
        },
      });

      render(<TelemetryDock projectId="p1" />);

      const logRegion = screen.getByRole("log");
      const initialRows = logRegion.querySelectorAll("[title]");

      // Must render only a window of rows, strictly less than 80
      expect(initialRows.length).toBeLessThan(80);
      expect(initialRows.length).toBeGreaterThan(0);
      const firstRowTitle = initialRows[0]?.getAttribute("title");

      // Scroll container down to row 5000 (5000 * 20px = 100000px)
      fireEvent.scroll(logRegion, { target: { scrollTop: 100000 } });

      const scrolledRows = logRegion.querySelectorAll("[title]");
      expect(scrolledRows.length).toBeLessThan(80);
      expect(scrolledRows.length).toBeGreaterThan(0);

      // The window of items has moved
      expect(scrolledRows[0]?.getAttribute("title")).not.toBe(firstRowTitle);
      expect(scrolledRows[0]?.getAttribute("title")).toContain("sequence #");
    });

    it("useVirtualList hook returns correct zero bounds when count is 0", () => {
      const containerRef = { current: document.createElement("div") };
      const { result } = renderHook(() => useVirtualList({ count: 0, containerRef }));

      expect(result.current.totalHeight).toBe(0);
      expect(result.current.startIndex).toBe(0);
      expect(result.current.endIndex).toBe(0);
      expect(result.current.offsetTop).toBe(0);
    });
  });

  describe("Level and Source Filters & Debounced Search", () => {
    it("filters lines by level and source", () => {
      render(<TelemetryDock projectId="p1" />);

      // Initially all 4 lines are rendered
      expect(screen.getByText("Starting compile process")).toBeInTheDocument();
      expect(screen.getByText("Syntax error at line 42")).toBeInTheDocument();

      // Click "Error" level filter chip
      const errorChip = screen.getByRole("button", { name: /Error/ });
      fireEvent.click(errorChip);

      // Now only error is visible
      expect(screen.getByText("Syntax error at line 42")).toBeInTheDocument();
      expect(screen.queryByText("Starting compile process")).not.toBeInTheDocument();

      // Untoggle error chip
      fireEvent.click(errorChip);
      expect(screen.getByText("Starting compile process")).toBeInTheDocument();

      // Change source to Gate
      const sourceSelect = screen.getByLabelText("Filter by source");
      fireEvent.change(sourceSelect, { target: { value: "gate" } });

      // All initial lines were worker source, so none visible now
      expect(screen.queryByText("Starting compile process")).not.toBeInTheDocument();
    });

    it("debounces search input by 150 ms and reduces visible set", async () => {
      render(<TelemetryDock projectId="p1" />);

      const searchInput = screen.getByPlaceholderText("Search logs...");
      fireEvent.change(searchInput, { target: { value: "Syntax" } });

      // Before debounce settles
      await waitFor(() => {
        expect(screen.getByText("Syntax error at line 42")).toBeInTheDocument();
        expect(screen.queryByText("Starting compile process")).not.toBeInTheDocument();
      }, { timeout: 400 });
    });
  });

  describe("Pause Scroll Queues and Resume Flushes", () => {
    it("queues events when paused and flushes them on resume", () => {
      render(<TelemetryDock projectId="p1" />);

      const pauseButton = screen.getByRole("button", { name: "Pause scroll" });
      fireEvent.click(pauseButton);

      // Verify button switched to Resume
      expect(screen.getByRole("button", { name: "Resume" })).toBeInTheDocument();

      // Apply incoming event while paused
      const newEvent: StreamEvent = {
        seq: 1,
        event_seq: 1,
        project_id: "p1",
        type: "worker_output",
        timestamp: "2026-11-08T12:01:00.000Z",
        payload: { module_id: "m1", attempt_number: 1, text: "Queued background output" },
      };
      useTelemetryStore.getState().applyEvent(newEvent);

      // Event should be in queue, not in visible DOM yet
      expect(screen.queryByText("Queued background output")).not.toBeInTheDocument();

      // Resume scroll
      const resumeButton = screen.getByRole("button", { name: "Resume" });
      fireEvent.click(resumeButton);

      // Flushed into active lines
      expect(screen.getByText("Queued background output")).toBeInTheDocument();
    });
  });

  describe("Follow-Tail Behavior", () => {
    it("disables follow tail when user manually scrolls up away from bottom", () => {
      render(<TelemetryDock projectId="p1" />);

      const followSwitch = screen.getByRole("switch", { name: "Follow tail" });
      expect(followSwitch).toHaveAttribute("aria-checked", "true");

      const logRegion = screen.getByRole("log");

      // User scrolls up far from bottom: scrollHeight=1000, scrollTop=100, clientHeight=400
      // Distance = 1000 - 100 - 400 = 500px > 40px
      Object.defineProperty(logRegion, "scrollHeight", { value: 1000, configurable: true });
      Object.defineProperty(logRegion, "clientHeight", { value: 400, configurable: true });
      fireEvent.scroll(logRegion, { target: { scrollTop: 100 } });

      // Follow tail should now be turned off
      expect(followSwitch).toHaveAttribute("aria-checked", "false");
    });
  });

  describe("Clipboard Copy & Capping at 5000", () => {
    it("copies current filtered lines up to 5000 and displays success toast", async () => {
      const writeTextMock = vi.fn().mockResolvedValue(undefined);
      Object.assign(navigator, {
        clipboard: {
          writeText: writeTextMock,
        },
      });

      // Generate 6000 lines
      const manyLines: TelemetryLine[] = [];
      for (let i = 1; i <= 6000; i++) {
        manyLines.push(createMockLine(i, "info", `Line entry #${i}`));
      }
      useTelemetryStore.setState({
        byProject: {
          p1: {
            lines: manyLines,
            queue: [],
            paused: false,
            counters: { info: 6000, warn: 0, error: 0, success: 0 },
          },
        },
      });

      render(<TelemetryDock projectId="p1" />);

      const copyButton = screen.getByRole("button", { name: "Copy" });
      fireEvent.click(copyButton);

      await waitFor(() => {
        expect(writeTextMock).toHaveBeenCalledTimes(1);
      });

      const writtenText = writeTextMock.mock.calls[0]?.[0] as string;
      const writtenLines = writtenText.split("\n");
      // Capped at 5000
      expect(writtenLines.length).toBe(5000);

      expect(screen.getByText("Copied 5000 lines")).toBeInTheDocument();
    });

    it("displays error toast on clipboard rejection", async () => {
      const writeTextMock = vi.fn().mockRejectedValue(new Error("Permission denied"));
      Object.assign(navigator, {
        clipboard: {
          writeText: writeTextMock,
        },
      });

      render(<TelemetryDock projectId="p1" />);

      const copyButton = screen.getByRole("button", { name: "Copy" });
      fireEvent.click(copyButton);

      await waitFor(() => {
        expect(screen.getByText("Failed to copy lines")).toBeInTheDocument();
      });
    });
  });

  describe("Clear Action", () => {
    it("clears telemetry lines when clicking Clear", () => {
      render(<TelemetryDock projectId="p1" />);

      expect(screen.getByText("Starting compile process")).toBeInTheDocument();

      const clearButton = screen.getByRole("button", { name: "Clear" });
      fireEvent.click(clearButton);

      expect(screen.queryByText("Starting compile process")).not.toBeInTheDocument();
      expect(screen.getByText(/Total:/).parentElement).toHaveTextContent("Total: 0");
    });
  });

  describe("Security: Hostile Text & HTML Escaping", () => {
    it("renders malicious HTML/script strings as literal text and creates no DOM elements", () => {
      const malicious = '<img src="x" onerror="window.__hacked=true" /> <script>alert(1)</script>';
      useTelemetryStore.setState({
        byProject: {
          p1: {
            lines: [createMockLine(999, "warn", malicious)],
            queue: [],
            paused: false,
            counters: { info: 0, warn: 1, error: 0, success: 0 },
          },
        },
      });

      render(<TelemetryDock projectId="p1" />);

      // No <img> or <script> elements should be injected
      expect(document.querySelector("img")).toBeNull();
      expect(document.querySelector("script")).toBeNull();

      // Malicious string is rendered safely as pure text
      expect(screen.getByText(malicious)).toBeInTheDocument();
    });
  });

  describe("Level Text Tags (U5: Not Color-Only)", () => {
    it("displays textual level tags alongside icons", () => {
      render(<TelemetryDock projectId="p1" />);

      expect(screen.getByText("INFO")).toBeInTheDocument();
      expect(screen.getByText("WARN")).toBeInTheDocument();
      expect(screen.getByText("ERR")).toBeInTheDocument();
      expect(screen.getByText("OK")).toBeInTheDocument();
    });
  });

  describe("Finding Row Interaction", () => {
    it("calls onOpenFinding callback when a finding row is clicked", () => {
      const onOpenFinding = vi.fn();
      const findingLine: TelemetryLine = {
        id: 101,
        ts: "2026-11-08T12:00:00Z",
        level: "error",
        source: "finding",
        gate: "G3",
        severity: "HIGH",
        text: "[G3 HIGH] SEC_001 at src/app.py:10 — SQL injection",
      };

      useTelemetryStore.setState({
        byProject: {
          p1: {
            lines: [findingLine],
            queue: [],
            paused: false,
            counters: { info: 0, warn: 0, error: 1, success: 0 },
          },
        },
      });

      render(<TelemetryDock projectId="p1" onOpenFinding={onOpenFinding} />);

      const row = screen.getByRole("button", { name: /SQL injection/ });
      fireEvent.click(row);

      expect(onOpenFinding).toHaveBeenCalledWith(findingLine);
    });
  });

  describe("Footer Status & Error Counter", () => {
    it("displays connection state, total, visible, and dropped counts", () => {
      render(<TelemetryDock projectId="p1" />);

      expect(screen.getByText("open")).toBeInTheDocument();
      expect(screen.getByText(/Total:/).parentElement).toHaveTextContent("Total: 4");
      expect(screen.getByText(/Visible:/).parentElement).toHaveTextContent("Visible: 4");
      expect(screen.getByText(/Dropped:/).parentElement).toHaveTextContent("Dropped: 0");

      // Error counter with aria-live="polite"
      const errorCounter = screen.getByText("Errors: 1");
      expect(errorCounter).toHaveAttribute("aria-live", "polite");
    });
  });

  describe("Performance Guard for 100,000 Lines", () => {
    it("mounts and renders dock with 100,000 lines within 1 second in jsdom", () => {
      const largeSet: TelemetryLine[] = [];
      for (let i = 1; i <= 100000; i++) {
        largeSet.push(createMockLine(i, "info", `Telemetry line index ${i}`));
      }

      useTelemetryStore.setState({
        byProject: {
          p1: {
            lines: largeSet,
            queue: [],
            paused: false,
            counters: { info: 100000, warn: 0, error: 0, success: 0 },
          },
        },
      });

      const t0 = performance.now();
      render(<TelemetryDock projectId="p1" />);
      const t1 = performance.now();

      const elapsed = t1 - t0;
      expect(elapsed).toBeLessThan(1000);
    });
  });
});
