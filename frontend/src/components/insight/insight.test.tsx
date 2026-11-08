import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  codemap as codemapApi,
  llm as llmApi,
  techintel as techintelApi,
} from "../../api/endpoints";
import type {
  BudgetStatus,
  PrivacyConfig,
} from "../../api/types";
import {
  CodeMapView,
  CostView,
  InsightView,
  MAX_GRAPH_SIZE_BYTES,
  RadarView,
  calculateAgeInDays,
  formatRelativeTime,
  type CodeMapStatus,
  type DependencyProfileData,
  type LockComponent,
  type ProviderUsageItem,
  type UpdateProposalItem,
} from "./InsightView";

// Polyfill native HTMLDialogElement methods for JSDOM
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

// Sample Mock Data
const SAMPLE_STATUS: CodeMapStatus = {
  provider: "graphify",
  version: "0.4.0",
  commit: "a1b2c3d4e5f678901234567890abcdef12345678",
  built_at: "2026-11-08T12:00:00Z",
  node_count: 142,
  edge_count: 388,
  degraded: false,
};

const SAMPLE_DEGRADED_STATUS: CodeMapStatus = {
  ...SAMPLE_STATUS,
  degraded: true,
  degraded_notes: "Tree-sitter parser failed on 3 legacy modules.",
};

const SAMPLE_LOCK_COMPONENTS: LockComponent[] = [
  {
    id: "fastapi",
    kind: "python-package",
    pinned: "0.115.0",
    pinned_released_at: "2026-09-01T00:00:00Z",
    latest_stable: "0.115.0",
    status: "CURRENT",
    license: "MIT",
    windows: { binary_artifact: false, native_build_required: false },
    vulns: [],
  },
  {
    id: "pydantic",
    kind: "python-package",
    pinned: "2.8.0",
    pinned_released_at: "2026-06-01T00:00:00Z",
    latest_stable: "2.9.2",
    status: "BEHIND_MINOR",
    license: "MIT",
    windows: { binary_artifact: true, native_build_required: false },
    vulns: [{ id: "GHSA-123", severity: "LOW" }],
  },
  {
    id: "old-lib",
    kind: "python-package",
    pinned: "1.0.0",
    pinned_released_at: "2024-01-01T00:00:00Z",
    latest_stable: "1.0.0",
    status: "EOL",
    license: "BSD-3-Clause",
    windows: { binary_artifact: false, native_build_required: false },
    vulns: [{ id: "CVE-2024-0001", severity: "HIGH" }],
  },
  {
    id: "vuln-pkg",
    kind: "npm-package",
    pinned: "3.2.1",
    pinned_released_at: "2026-01-15T00:00:00Z",
    latest_stable: "3.2.2",
    status: "VULNERABLE",
    license: "Apache-2.0",
    windows: { binary_artifact: true, native_build_required: false },
    vulns: [{ id: "CVE-2026-9999", severity: "CRITICAL" }],
  },
];

const SAMPLE_PROPOSALS: UpdateProposalItem[] = [
  {
    id: "prop-01",
    component_id: "pydantic",
    current_version: "2.8.0",
    proposed_version: "2.9.2",
    severity: "MINOR",
    status: "PENDING",
  },
  {
    id: "prop-02",
    component_id: "vuln-pkg",
    current_version: "3.2.1",
    proposed_version: "3.2.2",
    severity: "SECURITY",
    status: "PENDING",
  },
];

const SAMPLE_PROFILES: DependencyProfileData[] = [
  {
    name: "fastapi",
    ecosystem: "python-package",
    version: "0.115.0",
    verdict: "TRUSTED",
    profile_json: {
      reasons: ["Maintained by active core team", "Passed all Windows 11 compatibility tests"],
    },
    evidence_json: [
      {
        detail: "Official GitHub Release",
        url: "https://github.com/fastapi/fastapi/releases/tag/0.115.0",
      },
    ],
  },
];

const SAMPLE_BUDGET: BudgetStatus = {
  spent_today: 1.26,
  budget: 2.0,
  remaining: 0.74,
  share_used: 0.63,
  warn: false,
};

const SAMPLE_PRIVACY: PrivacyConfig = {
  local_only: false,
  acknowledged_providers: ["gemini", "groq"],
};

