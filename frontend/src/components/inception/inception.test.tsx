import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { memory as memoryApi } from "../../api/endpoints";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { InceptionWizard, type InceptionFork } from "./InceptionWizard";
import {
  StackChallenge,
  type StackTechnologyAssessment,
} from "./StackChallenge";

beforeAll(() => {
  if (typeof HTMLDialogElement !== "undefined") {
    HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    };
    HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
      this.removeAttribute("open");
    };
  }
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const sampleAssessments: StackTechnologyAssessment[] = [
  {
    name: "FastAPI",
    kind: "framework",
    ops_overhead: {
      rating: "LOW",
      rationale: "Lightweight ASGI server runner with low memory footprint",
      evidence: [
        {
          kind: "doc",
          detail: "Official documentation and benchmarks",
          source_url: "https://fastapi.tiangolo.com/benchmarks",
        },
      ],
    },
    windows_compat: {
      rating: "MEDIUM",
      rationale: "Requires Proactor event loop configuration on Windows",
      evidence: [],
    },
    attack_surface: {
      rating: "HIGH",
      rationale: "Exposes external HTTP REST endpoints",
      evidence: [],
    },
    footprint: {
      rating: "UNKNOWN",
      rationale: "",
      evidence: [],
    },
    recommendation: "keep",
    alternatives: [
      { name: "Flask", verified: true },
      { name: "Aiohttp", verified: false },
    ],
  },
];

const sampleForks: InceptionFork[] = [
  {
    id: "fork-db",
    question: "Choose local persistence database engine",
    blocking: true,
    reason_mandatory: "Mandatory persistence choice required by safety policy",
    options: [
      {
        id: "opt-sqlite-wal",
        label: "SQLite WAL mode",
        tradeoffs: "Single file, low latency, no daemon overhead",
        recommended: true,
        tag: "lightest",
      },
      {
        id: "opt-postgres-embedded",
        label: "Embedded Postgres",
        tradeoffs: "Full SQL power but 150 MB additional disk footprint",
        recommended: false,
      },
    ],
  },
  {
    id: "fork-async",
    question: "Concurrency strategy for background workers",
    blocking: false,
    options: [
      {
        id: "opt-asyncio",
        label: "asyncio event loop",
        tradeoffs: "High throughput cooperative multitasking",
        recommended: true,
      },
      {
        id: "opt-threads",
        label: "Thread pool executor",
        tradeoffs: "Simpler sync code but higher memory per thread",
        recommended: false,
      },
    ],
  },
];

describe("StackChallenge Component", () => {
  it("renders rating badges with both icon and text", () => {
    render(<StackChallenge assessments={sampleAssessments} />);

    // Fastapi row
    expect(screen.getByText("FastAPI")).toBeInTheDocument();

    // Check all rating badges text & icons
    const lowBadge = screen.getByText("LOW");
    expect(lowBadge.parentElement).toHaveTextContent("✔");

    const medBadge = screen.getByText("MEDIUM");
    expect(medBadge.parentElement).toHaveTextContent("⚠");

    const highBadge = screen.getByText("HIGH");
    expect(highBadge.parentElement).toHaveTextContent("✖");

    const unknownBadge = screen.getByText("UNKNOWN");
    expect(unknownBadge.parentElement).toHaveTextContent("?");
  });

  it("evidence links have rel='noopener noreferrer' and display the URL as text", () => {
    render(<StackChallenge assessments={sampleAssessments} />);

    // Open disclosure for Ops overhead
    const opsToggle = screen.getByRole("button", {
      name: /Toggle Ops overhead details/,
    });
    fireEvent.click(opsToggle);

    // Link must exist with correct rel and target
    const link = screen.getByRole("link", {
      name: "https://fastapi.tiangolo.com/benchmarks",
    });
    expect(link).toBeInTheDocument();
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(link).toHaveTextContent("https://fastapi.tiangolo.com/benchmarks");
  });

  it("displays exact verified vs unverified wording for alternatives", () => {
    render(<StackChallenge assessments={sampleAssessments} />);

    expect(screen.getByText("Keep")).toBeInTheDocument();
    expect(screen.getByText("Flask")).toBeInTheDocument();
    expect(
      screen.getByText("Verified against the same checks"),
    ).toBeInTheDocument();

    expect(screen.getByText("Aiohttp")).toBeInTheDocument();
    expect(screen.getByText("Not verified")).toBeInTheDocument();
  });

  it("explains 'no evidence collected' for UNKNOWN ratings instead of hiding", () => {
    render(<StackChallenge assessments={sampleAssessments} />);

    const footprintToggle = screen.getByRole("button", {
      name: /Toggle Footprint details/,
    });
    fireEvent.click(footprintToggle);

    expect(screen.getByText("no evidence collected")).toBeInTheDocument();
  });
});

