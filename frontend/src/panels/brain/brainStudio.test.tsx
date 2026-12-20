import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { AuditFindingsTab } from "./AuditFindingsTab";
import { ComponentHealthTab } from "./ComponentHealthTab";
import { IntegrationControls } from "./IntegrationControls";
import { LivePipelineBanner } from "./LivePipelineBanner";
import { TechRadarTab } from "./TechRadarTab";

describe("Gladron Brain Studio components", () => {
  it("IntegrationControls renders 6 IDE cards and model cliff/ZDR badges", () => {
    const onToggleIde = vi.fn();
    const onSelectAll = vi.fn();
    const { container } = render(
      <IntegrationControls
        selectedIdes={["antigravity", "codex"]}
        companionEnabled={false}
        includePhaseB={true}
        selectedModel="anthropic:claude-haiku-5-5"
        effortTier="high"
        models={[
          {
            id: "claude-haiku-5-5",
            provider: "anthropic",
            zdr_supported: true,
            retention_warning: "30d",
            price_cliff_tokens: 100000,
          },
          {
            id: "gpt-6.3-astra",
            provider: "openai",
          },
          {
            id: "gemini-4-neon",
            provider: "gemini",
          },
        ]}
        disabled={false}
        onToggleIde={onToggleIde}
        onSelectAllIdes={onSelectAll}
        onToggleCompanion={vi.fn()}
        onTogglePhaseB={vi.fn()}
        onChangeModel={vi.fn()}
        onChangeEffort={vi.fn()}
        onRunPipeline={vi.fn()}
      />,
    );
    expect(screen.getByTestId("badge-zdr")).toBeInTheDocument();
    expect(screen.getByTestId("badge-retention")).toBeInTheDocument();
    expect(screen.getByTestId("badge-cliff")).toHaveTextContent("100K Cliff");
    expect(container.querySelectorAll("optgroup").length).toBe(3);
    fireEvent.click(screen.getByTestId("select-all-ides-btn"));
    expect(onSelectAll).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId("ide-card-claude"));
    expect(onToggleIde).toHaveBeenCalledWith("claude");
  });

  it("LivePipelineBanner stays blocking until ALL CHECKS GREEN", () => {
    const { rerender } = render(
      <LivePipelineBanner
        job={{
          job_id: "j1",
          project_id: "p1",
          status: "running",
          stage: "verify",
          awaiting_green: true,
          repair_cycle: 1,
          started_at: new Date().toISOString(),
          finished_at: null,
          error: null,
          events: [{ seq: 1, ts: "", stage: "verify", message: "checking...", awaiting_green: true }],
        }}
        logs={[{ seq: 1, ts: "", stage: "verify", message: "checking...", awaiting_green: true }]}
        onCancel={vi.fn()}
        onRetry={vi.fn()}
      />,
    );
    expect(screen.getByTestId("pipeline-status-text")).toHaveTextContent(
      "please wait until all checks turn GREEN",
    );

    rerender(
      <LivePipelineBanner
        job={{
          job_id: "j1",
          project_id: "p1",
          status: "completed",
          stage: "done",
          awaiting_green: false,
          repair_cycle: 1,
          started_at: new Date().toISOString(),
          finished_at: new Date().toISOString(),
          error: null,
          events: [],
        }}
        logs={[]}
        onCancel={vi.fn()}
        onRetry={vi.fn()}
      />,
    );
    expect(screen.getByTestId("pipeline-status-text")).toHaveTextContent("ALL CHECKS GREEN");
  });

  it("ComponentHealthTab renders per-component cards", () => {
    render(
      <ComponentHealthTab
        ledger={{
          project_id: "p1",
          overall_status: "GREEN",
          checked_at: "2026-12-20T00:00:00Z",
          components: [
            {
              id: "edge_binary",
              label: "Rust Edge Binary",
              status: "GREEN",
              detail: "ok",
              action_hint: "",
              latency_ms: 12,
            },
          ],
        }}
        onReverify={vi.fn()}
        onRollback={vi.fn()}
      />,
    );
    expect(screen.getByTestId("health-card-edge_binary")).toBeInTheDocument();
  });

  it("TechRadarTab and AuditFindingsTab filter and trigger Review Diff", () => {
    render(
      <TechRadarTab
        report={{
          repo_root: "/repo",
          scanned_at: "2026-12-20T00:00:00Z",
          manifests_found: ["Cargo.toml"],
          languages: ["Rust"],
          dependencies: [
            {
              name: "serde",
              ecosystem: "crates.io",
              current_version: "1.0",
              latest_stable: "1.0",
              status: "up_to_date",
              advisories: [],
              manifest: "Cargo.toml",
              checked_at: "2026-12-20T00:00:00Z",
            },
          ],
          toolchains: [],
          hazards: [
            {
              id: "h1",
              severity: "high",
              title: "Shadow rule",
              detail: "AGENTS.override.md present",
              file_path: "AGENTS.override.md",
              fix_hint: "Merge",
            },
          ],
        }}
        onRefresh={vi.fn()}
      />,
    );
    expect(screen.getByTestId("hazard-h1")).toBeInTheDocument();

    const onReview = vi.fn();
    render(
      <AuditFindingsTab
        findings={[
          {
            id: "F-001",
            severity: "high",
            category: "ide_config",
            file_path: "AGENTS.override.md",
            line_range: null,
            title: "Shadow file",
            explanation: "Shadows AGENTS.md",
            proposed_patch_diff: "# Merged",
            applied: false,
          },
        ]}
        onReviewDiff={onReview}
      />,
    );
    fireEvent.click(screen.getByTestId("review-diff-F-001"));
    expect(onReview).toHaveBeenCalledTimes(1);
  });
});
