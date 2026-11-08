import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { createEmptySnapshot, useRunStore } from "../../store/run";
import {
  CANONICAL_GATES,
  GateChips,
  ModuleDag,
  PipelineView,
  formatModuleStatus,
  layoutDag,
  type GateResultRow,
  type ModuleNode,
} from "./PipelineView";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("layoutDag", () => {
  it("computes layered layout for a diamond DAG", () => {
    const modules: ModuleNode[] = [
      { id: "A", order_index: 1, title: "Module A", dependencies: [] },
      { id: "B", order_index: 2, title: "Module B", dependencies: ["A"] },
      { id: "C", order_index: 3, title: "Module C", dependencies: ["A"] },
      { id: "D", order_index: 4, title: "Module D", dependencies: ["B", "C"] },
    ];

    const result = layoutDag(modules);

    expect(result.hasCycle).toBe(false);
    expect(result.nodes).toHaveLength(4);
    expect(result.edges).toHaveLength(4);

    const nodeA = result.nodes.find((n) => n.id === "A")!;
    const nodeB = result.nodes.find((n) => n.id === "B")!;
    const nodeC = result.nodes.find((n) => n.id === "C")!;
    const nodeD = result.nodes.find((n) => n.id === "D")!;

    expect(nodeA.depth).toBe(0);
    expect(nodeB.depth).toBe(1);
    expect(nodeC.depth).toBe(1);
    expect(nodeD.depth).toBe(2);

    // B and C are in same depth layer, sorted by order_index
    expect(nodeB.layerIndex).toBe(0);
    expect(nodeC.layerIndex).toBe(1);

    // Positions follow coordinate formulas
    expect(nodeA.x).toBeLessThan(nodeB.x);
    expect(nodeB.x).toBe(nodeC.x);
    expect(nodeB.y).toBeLessThan(nodeC.y);
    expect(nodeC.x).toBeLessThan(nodeD.x);

    // Cubic Bézier edge paths exist
    expect(result.edges).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ from: "A", to: "B" }),
        expect.objectContaining({ from: "A", to: "C" }),
        expect.objectContaining({ from: "B", to: "D" }),
        expect.objectContaining({ from: "C", to: "D" }),
      ])
    );
    for (const edge of result.edges) {
      expect(edge.path).toMatch(/^M \d+ \d+ C \d+ \d+, \d+ \d+, \d+ \d+$/);
    }
  });

  it("computes layered layout for a linear chain", () => {
    const modules: ModuleNode[] = [
      { id: "M1", order_index: 1, title: "First", dependencies: [] },
      { id: "M2", order_index: 2, title: "Second", dependencies: ["M1"] },
      { id: "M3", order_index: 3, title: "Third", dependencies: ["M2"] },
    ];

    const result = layoutDag(modules);

    expect(result.hasCycle).toBe(false);
    expect(result.nodes).toHaveLength(3);
    expect(result.edges).toHaveLength(2);

    expect(result.nodes[0]!.depth).toBe(0);
    expect(result.nodes[1]!.depth).toBe(1);
    expect(result.nodes[2]!.depth).toBe(2);
  });

  it("handles disconnected nodes gracefully in a single column", () => {
    const modules: ModuleNode[] = [
      { id: "X", order_index: 1, title: "Module X", dependencies: [] },
      { id: "Y", order_index: 2, title: "Module Y", dependencies: [] },
      { id: "Z", order_index: 3, title: "Module Z", dependencies: [] },
    ];

    const result = layoutDag(modules);

    expect(result.hasCycle).toBe(false);
    expect(result.nodes).toHaveLength(3);
    expect(result.edges).toHaveLength(0);

    for (const node of result.nodes) {
      expect(node.depth).toBe(0);
    }
    expect(result.nodes[0]!.layerIndex).toBe(0);
    expect(result.nodes[1]!.layerIndex).toBe(1);
    expect(result.nodes[2]!.layerIndex).toBe(2);
  });

  it("detects cycles, ignores back-edges, and sets hasCycle to true", () => {
    const modules: ModuleNode[] = [
      { id: "A", order_index: 1, title: "Module A", dependencies: ["B"] },
      { id: "B", order_index: 2, title: "Module B", dependencies: ["A"] },
    ];

    const result = layoutDag(modules);

    expect(result.hasCycle).toBe(true);
    expect(result.nodes).toHaveLength(2);
    // Back edge was ignored, so no infinite loop and valid positions assigned
    expect(typeof result.nodes[0]!.x).toBe("number");
    expect(typeof result.nodes[1]!.x).toBe("number");
  });

  it("returns zero dimensions for empty modules array", () => {
    const result = layoutDag([]);
    expect(result.nodes).toEqual([]);
    expect(result.edges).toEqual([]);
    expect(result.width).toBe(0);
    expect(result.height).toBe(0);
    expect(result.hasCycle).toBe(false);
  });
});

