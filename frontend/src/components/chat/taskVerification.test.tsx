import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import type { TaskLoopSummary } from "../../api/types";
import { TaskVerificationCard } from "./TaskVerificationCard";

afterEach(cleanup);

describe("TaskVerificationCard", () => {
  it("renders minimal 1-line passing status bar without gate pills and toggles diff on click", () => {
    const verification: TaskLoopSummary = {
      status: "verified_passed",
      attempts: 1,
      max_attempts: 3,
      files_changed: ["backend/app/calc.py"],
      unified_diff: "--- a/backend/app/calc.py\n+++ b/backend/app/calc.py\n+def mul(a, b): return a * b",
      gate_results: [
        {
          stage: "stage_2_tests",
          tool: "pytest",
          passed: true,
          duration_ms: 145,
          error_excerpt: null,
        },
      ],
      worker_tool: "antigravity_cli",
      prompt_tokens_estimated: 3200,
      raw_log_tokens: 1000,
      sliced_log_tokens: 100,
      brain_updated: true,
      halt_reason: null,
    };

    render(<TaskVerificationCard verification={verification} />);

    expect(screen.getByTestId("verification-status-badge").textContent).toContain("✓ Verified");
    expect(screen.getByText(/1 file/)).toBeTruthy();
    expect(screen.queryByTestId("verification-gate-pills")).toBeNull();

    expect(screen.queryByTestId("verification-diff-view")).toBeNull();
    fireEvent.click(screen.getByTestId("toggle-verification-diff"));
    expect(screen.getByTestId("verification-diff-view").textContent).toContain("def mul");
  });

  it("renders a clean minimal crimson error box on failure with no gate pills or retry clutter", () => {
    const verification: TaskLoopSummary = {
      status: "halted_awaiting_retry_approval",
      attempts: 1,
      max_attempts: 3,
      files_changed: ["backend/app/calc.py"],
      unified_diff: "",
      gate_results: [
        {
          stage: "stage_2_tests",
          tool: "pytest",
          passed: false,
          duration_ms: 85,
          error_excerpt: "AssertionError: expected 4 got 5",
        },
      ],
      worker_tool: "antigravity_cli",
      prompt_tokens_estimated: 1200,
      raw_log_tokens: 400,
      sliced_log_tokens: 80,
      brain_updated: false,
      halt_reason: "Failed in stage_2_tests:pytest: AssertionError",
    };

    render(<TaskVerificationCard verification={verification} />);

    expect(screen.getByTestId("verification-halt-reason").textContent).toContain(
      "Failed in stage_2_tests:pytest: AssertionError",
    );
    expect(screen.queryByTestId("verification-gate-pills")).toBeNull();
    expect(screen.queryByTestId("retry-approval-panel")).toBeNull();
    expect(screen.getByTestId("copy-verification-error")).toBeTruthy();
  });
});
