import * as api from "../../api/brainApi";
import { StartupSplash } from "../../components/ui/StartupSplash";
import { FleetSidebar } from "./FleetSidebar";
import { MemoryInspectorTab } from "./MemoryInspectorTab";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AuditFindingsTab } from "./AuditFindingsTab";
import { ComponentHealthTab } from "./ComponentHealthTab";
import { IntegrationControls } from "./IntegrationControls";
import { LivePipelineBanner } from "./LivePipelineBanner";
import { TechRadarTab } from "./TechRadarTab";
import { SettingsModal } from "../../components/settings/SettingsModal";

afterEach(cleanup);

describe("Gladron Brain Studio components", () => {
  it("IntegrationControls renders 6 IDE cards and model cliff/ZDR badges", () => {
    const onToggleIde = vi.fn();
    const onSelectAll = vi.fn();
    const changeEffort = vi.fn();
    const changeModel = vi.fn();
    const { container, rerender } = render(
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
          {
            id: "gemini-3.1-flash-image-preview",
            provider: "gemini",
          },
          {
            id: "gemini-3.5-transcribe",
            provider: "gemini",
          },
          {
            id: "gpt-6.2-sol",
            provider: "codex_cli",
          },
          {
            id: "gpt-6.2-sol:high",
            provider: "codex_cli",
          },
          {
            id: "gpt-6.2-sol:low",
            provider: "codex_cli",
          },
        ]}
        disabled={false}
        onToggleIde={onToggleIde}
        onSelectAllIdes={onSelectAll}
        onToggleCompanion={vi.fn()}
        onTogglePhaseB={vi.fn()}
        onChangeModel={changeModel}
        onChangeEffort={changeEffort}
        onRunPipeline={vi.fn()}
      />,
    );
    expect(screen.getByTestId("badge-zdr")).toBeInTheDocument();
    expect(screen.getByTestId("badge-retention")).toBeInTheDocument();
    expect(screen.getByTestId("badge-cliff")).toHaveTextContent("100K Cliff");

    const sourceSelect = screen.getByTestId<HTMLSelectElement>("brain-source-select");
    expect(Array.from(sourceSelect.options).map((o) => o.value)).toEqual([
      "anthropic",
      "openai",
      "gemini",
      "codex_cli",
    ]);
    expect(container.querySelectorAll("optgroup").length).toBe(1);

    fireEvent.change(sourceSelect, { target: { value: "openai" } });
    expect(changeModel).toHaveBeenCalledWith("openai:gpt-6.3-astra");
    fireEvent.change(sourceSelect, { target: { value: "codex_cli" } });
    expect(changeModel).toHaveBeenCalledWith("codex_cli:gpt-6.2-sol");

    expect(screen.queryByTestId("effort-xhigh")).toBeNull();
    rerender(
      <IntegrationControls
        selectedIdes={["antigravity", "codex"]}
        companionEnabled={false}
        includePhaseB={true}
        selectedModel="codex_cli:gpt-6.2-sol"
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
          {
            id: "gpt-6.2-sol",
            provider: "codex_cli",
          },
        ]}
        disabled={false}
        onToggleIde={onToggleIde}
        onSelectAllIdes={onSelectAll}
        onToggleCompanion={vi.fn()}
        onTogglePhaseB={vi.fn()}
        onChangeModel={changeModel}
        onChangeEffort={changeEffort}
        onRunPipeline={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("effort-xhigh"));
    expect(changeEffort).toHaveBeenCalledWith("xhigh");
    expect(screen.getByRole("button", { name: "Pro" })).toBeDisabled();
    fireEvent.click(screen.getByTestId("select-all-ides-btn"));
    expect(onSelectAll).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("ide-card-claude")).toBeNull();
    fireEvent.click(screen.getByTestId("add-ide-panel-toggle"));
    expect(screen.getByTestId("add-ide-panel")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("ide-card-claude"));
    expect(onToggleIde).toHaveBeenCalledWith("claude");
    fireEvent.click(screen.getByTestId("ide-card-codex"));
    expect(onToggleIde).not.toHaveBeenCalledWith("codex");
    fireEvent.click(screen.getByTestId("ide-card-toggle-codex"));
    expect(onToggleIde).toHaveBeenCalledWith("codex");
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

    const search = screen.getByRole("searchbox", { name: "Search dependencies" });
    fireEvent.change(search, { target: { value: "other" } });
    expect(screen.queryByText("serde")).toBeNull();
    fireEvent.change(search, { target: { value: "SER" } });
    expect(screen.getByText("serde")).toBeInTheDocument();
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
    fireEvent.click(screen.getByTestId("severity-filter-critical"));
    expect(screen.queryByTestId("finding-card-F-001")).toBeNull();
    fireEvent.click(screen.getByTestId("severity-filter-high"));
    fireEvent.click(screen.getByTestId("review-diff-F-001"));
    expect(onReview).toHaveBeenCalledTimes(1);
  });

  it("IntegrationControls enforces mandatory AI and opens Settings when no models are configured", () => {
    const onOpenSettings = vi.fn();
    render(
      <IntegrationControls
        selectedIdes={["antigravity"]}
        companionEnabled={false}
        selectedModel=""
        effortTier="medium"
        models={[]}
        disabled={false}
        onToggleIde={vi.fn()}
        onOpenSettings={onOpenSettings}
        onToggleCompanion={vi.fn()}
        onChangeModel={vi.fn()}
        onChangeEffort={vi.fn()}
        onRunPipeline={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("phase-b-toggle")).toBeNull();
    expect(screen.getByTestId("ai-required-warning")).toBeInTheDocument();
    expect(screen.getByTestId("run-pipeline-btn")).toBeDisabled();
    fireEvent.click(screen.getByTestId("open-settings-ai-btn"));
    expect(onOpenSettings).toHaveBeenCalledTimes(1);
  });

  it("TechRadarTab renders SARIF scanners and AuditFindingsTab renders Risk Score & Cross-Model badges", () => {
    render(
      <TechRadarTab
        report={{
          repo_root: "/repo",
          scanned_at: "2026-12-21T00:00:00Z",
          manifests_found: ["pyproject.toml"],
          languages: ["Python"],
          dependencies: [],
          toolchains: [],
          hazards: [],
          sarif_summary: {
            tools: [
              {
                tool: "builtin-sql-rls",
                status: "complete",
                findings_count: 1,
                duration_ms: 8,
                detail: "Scanned 1 migration",
              },
            ],
            findings: [
              {
                schema_version: "gladron.finding/1",
                tool: "builtin-sql-rls",
                rule_id: "SQL-RLS-001",
                family: "sql.rls-missing",
                severity: "high",
                file_path: "migrations/001.sql",
                line: 1,
                message: "Missing RLS",
                ai_eligible: true,
              },
            ],
          },
        }}
        onRefresh={vi.fn()}
      />,
    );
    expect(screen.getByTestId("sarif-scanner-summary")).toHaveTextContent("builtin-sql-rls: 1 (complete)");

    render(
      <AuditFindingsTab
        report={{
          repo_root: "/repo",
          model_used: "anthropic:claude-sonnet-5-5",
          completed_at: "2026-12-21T00:00:00Z",
          read_only_enforced: true,
          ai_executed: true,
          verification_mode: "cross_model_verified",
          skeptic_model: "openai:gpt-6.3-astra",
          filtered_false_positives: 2,
          findings: [],
        }}
        findings={[
          {
            id: "AI-001",
            severity: "high",
            category: "security",
            file_path: "src/auth.py",
            line_range: "10-15",
            title: "Unnormalized auth claim",
            explanation: "Claim should be normalized.",
            proposed_patch_diff: null,
            applied: false,
            invariant: "Canonicalize claims before comparison.",
            verification: "pytest tests/test_auth.py",
            risk_score: 76,
            cross_model_verified: true,
            span_id: "S-01",
          },
        ]}
        onReviewDiff={vi.fn()}
      />,
    );
    expect(screen.getByTestId("cross-model-badge")).toHaveTextContent("openai:gpt-6.3-astra");
    expect(screen.getByTestId("risk-score-AI-001")).toHaveTextContent("Risk 76/100");
    expect(screen.getByText(/Canonicalize claims before comparison/)).toBeInTheDocument();
  });

  it("SettingsModal in v2 studio mode shows only Providers, CLI Tools, and System Doctor without legacy v1 tabs", () => {
    render(<SettingsModal open={true} onClose={vi.fn()} studioMode="v2" />);
    expect(screen.getByTestId("settings-nav-providers")).toBeInTheDocument();
    expect(screen.getByTestId("settings-nav-workers")).toBeInTheDocument();
    expect(screen.getByTestId("settings-nav-doctor")).toBeInTheDocument();
    expect(screen.queryByTestId("settings-nav-general")).toBeNull();
    expect(screen.queryByTestId("settings-nav-models")).toBeNull();
    expect(screen.queryByTestId("settings-nav-project")).toBeNull();
    expect(screen.getByTestId("tab-providers")).toBeInTheDocument();
    expect(screen.getByTestId("open-custom-endpoint-btn")).toBeInTheDocument();
  });
});