describe("ModuleDag Component", () => {
  const sampleModules: ModuleNode[] = [
    {
      id: "mod-1",
      order_index: 1,
      title: "Authentication Core",
      status: "PASSED",
      dependencies: [],
      code_attempts: 2,
    },
    {
      id: "mod-2",
      order_index: 2,
      title: "Data Store Migration",
      status: "HALTED",
      dependencies: ["mod-1"],
      code_attempts: 3,
      manual_override: true,
    },
  ];

  it("renders SVG with accessible name and hidden table alternative", () => {
    render(<ModuleDag modules={sampleModules} currentModuleId="mod-1" />);

    // SVG accessible image label
    const svgImg = screen.getByRole("img", {
      name: /Module dependency graph: 2 modules, 1 dependencies/i,
    });
    expect(svgImg).toBeInTheDocument();

    // Visually hidden accessible table
    const table = screen.getByRole("table", { hidden: true });
    expect(table).toBeInTheDocument();
    expect(within(table).getByText("Module dependency graph details")).toBeInTheDocument();
    expect(within(table).getByText("Authentication Core")).toBeInTheDocument();
    expect(within(table).getByText("Data Store Migration")).toBeInTheDocument();
  });

  it("renders status, attempts badge, manual override badge, and highlights current module", () => {
    render(
      <ModuleDag
        modules={sampleModules}
        currentModuleId="mod-1"
        selectedModuleId="mod-2"
      />
    );

    // Status icon + text
    expect(screen.getByText("✔ PASSED")).toBeInTheDocument();
    expect(screen.getByText("✖ HALTED")).toBeInTheDocument();

    // Attempts badges
    expect(screen.getByText("attempt 2/5")).toBeInTheDocument();
    expect(screen.getByText("attempt 3/5")).toBeInTheDocument();

    // Manual override badge
    expect(screen.getByText("manual override")).toBeInTheDocument();

    // Node buttons
    const node1 = screen.getByRole("button", {
      name: /Module #1: Authentication Core, Status: ✔ PASSED/i,
    });
    expect(node1).toHaveAttribute("data-current", "true");
    expect(node1).toHaveAttribute("aria-pressed", "false");

    const node2 = screen.getByRole("button", {
      name: /Module #2: Data Store Migration, Status: ✖ HALTED/i,
    });
    expect(node2).toHaveAttribute("aria-pressed", "true");
  });

  it("handles mouse click and keyboard selection (Enter/Space)", () => {
    const handleSelect = vi.fn();
    render(<ModuleDag modules={sampleModules} onSelect={handleSelect} />);

    const node1 = screen.getByRole("button", {
      name: /Module #1: Authentication Core/i,
    });
    const node2 = screen.getByRole("button", {
      name: /Module #2: Data Store Migration/i,
    });

    // Click
    fireEvent.click(node1);
    expect(handleSelect).toHaveBeenCalledWith("mod-1");

    // Enter key
    fireEvent.keyDown(node2, { key: "Enter" });
    expect(handleSelect).toHaveBeenCalledWith("mod-2");

    // Space key
    fireEvent.keyDown(node1, { key: " " });
    expect(handleSelect).toHaveBeenCalledWith("mod-1");
  });
});

