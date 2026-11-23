import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { TaskLoopSummary } from "../../api/types";
import { TaskVerificationCard } from "./TaskVerificationCard";

afterEach(cleanup);

describe("TaskVerificationCard", () => {
  it("renders auto-fixed badge, gate pills, token savings, and collapsible diff", () => {
    const verification: TaskLoopSummary = {
      status: "verified_passed",
      attempts: 2,
      max_attempts: 3,
      files_changed: ["backend/app/calc.py"],
      unified_diff: "--- a/backend/app/calc.py\n+++ b/backend/app/calc.py\n+def mul(a, b): return a * b",
      gate_results: [
        {
          stage: "stage_0_syntax_stubs",
          tool: "syntax_and_stubs",
          passed: true,
          duration_ms: 12,
          error_excerpt: null,
        },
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

    expect(screen.getByTestId("verification-status-badge").textContent).toContain("AUTO-FIXED (2/3)");
    expect(screen.getByText(/Prompt: 3\.2K tok/)).toBeTruthy();
    expect(screen.getByText(/Log Slice: 90% saved/)).toBeTruthy();
    expect(screen.getByText(/Brain Updated ✓/)).toBeTruthy();
    expect(screen.getByText(/pytest ✓/)).toBeTruthy();

    // Diff starts collapsed and opens on click
    expect(screen.queryByTestId("verification-diff-view")).toBeNull();
    fireEvent.click(screen.getByTestId("toggle-verification-diff"));
    expect(screen.getByTestId("verification-diff-view").textContent).toContain("def mul");
  });

  it("renders halted status, halt reason, and failed gate error excerpt on click", () => {
    const verification: TaskLoopSummary = {
      status: "halted_anti_cheat",
      attempts: 1,
      max_attempts: 3,
      files_changed: ["policy.toml"],
      unified_diff: "",
      gate_results: [
        {
          stage: "stage_0_anti_cheat",
          tool: "anti_cheat",
          passed: false,
          duration_ms: 5,
          error_excerpt: "Protected path modified: policy.toml",
        },
      ],
      worker_tool: "antigravity_cli",
      prompt_tokens_estimated: 900,
      raw_log_tokens: 0,
      sliced_log_tokens: 0,
      brain_updated: false,
      halt_reason: "Attempted modification of protected path policy.toml",
    };

    render(<TaskVerificationCard verification={verification} />);

    expect(screen.getByTestId("verification-status-badge").textContent).toContain("HALTED");
    expect(screen.getByTestId("verification-halt-reason").textContent).toContain("policy.toml");
    fireEvent.click(screen.getByText(/anti_cheat ✗/));
    expect(screen.getByTestId("verification-gate-excerpt").textContent).toContain("Protected path modified");
  });

  it("renders halted_awaiting_retry_approval card and invokes retry and abort actions", async () => {
    const onRetryApproval = vi.fn().mockResolvedValue(undefined);
    const makeHalted = (): TaskLoopSummary => ({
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
      halt_reason: "Failed in stage_2_tests:pytest",
      retry_ticket: {
        ticket_id: "rt_abc123",
        project_id: "p1",
        chat_id: "c1",
        user_prompt: "Fix add()",
        failed_stage: "stage_2_tests:pytest",
        error_code: "VERIFICATION_FAILED",
        error_output: "AssertionError: expected 4 got 5",
        files_changed: ["backend/app/calc.py"],
        attempt_number: 1,
        tokens_in_so_far: 1500,
        tokens_out_so_far: 320,
        suggested_action: "Review the verification error and click Retry Once or Abort.",
        created_at: "2026-11-24T00:00:00Z",
        status: "pending",
      },
    });

    render(
      <TaskVerificationCard
        verification={makeHalted()}
        onRetryApproval={onRetryApproval}
      />,
    );

    expect(screen.getByTestId("retry-approval-panel").textContent).toContain(
      "Halted — Confirmation Required (0 extra tokens spent)",
    );
    fireEvent.change(screen.getByTestId("retry-approval-guidance-input"), {
      target: { value: "Check off-by-one" },
    });
    fireEvent.click(screen.getByTestId("retry-approval-confirm-btn"));

    await waitFor(() => {
      expect(onRetryApproval).toHaveBeenCalledWith({
        ticket_id: "rt_abc123",
        decision: "retry",
        additional_guidance: "Check off-by-one",
      });
    });

    cleanup();
    const onAbort = vi.fn().mockResolvedValue(undefined);
    render(
      <TaskVerificationCard
        verification={makeHalted()}
        onRetryApproval={onAbort}
      />,
    );
    fireEvent.click(screen.getByTestId("retry-approval-abort-btn"));
    await waitFor(() => {
      expect(onAbort).toHaveBeenCalledWith({
        ticket_id: "rt_abc123",
        decision: "abort",
        additional_guidance: undefined,
      });
    });
  });
});