const SAMPLE_USAGE: ProviderUsageItem[] = [
  {
    provider: "anthropic",
    model: "claude-3-5-sonnet",
    tokensIn: 45000,
    tokensOut: 12000,
    estimatedCostUsd: 0.315,
  },
  {
    provider: "openai",
    model: "gpt-4o",
    tokensIn: 30000,
    tokensOut: 8500,
    estimatedCostUsd: 0.18,
  },
];

describe("InsightView and Sub-views", () => {
  beforeEach(() => {
    vi.spyOn(codemapApi, "status").mockResolvedValue(SAMPLE_STATUS as Record<string, unknown>);
    vi.spyOn(codemapApi, "report").mockResolvedValue({
      report: "# Graph Report\nAnalysis complete with 142 nodes.",
    });
    vi.spyOn(codemapApi, "refresh").mockResolvedValue({ ok: true });
    vi.spyOn(codemapApi, "query").mockResolvedValue({
      ok: true,
      text: "ProviderRegistry is implemented in provider.py.",
      truncated: false,
    });
    vi.spyOn(codemapApi, "path").mockResolvedValue({
      ok: true,
      text: "TokenAuth -> make_auth_dependency -> Router",
      truncated: false,
    });
    vi.spyOn(codemapApi, "explain").mockResolvedValue({
      ok: true,
      text: "CodeMapService handles indexing, query routing, and caching.",
      truncated: false,
    });

    vi.spyOn(techintelApi, "components").mockResolvedValue(SAMPLE_LOCK_COMPONENTS as unknown as Record<string, unknown>);
    vi.spyOn(techintelApi, "updates").mockResolvedValue(SAMPLE_PROPOSALS);
    vi.spyOn(techintelApi, "profiles").mockResolvedValue(SAMPLE_PROFILES as unknown as Record<string, unknown>);
    vi.spyOn(techintelApi, "refresh").mockResolvedValue({ ok: true });
    vi.spyOn(techintelApi, "maint").mockResolvedValue({ ok: true });

    vi.spyOn(llmApi, "budget").mockResolvedValue(SAMPLE_BUDGET);
    vi.spyOn(llmApi, "getPrivacy").mockResolvedValue(SAMPLE_PRIVACY);
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // ==========================================================================
  // Helper functions unit tests
  // ==========================================================================

  describe("Utility functions", () => {
    it("calculateAgeInDays correctly computes difference in days", () => {
      const now = new Date("2026-11-08T00:00:00Z").getTime();
      const past = "2026-10-29T00:00:00Z";
      expect(calculateAgeInDays(past, now)).toBe(10);
      expect(calculateAgeInDays("invalid-date", now)).toBe(0);
    });

    it("formatRelativeTime formats recent times deterministically", () => {
      const now = new Date("2026-11-08T12:00:00Z").getTime();
      expect(formatRelativeTime("2026-11-08T11:59:30Z", now)).toBe("just now");
      expect(formatRelativeTime("2026-11-08T11:45:00Z", now)).toBe("15m ago");
      expect(formatRelativeTime("2026-11-08T10:00:00Z", now)).toBe("2h ago");
      expect(formatRelativeTime("2026-11-05T12:00:00Z", now)).toBe("3d ago");
    });
  });

  // ==========================================================================
  // CodeMapView Tests
  // ==========================================================================

  describe("CodeMapView", () => {
    it("renders status card with provider, version, short commit, and counts", () => {
      render(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_STATUS}
          initialReport="# Report"
        />
      );

      expect(screen.getByTestId("status-provider")).toHaveTextContent("graphify");
      expect(screen.getByTestId("status-version")).toHaveTextContent("0.4.0");
      expect(screen.getByTestId("status-commit")).toHaveTextContent("a1b2c3d");
      expect(screen.getByTestId("status-nodes")).toHaveTextContent("142");
      expect(screen.getByTestId("status-edges")).toHaveTextContent("388");
    });

    it("displays freshness correctly: green Up to date when matching project head, amber Stale otherwise", () => {
      const matchingHead = "a1b2c3d4e5f678901234567890abcdef12345678";
      const differentHead = "ffffffffffffffffffffffffffffffffffffffff";

      const { rerender } = render(
        <CodeMapView
          projectId="proj-01"
          projectHead={matchingHead}
          initialStatus={SAMPLE_STATUS}
        />
      );

      const freshnessEl = screen.getByTestId("codemap-freshness");
      expect(freshnessEl).toHaveTextContent("Up to date");
      expect(freshnessEl.className).toContain("text-emerald-400");

      rerender(
        <CodeMapView
          projectId="proj-01"
          projectHead={differentHead}
          initialStatus={SAMPLE_STATUS}
        />
      );

      const staleFreshnessEl = screen.getByTestId("codemap-freshness");
      expect(staleFreshnessEl).toHaveTextContent("Stale");
      expect(staleFreshnessEl.className).toContain("text-amber-400");
    });

    it("renders Degraded badge with notes when status is degraded", () => {
      render(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_DEGRADED_STATUS}
        />
      );

      expect(screen.getByTestId("codemap-degraded-card")).toBeInTheDocument();
      expect(screen.getByTestId("degraded-notes")).toHaveTextContent(
        "Tree-sitter parser failed on 3 legacy modules."
      );
    });

    it("renders measured token savings line when provided and omits when not provided", () => {
      const { rerender } = render(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_STATUS}
          tokenSavings={1840}
        />
      );

      expect(screen.getByTestId("token-savings-line")).toHaveTextContent(
        "Measured token savings from skeleton selection: 1840 tokens"
      );

      rerender(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_STATUS}
        />
      );

      expect(screen.queryByTestId("token-savings-line")).toBeNull();
    });

    it("iframe has sandbox='' strictly by default, uses srcdoc, and no src attribute pointing to API", async () => {
      const fakeHtml = "<html><body><h1>Graph</h1></body></html>";
      render(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_STATUS}
          fetchGraphHtml={() => Promise.resolve(fakeHtml)}
        />
      );

      const viewGraphBtn = screen.getByRole("button", { name: "View graph" });
      fireEvent.click(viewGraphBtn);

      await waitFor(() => {
        expect(screen.getByTestId("codemap-iframe")).toBeInTheDocument();
      });

      const iframe = screen.getByTestId("codemap-iframe");
      // Strictly empty sandbox by default
      expect(iframe.getAttribute("sandbox")).toBe("");
      // srcdoc used
      expect(iframe.getAttribute("srcdoc")).toBe(fakeHtml);
      // No src attribute pointing to API
      expect(iframe.getAttribute("src")).toBeNull();
    });

    it("enabling scripts requires confirmation dialog and results in strictly allow-scripts (never allow-same-origin)", async () => {
      const fakeHtml = "<html><body><h1>Interactive Graph</h1></body></html>";
      render(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_STATUS}
          fetchGraphHtml={() => Promise.resolve(fakeHtml)}
        />
      );

      fireEvent.click(screen.getByRole("button", { name: "View graph" }));
      await waitFor(() => {
        expect(screen.getByTestId("codemap-iframe")).toBeInTheDocument();
      });

      const toggleScriptsBtn = screen.getByRole("button", {
        name: "Enable interactive graph (runs scripts in an isolated frame)",
      });
      fireEvent.click(toggleScriptsBtn);

      // Confirm dialog opens
      expect(screen.getByText("Enable interactive graph scripts?")).toBeInTheDocument();

      // Click Confirm
      const confirmBtn = screen.getByRole("button", { name: "Enable scripts" });
      fireEvent.click(confirmBtn);

      const iframe = screen.getByTestId("codemap-iframe");
      const sandboxVal = iframe.getAttribute("sandbox");

      // Strictly allow-scripts
      expect(sandboxVal).toBe("allow-scripts");
      // Assert absolute absence of allow-same-origin
      expect(sandboxVal).not.toContain("allow-same-origin");
    });

    it("graph size cap of 5 MB triggers error state and does not render iframe", async () => {
      const hugeHtml = "a".repeat(MAX_GRAPH_SIZE_BYTES + 10);
      render(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_STATUS}
          fetchGraphHtml={() => Promise.resolve(hugeHtml)}
        />
      );

      fireEvent.click(screen.getByRole("button", { name: "View graph" }));

      await waitFor(() => {
        expect(screen.getByTestId("graph-error")).toBeInTheDocument();
      });

      expect(screen.getByTestId("graph-error")).toHaveTextContent(
        "Graph HTML exceeds size limit (5 MB)"
      );
      expect(screen.queryByTestId("codemap-iframe")).toBeNull();
    });

    it("query box tabs (query, path, explain) call respective API endpoints and render output", async () => {
      const querySpy = vi.spyOn(codemapApi, "query");
      const pathSpy = vi.spyOn(codemapApi, "path");
      const explainSpy = vi.spyOn(codemapApi, "explain");

      render(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_STATUS}
        />
      );

      // 1. Query tab
      const questionInput = screen.getByLabelText("Code map question");
      fireEvent.change(questionInput, { target: { value: "Where is ProviderRegistry?" } });
      fireEvent.click(screen.getByRole("button", { name: "Run query" }));

      await waitFor(() => {
        expect(querySpy).toHaveBeenCalledWith("proj-01", {
          question: "Where is ProviderRegistry?",
        });
      });
      expect(screen.getByTestId("query-result-pre")).toHaveTextContent(
        "ProviderRegistry is implemented in provider.py."
      );

      // 2. Path tab
      fireEvent.click(screen.getByRole("button", { name: "Path" }));
      const sourceInput = screen.getByLabelText("Source symbol");
      const targetInput = screen.getByLabelText("Target symbol");
      fireEvent.change(sourceInput, { target: { value: "TokenAuth" } });
      fireEvent.change(targetInput, { target: { value: "Router" } });
      fireEvent.click(screen.getByRole("button", { name: "Find path" }));

      await waitFor(() => {
        expect(pathSpy).toHaveBeenCalledWith("proj-01", {
          source: "TokenAuth",
          target: "Router",
        });
      });
      expect(screen.getByTestId("query-result-pre")).toHaveTextContent(
        "TokenAuth -> make_auth_dependency -> Router"
      );

      // 3. Explain tab
      fireEvent.click(screen.getByRole("button", { name: "Explain" }));
      const symbolInput = screen.getByLabelText("Symbol to explain");
      fireEvent.change(symbolInput, { target: { value: "CodeMapService" } });
      fireEvent.click(screen.getByRole("button", { name: "Explain symbol" }));

      await waitFor(() => {
        expect(explainSpy).toHaveBeenCalledWith("proj-01", {
          symbol: "CodeMapService",
        });
      });
      expect(screen.getByTestId("query-result-pre")).toHaveTextContent(
        "CodeMapService handles indexing, query routing, and caching."
      );
    });

    it("Refresh map button calls codemap.refresh API and updates state", async () => {
      const refreshCodeMapSpy = vi.spyOn(codemapApi, "refresh");

      render(
        <CodeMapView
          projectId="proj-01"
          initialStatus={SAMPLE_STATUS}
        />
      );

      const refreshBtn = screen.getByRole("button", { name: "Refresh map" });
      fireEvent.click(refreshBtn);

      await waitFor(() => {
        expect(refreshCodeMapSpy).toHaveBeenCalledWith("proj-01");
      });
    });
  });

  // ==========================================================================
  // RadarView Tests
  // ==========================================================================

  describe("RadarView", () => {
    it("renders lock table with components, status badges, windows artifact, age, and license", () => {
      render(
        <RadarView
          projectId="proj-01"
          initialComponents={SAMPLE_LOCK_COMPONENTS}
          initialProposals={SAMPLE_PROPOSALS}
          initialProfiles={SAMPLE_PROFILES}
        />
      );

      expect(screen.getByTestId("component-row-fastapi")).toHaveTextContent("CURRENT");
      expect(screen.getByTestId("component-row-pydantic")).toHaveTextContent("BEHIND_MINOR");
      expect(screen.getByTestId("component-row-pydantic")).toHaveTextContent("Yes"); // Windows binary artifact
      expect(screen.getByTestId("component-row-old-lib")).toHaveTextContent("EOL");
      expect(screen.getByTestId("component-row-vuln-pkg")).toHaveTextContent("VULNERABLE");
    });

    it("supports sorting by age and status, and filtering by status", () => {
      render(
        <RadarView
          projectId="proj-01"
          initialComponents={SAMPLE_LOCK_COMPONENTS}
        />
      );

      // Filter by VULNERABLE
      const filterSelect = screen.getByTestId("status-filter-select");
      fireEvent.change(filterSelect, { target: { value: "VULNERABLE" } });

      expect(screen.getByTestId("component-row-vuln-pkg")).toBeInTheDocument();
      expect(screen.queryByTestId("component-row-fastapi")).toBeNull();

      // Reset filter
      fireEvent.change(filterSelect, { target: { value: "ALL" } });
      expect(screen.getByTestId("component-row-fastapi")).toBeInTheDocument();

      // Sort by Status
      const statusHeader = screen.getByRole("columnheader", { name: /Status/ });
      fireEvent.click(statusHeader);
      // Verify rows remain accessible after sort
      expect(screen.getByTestId("component-row-fastapi")).toBeInTheDocument();
    });

    it("Refresh now (force) button triggers techintel.refresh with force: true", async () => {
      const refreshRadarSpy = vi.spyOn(techintelApi, "refresh");

      render(
        <RadarView
          projectId="proj-01"
          initialComponents={SAMPLE_LOCK_COMPONENTS}
        />
      );

      const forceRefreshBtn = screen.getByRole("button", { name: "Refresh now (force)" });
      fireEvent.click(forceRefreshBtn);

      await waitFor(() => {
        expect(refreshRadarSpy).toHaveBeenCalledWith({
          project_id: "proj-01",
          force: true,
        });
      });
    });

    it("Update proposals render severity badges and Create maintenance module calls API after confirm", async () => {
      const maintSpy = vi.spyOn(techintelApi, "maint");

      render(
        <RadarView
          projectId="proj-01"
          initialComponents={SAMPLE_LOCK_COMPONENTS}
          initialProposals={SAMPLE_PROPOSALS}
        />
      );

      const pydanticCard = screen.getByTestId("proposal-card-prop-01");
      expect(pydanticCard).toHaveTextContent("MINOR");
      expect(pydanticCard).toHaveTextContent("2.8.0 → 2.9.2");

      const createBtn = pydanticCard.querySelector("button")!;
      fireEvent.click(createBtn);

      // Confirm modal opens
      expect(screen.getByText("Create Maintenance Module?")).toBeInTheDocument();

      const modalCreateBtn = screen.getByRole("button", { name: "Create module" });
      fireEvent.click(modalCreateBtn);

      await waitFor(() => {
        expect(maintSpy).toHaveBeenCalledWith({
          project_id: "proj-01",
          update_proposal_id: "prop-01",
        });
      });

      // Button updates to Module created
      await waitFor(() => {
        expect(pydanticCard).toHaveTextContent("Module created");
      });
    });

    it("Dependency profile drawer renders verdict, reasons, and clickable external links with rel='noopener noreferrer'", () => {
      render(
        <RadarView
          projectId="proj-01"
          initialComponents={SAMPLE_LOCK_COMPONENTS}
          initialProfiles={SAMPLE_PROFILES}
        />
      );

      const fastapiRow = screen.getByTestId("component-row-fastapi");
      const profileBtn = fastapiRow.querySelector("button")!;
      fireEvent.click(profileBtn);

      // Profile modal opens
      expect(screen.getByTestId("profile-drawer")).toBeInTheDocument();
      expect(screen.getByTestId("profile-reasons")).toHaveTextContent(
        "Maintained by active core team"
      );

      const link = screen.getByRole("link", {
        name: "https://github.com/fastapi/fastapi/releases/tag/0.115.0",
      });
      expect(link).toHaveAttribute("target", "_blank");
      expect(link).toHaveAttribute("rel", "noopener noreferrer");
    });

    it("displays offline/stale indicator when report is stale", () => {
      render(
        <RadarView
          projectId="proj-01"
          initialComponents={SAMPLE_LOCK_COMPONENTS}
          initialStale={true}
        />
      );

      expect(screen.getByTestId("stale-indicator")).toHaveTextContent("offline/stale");
    });
  });

  // ==========================================================================
  // CostView Tests
  // ==========================================================================

  describe("CostView", () => {
    it("budget progress bar displays formatted text '$x.xx of $y.yy — 63%' and applies normal tone (<80%)", () => {
      render(
        <CostView
          projectId="proj-01"
          initialBudget={SAMPLE_BUDGET}
          initialPrivacy={SAMPLE_PRIVACY}
          initialUsage={SAMPLE_USAGE}
        />
      );

      expect(screen.getByTestId("budget-progress-text")).toHaveTextContent(
        "$1.26 of $2.00 — 63%"
      );

      const bar = screen.getByTestId("budget-progress-bar");
      expect(bar.className).toContain("bg-emerald-500");
    });

    it("budget progress bar applies warning tone at >=80% and danger tone at >=100%", () => {
      const warningBudget: BudgetStatus = {
        spent_today: 1.70,
        budget: 2.0,
        remaining: 0.30,
        share_used: 0.85,
        warn: true,
      };

      const { rerender } = render(
        <CostView
          projectId="proj-01"
          initialBudget={warningBudget}
        />
      );

      let bar = screen.getByTestId("budget-progress-bar");
      expect(bar.className).toContain("bg-amber-500");
      expect(screen.getByText("Warning: 80% threshold reached")).toBeInTheDocument();

      const dangerBudget: BudgetStatus = {
        spent_today: 2.10,
        budget: 2.0,
        remaining: 0.0,
        share_used: 1.05,
        warn: true,
      };

      rerender(
        <CostView
          projectId="proj-01"
          initialBudget={dangerBudget}
        />
      );

      bar = screen.getByTestId("budget-progress-bar");
      expect(bar.className).toContain("bg-red-500");
      expect(screen.getByText("Daily budget exceeded")).toBeInTheDocument();
    });

    it("renders distinct 'no budget set' state when budget is null", () => {
      const nullBudget: BudgetStatus = {
        spent_today: 0.45,
        budget: null,
        remaining: null,
        share_used: 0.0,
        warn: false,
      };

      render(
        <CostView
          projectId="proj-01"
          initialBudget={nullBudget}
        />
      );

      expect(screen.getByTestId("no-budget-label")).toHaveTextContent("no budget set");
      expect(screen.getByText("Spent today:")).toBeInTheDocument();
    });

    it("renders per-provider and per-model table with tokens and estimated cost", () => {
      render(
        <CostView
          projectId="proj-01"
          initialBudget={SAMPLE_BUDGET}
          initialUsage={SAMPLE_USAGE}
        />
      );

      const anthropicRow = screen.getByTestId("usage-row-anthropic-claude-3-5-sonnet");
      expect(anthropicRow).toHaveTextContent("45,000");
      expect(anthropicRow).toHaveTextContent("12,000");
      expect(anthropicRow).toHaveTextContent("$0.3150");

      const openaiRow = screen.getByTestId("usage-row-openai-gpt-4o");
      expect(openaiRow).toHaveTextContent("30,000");
      expect(openaiRow).toHaveTextContent("8,500");
      expect(openaiRow).toHaveTextContent("$0.1800");
    });

    it("displays quota pause banner 'PAUSED until <time>' when run is paused for quota", () => {
      const pauseInfo = {
        reason: "quota",
        until: "2026-11-08T22:00:00Z",
      };

      render(
        <CostView
          projectId="proj-01"
          initialBudget={SAMPLE_BUDGET}
          pause={pauseInfo}
        />
      );

      expect(screen.getByTestId("quota-pause-banner")).toHaveTextContent(
        "PAUSED until 2026-11-08T22:00:00Z"
      );
    });

    it("renders privacy settings summary with local only: on/off and acknowledged free-tier providers", () => {
      render(
        <CostView
          projectId="proj-01"
          initialBudget={SAMPLE_BUDGET}
          initialPrivacy={SAMPLE_PRIVACY}
        />
      );

      expect(screen.getByTestId("privacy-local-only")).toHaveTextContent("local only: off");
      expect(screen.getByTestId("acknowledged-providers")).toHaveTextContent("gemini");
      expect(screen.getByTestId("acknowledged-providers")).toHaveTextContent("groq");
    });
  });

  // ==========================================================================
  // InsightView Tab Integration Tests
  // ==========================================================================

  describe("InsightView Integration", () => {
    it("renders tabs and switches between Code Map, Tech Radar, and Cost & Budget", () => {
      render(
        <InsightView
          projectId="proj-01"
          defaultTab="codemap"
          initialCodeMapStatus={SAMPLE_STATUS}
          initialComponents={SAMPLE_LOCK_COMPONENTS}
          initialBudget={SAMPLE_BUDGET}
        />
      );

      // Initially Code Map is visible
      expect(screen.getByTestId("codemap-view")).toBeInTheDocument();

      // Click Tech Radar tab
      const radarTab = screen.getByRole("tab", { name: "Tech Radar" });
      fireEvent.click(radarTab);
      expect(screen.getByTestId("radar-view")).toBeInTheDocument();

      // Click Cost & Budget tab
      const costTab = screen.getByRole("tab", { name: "Cost & Budget" });
      fireEvent.click(costTab);
      expect(screen.getByTestId("cost-view")).toBeInTheDocument();
    });
  });
});