describe("Studio interactions", () => {
  afterEach(() => { vi.restoreAllMocks(); });

  it("preserves launcher shortcuts and the remembered choice callback", () => {
    const choose = vi.fn();
    const remember = vi.fn();
    render(<StartupSplash ready onSelectPanel={choose} onToggleRemember={remember} />);
    fireEvent.click(screen.getByTestId("remember-choice-checkbox"));
    expect(remember).toHaveBeenCalledWith(true);
    fireEvent.keyDown(window, { key: "1" });
    fireEvent.keyDown(window, { key: "2" });
    expect(choose.mock.calls).toEqual([["brain"], ["core"]]);
    expect(screen.getByTestId("window-titlebar")).toHaveAttribute("data-tauri-drag-region");
  });

  it("submits a trimmed repository and preserves selected adapters and companion", async () => {
    const attach = vi.fn().mockResolvedValue(undefined);
    render(<FleetSidebar projects={[]} selectedId={null} selectedIdes={["codex"]} languages={[]}
      healthByProject={{}} companionEnabled onSelect={vi.fn()} onAttach={attach} onUpgradeAll={vi.fn()} />);
    const button = screen.getByTestId("attach-project-btn");
    expect(button).toBeDisabled();
    fireEvent.change(screen.getByTestId("attach-repo-input"), { target: { value: "  example  " } });
    fireEvent.click(button);
    expect(attach).toHaveBeenCalledWith("example", ["codex"], true);
    expect(await screen.findByDisplayValue("")).toBeInTheDocument();
  });

  it("requests the selected memory tier and displays temporal metadata", async () => {
    vi.spyOn(api, "fetchProjectMemory").mockResolvedValue({
      files: { "tasks.jsonl": '{"status":"active","valid_from":"2026-01-01"}' },
    });
    const recall = vi.spyOn(api, "recallProjectMemory").mockResolvedValue({ result: { count: 2 } });
    render(<MemoryInspectorTab projectId="p1" />);
    expect(await screen.findByText("valid_from · 2026-01-01")).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("recall-query-input"), { target: { value: "a, b" } });
    for (const mode of ["search", "timeline", "get"]) {
      fireEvent.click(screen.getByRole("button", { name: mode }));
      fireEvent.click(screen.getByTestId("recall-run-btn"));
      expect(await screen.findByText(/"count": 2/)).toBeInTheDocument();
      expect(recall).toHaveBeenLastCalledWith("p1", {
        query: "a, b", mode, ...(mode === "search" ? {} : { ids: ["a", "b"] }),
      });
    }
  });

  it("exposes blocking verification status and console controls", async () => {
    const cancel = vi.fn();
    const logs = [{ seq: 1, ts: "", stage: "sync", message: "Wiring hooks", awaiting_green: true }];
    const write = vi.fn().mockResolvedValue(undefined);
    const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: write } });
    try {
      render(<LivePipelineBanner job={{
        job_id: "j", project_id: "p", status: "running", stage: "sync", awaiting_green: true,
        repair_cycle: 0, started_at: "2026-01-01T00:00:00Z", finished_at: null, error: null, events: logs,
      }} logs={logs} onCancel={cancel} onRetry={vi.fn()} />);
      expect(screen.getByText("Integrate & Wire")).toHaveAttribute("aria-current", "step");
      fireEvent.click(screen.getByRole("button", { name: "Logs (1)" }));
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      expect(await screen.findByText("Copied")).toBeInTheDocument();
      expect(write).toHaveBeenCalledWith("[sync] Wiring hooks");
      fireEvent.click(screen.getByTestId("pipeline-cancel-btn"));
      expect(cancel).toHaveBeenCalledOnce();
    } finally {
      if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });
});
