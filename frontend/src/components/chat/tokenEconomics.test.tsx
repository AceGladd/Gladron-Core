import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { ProjectEconomicsSummary, TaskLoopSummary } from "../../api/types";
import { TaskVerificationCard } from "./TaskVerificationCard";
import { TokenEconomicsBar } from "./TokenEconomicsBar";

describe("V7 TokenEconomicsBar & TaskVerificationCard", () => {
  it("renders live token economics metrics when total_tasks > 0", () => {
    const summary: ProjectEconomicsSummary = {
      project_id: "proj-v7",
      total_tasks: 5,
      verified_green_tasks: 4,
      green_rate: 0.8,
      avg_tokens_per_green_task: 2800,
      avg_cost_per_green_task_usd: 0.01,
      overall_cache_hit_ratio: 0.84,
      log_compression_pct: 93,
      tier0_zero_token_saves: 4,
      gear1_share: 0.6,
      gear2_share: 0.4,
    };

    render(<TokenEconomicsBar summary={summary} />);
    expect(screen.getByTestId("token-economics-bar")).toBeTruthy();
    expect(screen.getByTestId("econ-green-rate").textContent).toContain("80%");
    expect(screen.getByTestId("econ-avg-tokens").textContent).toContain("2.8K tok");
    expect(screen.getByTestId("econ-cache-hit").textContent).toContain("84%");
    expect(screen.getByTestId("econ-log-slice").textContent).toContain("93%");
    expect(screen.getByTestId("econ-tier0-saves").textContent).toContain("4");
  });

  it("hides TokenEconomicsBar when total_tasks === 0", () => {
    const empty: ProjectEconomicsSummary = {
      project_id: "proj-v7",
      total_tasks: 0,
      verified_green_tasks: 0,
      green_rate: 0,
      avg_tokens_per_green_task: 0,
      avg_cost_per_green_task_usd: 0,
      overall_cache_hit_ratio: 0,
      log_compression_pct: 0,
      tier0_zero_token_saves: 0,
      gear1_share: 0,
      gear2_share: 0,
    };
    const { container } = render(<TokenEconomicsBar summary={empty} />);
    expect(container.firstChild).toBeNull();
  });

  it("renders V7 gear, diff coverage, and flake badges on TaskVerificationCard", () => {
    const verification: TaskLoopSummary = {
      status: "verified_passed",
      attempts: 1,
      max_attempts: 3,
      files_changed: ["src/billing.py"],
      unified_diff: "+def ok(): return 1",
      gate_results: [
        { stage: "stage_1", tool: "ruff", passed: true, duration_ms: 80, error_excerpt: null },
      ],
      worker_tool: "claude_code",
      prompt_tokens_estimated: 1850,
      raw_log_tokens: 2000,
      sliced_log_tokens: 160,
      brain_updated: true,
      halt_reason: null,
      gear_used: "tier0",
      diff_coverage_pct: 92,
      flakes_quarantined: 1,
    };

    render(<TaskVerificationCard verification={verification} />);
    expect(screen.getByTestId("verification-gear-badge").textContent).toContain(
      "Tier-0 Auto-Fixed (0 tok)",
    );
    expect(screen.getByTestId("verification-diff-cov").textContent).toContain("92%");
    expect(screen.getByTestId("verification-flakes").textContent).toContain("1");
  });
});
