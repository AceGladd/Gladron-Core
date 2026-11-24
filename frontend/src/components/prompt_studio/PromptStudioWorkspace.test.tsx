import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { promptStudio as promptStudioApi } from "../../api/endpoints";
import { useProjectsStore } from "../../store/projects";
import { useSettingsStore } from "../../store/settings";
import { PromptStudioWorkspace } from "./PromptStudioWorkspace";

const SAMPLE_COMPILE_RESPONSE = {
  prompt_markdown: "# Compiled Prompt\nTarget: app/auth.py",
  zone_a: "# Repo Topology",
  zone_b: "## Primary Target Files\napp/auth.py",
  zone_c: "## Görev\nRefresh token ekle",
  files: [
    {
      path: "app/auth.py",
      mode: "full" as const,
      reason: "Hybrid RRF",
      rrf_score: 0.04,
      raw_tokens: 420,
      included_tokens: 410,
      is_dirty: false,
      is_blast_radius: false,
      symbols: ["verify_refresh_token"],
    },
    {
      path: "app/models.py",
      mode: "skeleton" as const,
      reason: "Blast Radius (1-hop)",
      rrf_score: 0.01,
      raw_tokens: 600,
      included_tokens: 180,
      is_dirty: false,
      is_blast_radius: true,
      symbols: ["UserSession"],
    },
  ],
  blast_radius_files: ["app/models.py"],
  matched_docs: ["docs/architecture.md"],
  economics: {
    raw_naive_tokens: 1200,
    compiled_tokens: 650,
    tokens_saved: 550,
    compression_pct: 45.8,
    zone_a_tokens: 120,
    zone_b_tokens: 430,
    zone_c_tokens: 100,
    zone_a_sha256: "abcdef1234567890",
    cache_lint_clean: true,
    cache_lint_warnings: [],
    complexity_tier: "tier2_coder",
    entropy_score: 0.35,
    reasoning_effort: "medium",
    engines_used: ["Hybrid RRF (BM25 + Git Co-Change + PPR)", "PageRank RepoMap"],
    index_duration_ms: 12,
  },
};

describe("PromptStudioWorkspace", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      projects: [
        {
          id: "p1",
          name: "Demo",
          repo_path: "C:/work/demo",
          base_branch: "main",
          created_at: "2026-12-06T00:00:00Z",
        },
      ],
      activeProjectId: "p1",
    });
    useSettingsStore.setState({
      showExtraProviders: false,
      securityGatesEnabled: false,
      advancedWorkspaceEnabled: false,
      catalog: {
        brands: [
          { id: "antigravity_cli", label: "Antigravity · Session Quota", keyless: true, key_set: true, local: false, models: 1, status: "ok", fetched_at: null },
          { id: "gemini", label: "Google · Gemini", keyless: false, key_set: true, local: false, models: 1, status: "ok", fetched_at: null },
          { id: "openai", label: "OpenAI", keyless: false, key_set: true, local: false, models: 1, status: "ok", fetched_at: null },
        ],
        models: [
          { id: "gemini-4-neon-high", provider: "antigravity_cli", context_window: 1000000, input_price_per_mtok: 0, output_price_per_mtok: 0, tags: ["coding"] },
          { id: "gemini-3.8-flash", provider: "gemini", context_window: 1000000, input_price_per_mtok: 0.15, output_price_per_mtok: 0.6, tags: ["coding"] },
          { id: "gpt-4o", provider: "openai", context_window: 128000, input_price_per_mtok: 2.5, output_price_per_mtok: 10, tags: ["coding"] },
        ],
      },
    });
    Object.assign(navigator, {
      clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("filters model selector to Antigravity and Google Gemini only by default", () => {
    render(<PromptStudioWorkspace projectId="p1" />);
    const select = screen.getByTestId("studio-model-select");
    expect(select.textContent).toContain("gemini-4-neon-high");
    expect(select.textContent).toContain("gemini-3.8-flash");
    expect(select.textContent).not.toContain("gpt-4o");
  });

  it("compiles a 0-token prompt, displays token savings, and supports file overrides", async () => {
    const compileSpy = vi
      .spyOn(promptStudioApi, "compile")
      .mockResolvedValue(SAMPLE_COMPILE_RESPONSE);

    render(<PromptStudioWorkspace projectId="p1" />);
    fireEvent.change(screen.getByTestId("prompt-studio-goal"), {
      target: { value: "Refresh token ekle" },
    });
    fireEvent.click(screen.getByTestId("prompt-studio-compile-btn"));

    await waitFor(() => {
      expect(screen.getByTestId("prompt-studio-output")).toHaveTextContent("Compiled Prompt");
    });
    expect(screen.getByTestId("prompt-studio-economics")).toHaveTextContent("45.8% Saved");
    expect(screen.getByTestId("prompt-studio-file-matrix")).toHaveTextContent("app/auth.py");

    fireEvent.click(screen.getByTestId("studio-file-app/models.py-exclude"));
    await waitFor(() => {
      expect(compileSpy).toHaveBeenCalledTimes(2);
    });
  });

  it("hides security verify panel by default and shows it when securityGatesEnabled is true", async () => {
    const verifySpy = vi.spyOn(promptStudioApi, "verify").mockResolvedValue({
      passed: false,
      checked_files: ["app/auth.py"],
      tier0_autofix_applied: false,
      tier0_modified_files: [],
      findings: [
        {
          gate: "anti_stub",
          severity: "HIGH",
          file: "app/auth.py",
          line: 10,
          rule_id: "G0_STUB_BODY",
          message: "empty body",
        },
      ],
      fix_prompt_markdown: "## Surgical Fix Prompt",
      raw_log_tokens: 100,
      sliced_log_tokens: 40,
      reduction_pct: 60.0,
      tools_run: ["anti_stub"],
    });

    const { rerender } = render(<PromptStudioWorkspace projectId="p1" />);
    expect(screen.queryByTestId("prompt-studio-verify-card")).toBeNull();

    useSettingsStore.setState({ securityGatesEnabled: true });
    rerender(<PromptStudioWorkspace projectId="p1" />);

    expect(screen.getByTestId("prompt-studio-verify-card")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("prompt-studio-verify-btn"));

    await waitFor(() => {
      expect(verifySpy).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("prompt-studio-copy-fix-btn")).toBeInTheDocument();
    });
  });
});