describe("InceptionWizard Component", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      activeProjectId: "p1",
      projects: [
        {
          id: "p1",
          name: "Project 1",
          repo_path: "C:/p1",
          base_branch: "master",
          created_at: "2026-11-08T00:00:00Z",
        },
      ],
    });

    usePlanningStore.setState({
      inception: {
        forks: [],
        answers: [],
        report: null,
      },
      loading: false,
      error: null,
    });
  });

  describe("Stepper Navigation & aria-current", () => {
    it("renders 5 stepper steps and sets aria-current='step' on active step", () => {
      render(
        <InceptionWizard
          projectId="p1"
          assessments={sampleAssessments}
          forks={sampleForks}
        />,
      );

      const step1 = screen.getByRole("button", { name: /Step 1: Report/ });
      expect(step1).toHaveAttribute("aria-current", "step");

      const step2 = screen.getByRole("button", { name: /Step 2: Stack challenge/ });
      expect(step2).not.toHaveAttribute("aria-current");

      // Navigate to step 2
      fireEvent.click(screen.getByRole("button", { name: /Next: Stack challenge/ }));
      expect(step2).toHaveAttribute("aria-current", "step");
      expect(step1).not.toHaveAttribute("aria-current");
    });
  });

  describe("Step 3: Decisions, Forks, Autonomy & Lightest Option", () => {
    it("renders options in radiogroup with trade-offs, recommended badge, and mandatory marking", () => {
      render(
        <InceptionWizard
          projectId="p1"
          initialStep={3}
          assessments={sampleAssessments}
          forks={sampleForks}
        />,
      );

      // Question rendered
      expect(
        screen.getByText("Choose local persistence database engine"),
      ).toBeInTheDocument();

      // Radiogroup
      const radiogroup = screen.getAllByRole("radiogroup")[0]!;
      expect(radiogroup).toBeInTheDocument();

      // Options with label and trade-offs
      expect(screen.getByText("SQLite WAL mode")).toBeInTheDocument();
      expect(
        screen.getByText("Single file, low latency, no daemon overhead"),
      ).toBeInTheDocument();

      // Recommended badge
      expect(screen.getAllByText("Recommended").length).toBeGreaterThan(0);

      // Mandatory marking & reason
      expect(
        screen.getByText("Required decision (cannot be automated)"),
      ).toBeInTheDocument();
      expect(
        screen.getByText("Mandatory persistence choice required by safety policy"),
      ).toBeInTheDocument();
    });

    it("renders lightest option button ONLY when supported by data", () => {
      render(
        <InceptionWizard
          projectId="p1"
          initialStep={3}
          assessments={sampleAssessments}
          forks={sampleForks}
        />,
      );

      // fork-db has tag 'lightest' -> button present
      const lightestBtn = screen.getByRole("button", {
        name: "Choose the lightest/most portable option",
      });
      expect(lightestBtn).toBeInTheDocument();

      // Click it -> selects opt-sqlite-wal
      fireEvent.click(lightestBtn);
      const radio = screen.getByRole("radio", { name: /SQLite WAL mode/ });
      expect(radio).toBeChecked();
    });

    it("submits fork answer calling answerFork with correct ids and note", async () => {
      const answerForkSpy = vi
        .spyOn(usePlanningStore.getState(), "answerFork")
        .mockResolvedValueOnce();

      render(
        <InceptionWizard
          projectId="p1"
          initialStep={3}
          assessments={sampleAssessments}
          forks={sampleForks}
        />,
      );

      // Select option on fork-async
      const threadsRadio = screen.getByRole("radio", { name: /Thread pool executor/ });
      fireEvent.click(threadsRadio);

      // Type note
      const noteInput = screen.getByLabelText(
        "Note for Concurrency strategy for background workers",
      );
      fireEvent.change(noteInput, { target: { value: "Legacy sync C-extensions need threads" } });

      // Click submit
      const submitButtons = screen.getAllByRole("button", { name: "Submit answer" });
      fireEvent.click(submitButtons[1]!);

      await waitFor(() => {
        expect(answerForkSpy).toHaveBeenCalledWith("p1", {
          fork_id: "fork-async",
          option_id: "opt-threads",
          note: "Legacy sync C-extensions need threads",
        });
      });
    });

    it("autonomy reference cards display mandatory-ask text under silent autopilot", () => {
      render(
        <InceptionWizard
          projectId="p1"
          initialStep={3}
          assessments={sampleAssessments}
          forks={sampleForks}
        />,
      );

      expect(screen.getByText("Strict Architect")).toBeInTheDocument();
      expect(screen.getByText("Collaborative Partner")).toBeInTheDocument();
      expect(screen.getByText("Silent Autopilot")).toBeInTheDocument();

      expect(
        screen.getByText(
          /It still asks about: license conflicts, unsafe vulnerability dead ends, destructive actions, contract changes, anything weakening a gate/i,
        ),
      ).toBeInTheDocument();
    });

    it("blocks navigating to step 4 when pending forks exist", () => {
      render(
        <InceptionWizard
          projectId="p1"
          initialStep={3}
          assessments={sampleAssessments}
          forks={sampleForks}
        />,
      );

      const nextBtn = screen.getByRole("button", {
        name: /Next: Footprint & ADRs/,
      });
      expect(nextBtn).toBeDisabled();

      expect(
        screen.getByText(/Pending forks block moving to step 4/),
      ).toBeInTheDocument();
    });
  });

  describe("Step 4: Footprint Modeling & ADRs", () => {
    it("displays footprint badges and explicit ESTIMATE wording on packaging options", () => {
      render(
        <InceptionWizard
          projectId="p1"
          initialStep={4}
          assessments={sampleAssessments}
          forks={[]}
        />,
      );

      // Footprint classification badges
      expect(screen.getAllByText("MEASURED").length).toBeGreaterThan(0);
      expect(screen.getAllByText("ESTIMATE").length).toBeGreaterThan(0);
      expect(screen.getByText("UNKNOWN")).toBeInTheDocument();

      // Packaging explicit wording
      expect(
        screen.getAllByText("ESTIMATE — build a trial package to know").length,
      ).toBeGreaterThan(0);
    });

    it("confirms ADR acceptance and calls acceptAdr endpoint", async () => {
      const acceptAdrSpy = vi
        .spyOn(memoryApi, "acceptAdr")
        .mockResolvedValueOnce({
          key: "ADR-001",
          title: "Use Native Windows 11 API via Strict Subprocess Isolation",
          date: "2026-11-08",
          markdown: "# ADR 001",
          status: "ACCEPTED",
        });

      render(
        <InceptionWizard
          projectId="p1"
          initialStep={4}
          assessments={sampleAssessments}
          forks={[]}
        />,
      );

      expect(screen.getByText("ADR-001")).toBeInTheDocument();
      expect(screen.getByText("PROPOSED")).toBeInTheDocument();
      expect(screen.getByText("no_posix_apis: true")).toBeInTheDocument();

      const acceptBtn = screen.getByRole("button", { name: "Accept ADR" });
      fireEvent.click(acceptBtn);

      // Confirm dialog opens
      const confirmDialogBtn = screen.getByRole("button", { name: "Confirm" });
      fireEvent.click(confirmDialogBtn);

      await waitFor(() => {
        expect(acceptAdrSpy).toHaveBeenCalledWith("p1", "ADR-001");
      });

      expect(screen.getByText("ACCEPTED")).toBeInTheDocument();
    });
  });

  describe("Step 5: Plan Review Integration", () => {
    it("renders PlanReview in step 5", () => {
      render(
        <InceptionWizard
          projectId="p1"
          initialStep={5}
          assessments={sampleAssessments}
          forks={[]}
        />,
      );

      expect(screen.getByText("Step 5: Architectural Plan Review")).toBeInTheDocument();
      expect(screen.getByText("Proposed Architecture Plan")).toBeInTheDocument();
    });
  });
});
