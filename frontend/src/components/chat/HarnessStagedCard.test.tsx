import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { HarnessUpdateResponse } from "../../api/types";
import { HarnessStagedCard } from "./HarnessStagedCard";

afterEach(() => {
  cleanup();
});

const VERIFIED_RESPONSE: HarnessUpdateResponse = {
  resolved_mode: "update",
  stage_id: "stg_abc123",
  ask_response: null,
  change_result: {
    accepted: true,
    unified_diff: "--- a/src/Header.tsx\n+++ b/src/Header.tsx\n@@ -1,2 +1,2 @@\n-const a = 1;\n+const a = 2;",
    files_touched: ["src/Header.tsx"],
    verification_summary: "All gates passed",
    assistant_summary: "Fixed mobile navbar overflow in Header.tsx.",
    attempts: 1,
    review_verdict: {
      approved: true,
      blocking_issues: [],
      non_blocking_notes: [],
      reviewer_model: "gemini-pro",
      cross_family: true,
      risk_level: "HIGH",
    },
    halt_report: null,
  },
};

describe("HarnessStagedCard", () => {
  it("renders verified diff, review badge, and triggers Apply/Rollback without cost counters", () => {
    const onApply = vi.fn();
    const onRollback = vi.fn();
    const onDismiss = vi.fn();

    render(
      <HarnessStagedCard
        promptText="Fix mobile navbar overflow"
        response={VERIFIED_RESPONSE}
        stageStatus="staged"
        busy={false}
        actionError={null}
        onApply={onApply}
        onRollback={onRollback}
        onDismiss={onDismiss}
      />,
    );

    const card = screen.getByTestId("harness-staged-card");
    expect(card.textContent).toContain("Verified Update");
    expect(card.textContent).toContain("Cross-Model Reviewed");
    expect(card.textContent).toContain("src/Header.tsx");
    expect(card.textContent).toContain("Fixed mobile navbar overflow in Header.tsx.");
    expect(screen.getByTestId("harness-diff-content").textContent).toContain("+const a = 2;");

    // Explicitly enforce user preference: zero token/CPAC/cost/savings counters
    expect(card.textContent).not.toMatch(/CPAC|\$|tokens?|savings?|cache\s*hit/i);

    fireEvent.click(screen.getByTestId("harness-apply-btn"));
    expect(onApply).toHaveBeenCalledWith("stg_abc123");

    fireEvent.click(screen.getByTestId("harness-rollback-btn"));
    expect(onRollback).toHaveBeenCalledWith("stg_abc123");

    fireEvent.click(screen.getByTestId("harness-diff-toggle"));
    expect(screen.queryByTestId("harness-diff-content")).toBeNull();
  });

  it("renders halt report and hides Apply button when verification fails", () => {
    const failedResponse: HarnessUpdateResponse = {
      resolved_mode: "update",
      stage_id: null,
      ask_response: null,
      change_result: {
        accepted: false,
        unified_diff: "",
        files_touched: [],
        verification_summary: "Syntax error on line 12",
        assistant_summary: "",
        attempts: 2,
        review_verdict: null,
        halt_report: "Stopped after repeated syntax error on line 12.",
      },
    };

    render(
      <HarnessStagedCard
        promptText="Broken change"
        response={failedResponse}
        stageStatus="staged"
        busy={false}
        actionError={null}
        onApply={vi.fn()}
        onRollback={vi.fn()}
        onDismiss={vi.fn()}
      />,
    );

    expect(screen.getByTestId("harness-staged-card").textContent).toContain("Needs Attention");
    expect(screen.getByRole("alert").textContent).toContain("repeated syntax error");
    expect(screen.queryByTestId("harness-apply-btn")).toBeNull();
  });
});
