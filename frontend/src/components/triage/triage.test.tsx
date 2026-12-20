import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AttemptCompare,
  TriageConsole,
  assignFingerprintGroups,
  extractInspectCommands,
  extractLoopAnalysis,
  isHaltedState,
  type AttemptItem,
} from "./TriageConsole";

const SAMPLE_HALT_REPORT = `# Halt Report: Module 1 — User Authentication

## Loop Analysis
Loop pattern detected: repeating failure fingerprint fp_auth_timeout across attempts 1 and 3.

## How to Inspect
\`\`\`bash
git checkout gladron/mod-1
pytest tests/test_auth.py -q
\`\`\`
`;

const SAMPLE_ATTEMPTS: AttemptItem[] = [
  {
    id: "att-1",
    module_id: "mod-1",
    number: 1,
    ladder_level: 2,
    adapter: "codex_cli",
    commit_sha: "a1b2c3d4e5f",
    passed: false,
    failure_class: "TEST_FAILURE",
    failure_fingerprint: "fp_auth_timeout",
    top_findings: ["[G3 HIGH] pytest timeout"],
  },
  {
    id: "att-2",
    module_id: "mod-1",
    number: 2,
    ladder_level: 3,
    adapter: "claude_cli",
    commit_sha: "e4f5a6b7c8d",
    passed: false,
    failure_class: "SYNTAX_ERROR",
    failure_fingerprint: "fp_syntax_error",
    top_findings: ["[G1 ERROR] invalid syntax"],
  },
  {
    id: "att-3",
    module_id: "mod-1",
    number: 3,
    ladder_level: 4,
    adapter: "codex_cli",
    commit_sha: "c7d8e9f0a1b",
    passed: false,
    failure_class: "TEST_FAILURE",
    failure_fingerprint: "fp_auth_timeout",
    top_findings: ["[G3 HIGH] pytest timeout"],
  },
];

afterEach(() => {
  cleanup();
});

describe("Triage Diagnostics and AttemptCompare", () => {
  it("identifies halted states and awaiting decision correctly", () => {
    expect(isHaltedState("HALTED_MAX_ATTEMPTS")).toBe(true);
    expect(isHaltedState("HALTED_STALLED")).toBe(true);
    expect(isHaltedState("AWAITING_DECISION")).toBe(true);
    expect(isHaltedState("IDLE")).toBe(false);
    expect(isHaltedState("RUNNING")).toBe(false);
  });

  it("extracts loop analysis and inspect commands from markdown report", () => {
    expect(extractLoopAnalysis(SAMPLE_HALT_REPORT)).toContain("fp_auth_timeout");
    expect(extractInspectCommands(SAMPLE_HALT_REPORT)).toEqual([
      "git checkout gladron/mod-1",
      "pytest tests/test_auth.py -q",
    ]);
  });

  it("assigns stable fingerprint group letters to repeated fingerprints", () => {
    const groups = assignFingerprintGroups(SAMPLE_ATTEMPTS.map((a) => a.failure_fingerprint));
    expect(groups.get("fp_auth_timeout")).toMatchObject({ letter: "A", isRepeated: true });
    expect(groups.has("fp_syntax_error")).toBe(false);
  });

  it("renders attempts and triggers onCompareDiff in AttemptCompare", () => {
    const onCompareDiff = vi.fn();
    render(
      <AttemptCompare
        attempts={SAMPLE_ATTEMPTS}
        onCompareDiff={onCompareDiff}
      />,
    );
    expect(screen.getByText("a1b2c3d")).toBeInTheDocument();
    expect(screen.getAllByText("[A]").length).toBeGreaterThanOrEqual(2);
    fireEvent.change(screen.getByLabelText("Select first attempt to compare"), {
      target: { value: "att-1" },
    });
    fireEvent.change(screen.getByLabelText("Select second attempt to compare"), {
      target: { value: "att-2" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Compare diffs/i }));
    expect(onCompareDiff).toHaveBeenCalledWith("att-1", "att-2");
  });

  it("renders standalone v2 fallback for TriageConsole when idle", () => {
    const { container } = render(<TriageConsole projectId="proj-1" />);
    expect(container.firstChild).toBeNull();
  });
});