describe("GateChips Component", () => {
  it("renders all 13 canonical gates in strict order", () => {
    render(<GateChips results={[]} />);

    const chips = screen.getAllByText(/— not run/);
    expect(chips).toHaveLength(13);

    for (const gate of CANONICAL_GATES) {
      expect(screen.getByText(gate)).toBeInTheDocument();
    }
  });

  it("displays missing gates as '— not run'", () => {
    const results: GateResultRow[] = [
      { gate: "P0", status: "PASSED", duration_ms: 120 },
      { gate: "G1", status: "FAILED", duration_ms: 300, findings_count: 2 },
    ];

    render(<GateChips results={results} />);

    // P0 and G1 are run
    expect(screen.getByText("✔ PASSED")).toBeInTheDocument();
    expect(screen.getByText("✖ FAILED")).toBeInTheDocument();

    // 11 other gates are 'not run'
    const notRunChips = screen.getAllByText("— not run");
    expect(notRunChips).toHaveLength(11);
  });

  it("displays degraded tooltip for DEGRADED or SKIPPED_DEGRADED gates", () => {
    const results: GateResultRow[] = [
      {
        gate: "G3",
        status: "SKIPPED_DEGRADED",
        degraded_reason: "Semgrep binary not found in PATH",
      },
    ];

    render(<GateChips results={results} />);

    const degradedChip = screen.getByTitle("Semgrep binary not found in PATH");
    expect(degradedChip).toBeInTheDocument();
    expect(degradedChip).toHaveTextContent("G3");
    expect(degradedChip).toHaveTextContent("⚠ DEGRADED");
  });

  it("renders FAILED gates as buttons and triggers onOpenGate on click", () => {
    const handleOpenGate = vi.fn();
    const results: GateResultRow[] = [
      {
        gate: "G2",
        status: "FAILED",
        duration_ms: 450,
        findings_count: 3,
      },
    ];

    render(<GateChips results={results} onOpenGate={handleOpenGate} />);

    const failedButton = screen.getByRole("button", {
      name: /Open gate G2 failures/i,
    });
    expect(failedButton).toBeInTheDocument();
    expect(failedButton).toHaveTextContent("✖ FAILED");
    expect(failedButton).toHaveTextContent("(3 findings)");
    expect(failedButton).toHaveTextContent("450ms");

    fireEvent.click(failedButton);
    expect(handleOpenGate).toHaveBeenCalledWith("G2");
  });
});

