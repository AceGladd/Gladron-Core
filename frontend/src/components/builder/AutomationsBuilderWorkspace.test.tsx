import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { builder as builderApi, rulesHub as rulesHubApi } from "../../api/endpoints";
import type { BuilderSessionState, RulesOverviewResponse } from "../../api/types";
import { AutomationsBuilderWorkspace } from "./AutomationsBuilderWorkspace";

const sampleBuilderState: BuilderSessionState = {
  session_id: "sess-1",
  step: 4,
  project_id: "proj-1",
  project_name: "DemoFactory",
  description: "Zero to done demo",
  folder_path: "C:/demo",
  rules_confirmed: true,
  pacing_mode: "pause_each",
  status: "paused_approval",
  active_prompt_index: null,
  last_completed_index: 1,
  prompts: [
    {
      index: 1,
      title: "Scaffold backend",
      content: "Create FastAPI app",
      source_file: null,
      status: "PASSED",
      attempts: 1,
      worker_tool: "antigravity_cli",
      provider: "antigravity_cli",
      model: "gemini-4-neon-medium",
      used_fallback: false,
      files_changed: ["app/main.py"],
      gate_results: [],
      summary: "Done",
      error: null,
      completed_at: "2026-11-22T10:00:00Z",
    },
    {
      index: 2,
      title: "Add tests",
      content: "Add pytest suite",
      source_file: null,
      status: "PAUSED_APPROVAL",
      attempts: 0,
      worker_tool: null,
      provider: null,
      model: null,
      used_fallback: false,
      files_changed: [],
      gate_results: [],
      summary: null,
      error: null,
      completed_at: null,
    },
  ],
  inspection: null,
  deep_analysis: null,
  quota: {
    five_hour_remaining_pct: 85,
    weekly_remaining_pct: 92,
    five_hour_used: 6,
    five_hour_limit: 40,
    weekly_used: 20,
    weekly_limit: 250,
    five_hour_threshold_pct: 10,
    weekly_threshold_pct: 20,
    rate_limit_detected: false,
    should_pause: false,
    pause_reason: null,
    live_cli_telemetry: {},
  },
  active_provider: "antigravity_cli",
  active_model: "gemini-4-neon-medium",
  active_tool_id: "antigravity_cli",
  pause_message: "Prompt #1 Completed ✓ — Continue to Prompt #2",
  updated_at: "2026-11-22T10:00:00Z",
};

const sampleRulesOverview: RulesOverviewResponse = {
  global_path: "global_brain/Rules.md",
  project_id: "proj-1",
  global_markdown: "# Rules\n\n- [output] MANDATORY: Keep responses under 200 chars.",
  project_markdown: "# Rules\n\n- Run pytest before commit.",
  merged_markdown: "# Rules\n\n- [output] MANDATORY: Keep responses under 200 chars.\n- Run pytest before commit.",
};

describe("AutomationsBuilderWorkspace", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders Rules Hub + Zero-to-Done Builder, saves rules, and shows bottom approval bar", async () => {
    vi.spyOn(builderApi, "state").mockResolvedValue(sampleBuilderState);
    vi.spyOn(rulesHubApi, "overview").mockResolvedValue(sampleRulesOverview);
    const saveSpy = vi.spyOn(rulesHubApi, "formatAndSave").mockResolvedValue({
      target: "global",
      formatted_rule: "- Never run git push.",
      added: true,
      used_llm: false,
      global_markdown: `${sampleRulesOverview.global_markdown}\n- Never run git push.`,
      project_markdown: sampleRulesOverview.project_markdown,
      merged_markdown: `${sampleRulesOverview.merged_markdown}\n- Never run git push.`,
    });

    render(
      <AutomationsBuilderWorkspace
        projects={[
          {
            id: "proj-1",
            name: "DemoFactory",
            repo_path: "C:/demo",
            base_branch: "main",
            created_at: "2026-11-22T09:00:00Z",
          },
        ]}
        activeProjectId="proj-1"
        onBackToChat={vi.fn()}
        onOpenSettings={vi.fn()}
        onHandoffComplete={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("builder-bottom-action-bar")).toBeTruthy();
    });

    expect(screen.getByTestId("builder-active-model-badge").textContent).toContain(
      "Active: antigravity_cli · gemini-4-neon-medium (CLI)",
    );
    expect(screen.getByTestId("builder-continue-next-btn").textContent).toContain(
      "Prompt #1 Completed ✓ — Continue to Prompt #2",
    );
    expect(screen.getByTestId("builder-run-next-5-btn")).toBeTruthy();
    expect(screen.getByTestId("builder-run-all-quota-btn")).toBeTruthy();
    expect(screen.getByTestId("builder-switch-model-btn")).toBeTruthy();

    fireEvent.change(screen.getByTestId("rules-hub-input"), {
      target: { value: "Never run git push" },
    });
    fireEvent.click(screen.getByTestId("approve-save-rule-btn"));

    await waitFor(() => {
      expect(saveSpy).toHaveBeenCalledWith({
        target: "global",
        raw_text: "Never run git push",
      });
    });
  });

  it("shows Retry Failed Prompt button and dispatches retry_current when a prompt failed", async () => {
    const failedState: BuilderSessionState = {
      ...sampleBuilderState,
      status: "failed",
      prompts: [
        sampleBuilderState.prompts[0]!,
        {
          ...sampleBuilderState.prompts[1]!,
          status: "FAILED",
          error: "clippy warning found",
        },
      ],
    };
    vi.spyOn(builderApi, "state").mockResolvedValue(failedState);
    vi.spyOn(rulesHubApi, "overview").mockResolvedValue(sampleRulesOverview);
    const runSpy = vi.spyOn(builderApi, "run").mockResolvedValue(sampleBuilderState);

    render(
      <AutomationsBuilderWorkspace
        projects={[]}
        activeProjectId="proj-1"
        onBackToChat={vi.fn()}
        onOpenSettings={vi.fn()}
        onHandoffComplete={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("builder-continue-next-btn").textContent).toContain(
        "Retry Failed Prompt #2",
      );
    });

    fireEvent.click(screen.getByTestId("builder-continue-next-btn"));
    await waitFor(() => {
      expect(runSpy).toHaveBeenCalledWith("retry_current", "pause_each");
    });
  });
});