describe("PipelineView Component", () => {
  const projectId = "proj-test";

  beforeEach(() => {
    // Reset stores
    useRunStore.setState({
      byProject: {},
      loading: false,
      error: null,
    });
    useProjectsStore.setState({
      projects: [],
      activeProjectId: projectId,
      loading: false,
      error: null,
    });
    usePlanningStore.setState({
      plan: null,
    });
  });

  it("renders empty state when no modules exist", () => {
    render(<PipelineView projectId={projectId} />);

    expect(screen.getByText("No pipeline modules")).toBeInTheDocument();
    expect(
      screen.getByText("Plan has not been approved or has no modules yet.")
    ).toBeInTheDocument();
  });

  it("renders pipeline DAG and selected module card with attempts and details", () => {
    const testModules: ModuleNode[] = [
      {
        id: "mod-auth",
        order_index: 1,
        title: "User Auth",
        status: "PASSED",
        kind: "CODE",
        risk_tags: ["SECURITY", "CORE"],
        acceptance_criteria: ["Must validate password", "Must issue JWT"],
        dependencies: [],
      },
      {
        id: "mod-api",
        order_index: 2,
        title: "REST Endpoints",
        status: "HALTED",
        kind: "CODE",
        dependencies: ["mod-auth"],
      },
    ];

    const snapshot = createEmptySnapshot();
    snapshot.modules = [
      {
        id: "mod-auth",
        order_index: 1,
        title: "User Auth",
        status: "PASSED",
        code_attempts: 1,
        kind: "CODE",
      },
      {
        id: "mod-api",
        order_index: 2,
        title: "REST Endpoints",
        status: "HALTED",
        code_attempts: 2,
        kind: "CODE",
      },
    ];
    snapshot.currentModuleId = "mod-api";
    snapshot.attempts["mod-api"] = [
      {
        id: "att-1",
        module_id: "mod-api",
        number: 1,
        ladder_level: 1,
        passed: false,
        failure_class: "LINT_FAILURE",
        failure_fingerprint: "fp-12345",
        created_at: "2026-11-08T12:00:00Z",
        finished_at: "2026-11-08T12:05:00Z",
      },
    ];

    useRunStore.setState({
      byProject: {
        [projectId]: snapshot,
      },
    });

    const handleOpenInspector = vi.fn();
    const handleViewHaltReport = vi.fn();

    render(
      <PipelineView
        projectId={projectId}
        modules={testModules}
        onOpenInspector={handleOpenInspector}
        onViewHaltReport={handleViewHaltReport}
      />
    );

    // Left DAG
    expect(screen.getByText("Pipeline DAG")).toBeInTheDocument();
    expect(screen.getByText("Status Legend:")).toBeInTheDocument();

    // Right Card (default selected is currentModuleId = mod-api)
    const cardSection = screen.getByRole("region", {
      name: /Selected module details/i,
    });
    expect(within(cardSection).getByText("#2")).toBeInTheDocument();
    expect(within(cardSection).getByText("REST Endpoints")).toBeInTheDocument();

    // Attempts table
    expect(within(cardSection).getByText("#1")).toBeInTheDocument();
    expect(within(cardSection).getByText("L1")).toBeInTheDocument();
    expect(within(cardSection).getByText("LINT_FAILURE")).toBeInTheDocument();
    expect(within(cardSection).getByText("fp-12345")).toBeInTheDocument();

    // Inspector and Halt report buttons
    const inspectBtn = screen.getByRole("button", { name: /Open inspector/i });
    expect(inspectBtn).toBeInTheDocument();
    fireEvent.click(inspectBtn);
    expect(handleOpenInspector).toHaveBeenCalledWith("mod-api");

    const haltReportBtn = screen.getByRole("button", {
      name: /View halt report/i,
    });
    expect(haltReportBtn).toBeInTheDocument();
    fireEvent.click(haltReportBtn);
    expect(handleViewHaltReport).toHaveBeenCalledWith("mod-api");
  });

  it("updates live when module_status_changed event is applied to run store", () => {
    const snapshot = createEmptySnapshot();
    snapshot.modules = [
      {
        id: "mod-core",
        order_index: 1,
        title: "Core Service",
        status: "IN_PROGRESS",
        code_attempts: 1,
        kind: "CODE",
      },
    ];
    snapshot.currentModuleId = "mod-core";

    useRunStore.setState({
      byProject: {
        [projectId]: snapshot,
      },
    });

    render(<PipelineView projectId={projectId} />);

    // Initially IN_PROGRESS
    expect(screen.getAllByText("● IN_PROGRESS").length).toBeGreaterThan(0);

    // Stream event arrives inside act to flush React state updates
    act(() => {
      useRunStore.getState().applyEvent({
        seq: 1,
        event_seq: 1,
        project_id: projectId,
        type: "module_status_changed",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          module_id: "mod-core",
          order_index: 1,
          status: "PASSED",
          code_attempts: 2,
        },
      });
    });

    // Live update reflected in UI without polling
    expect(screen.getAllByText("✔ PASSED").length).toBeGreaterThan(0);
    expect(screen.getByText("attempt 2/5")).toBeInTheDocument();
  });

  it("triggers loadState when manual Refresh button is clicked", () => {
    const loadStateMock = vi.fn().mockResolvedValue(undefined);
    useRunStore.setState({
      byProject: {},
      loadState: loadStateMock,
    });

    render(<PipelineView projectId={projectId} />);

    const refreshButton = screen.getByRole("button", { name: /Refresh/i });
    fireEvent.click(refreshButton);

    expect(loadStateMock).toHaveBeenCalledWith(projectId);
  });
});

describe("formatModuleStatus helper", () => {
  it("formats all canonical statuses deterministically", () => {
    expect(formatModuleStatus("PASSED")).toEqual({
      icon: "✔",
      text: "PASSED",
      label: "✔ PASSED",
    });
    expect(formatModuleStatus("HALTED")).toEqual({
      icon: "✖",
      text: "HALTED",
      label: "✖ HALTED",
    });
    expect(formatModuleStatus("DIRTY")).toEqual({
      icon: "⚠",
      text: "DIRTY",
      label: "⚠ DIRTY",
    });
    expect(formatModuleStatus("IN_PROGRESS")).toEqual({
      icon: "●",
      text: "IN_PROGRESS",
      label: "● IN_PROGRESS",
    });
    expect(formatModuleStatus("READY")).toEqual({
      icon: "▶",
      text: "READY",
      label: "▶ READY",
    });
    expect(formatModuleStatus("SKIPPED")).toEqual({
      icon: "⊘",
      text: "SKIPPED",
      label: "⊘ SKIPPED",
    });
    expect(formatModuleStatus("SUPERSEDED")).toEqual({
      icon: "↷",
      text: "SUPERSEDED",
      label: "↷ SUPERSEDED",
    });
    expect(formatModuleStatus("PENDING")).toEqual({
      icon: "○",
      text: "PENDING",
      label: "○ PENDING",
    });
  });
});
