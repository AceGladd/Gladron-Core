import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { MockInstance } from "vitest";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  memory as memoryApi,
  planning as planningApi,
} from "../../api/endpoints";
import type {
  AdrDoc,
  BrainFileResponse,
  ProposalView,
} from "../../api/types";
import {
  AdrBrowser,
  BrainExplorer,
  BrainView,
  ProposalsInbox,
  formatProvenance,
  parseRulesMarkdown,
} from "./BrainView";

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

const SAMPLE_TREE_FILES = [
  "Core.md",
  "Rules.md",
  "Last-Session.md",
  "Threads.md",
  "Journal.md",
  "daily/2026-11-08.md",
  "knowledge/architecture.md",
  "halt-reports/mod-1.md",
  "sbom/cyclonedx.json",
  "data.bin",
];

const SAMPLE_RULES_MD = `# Project Rules
<!-- Generated rules -->

- [R-001] **Rule:** Strict typing required everywhere **Reason:** Prevent runtime type errors **Scope:** all **Source:** user **Added:** 2026-11-08
- [R-002] **Rule:** All Windows APIs isolated to winapi.py **Reason:** Cross-platform portability **Scope:** backend **Source:** approved-proposal **Added:** 2026-11-08
- [R-999] Malformed rule line without required markdown markers
`;

const SAMPLE_ADRS: AdrDoc[] = [
  {
    key: "ADR-001",
    title: "Layered Architecture Boundaries",
    date: "2026-11-08",
    status: "PROPOSED",
    body_markdown: "## Context\nDefine core boundary rules between api, core, and db layers.",
    enforce: {
      forbidden_dependencies: ["eval", "pickle"],
      forbidden_imports: ["os.system", "subprocess.Popen"],
      required_layers: ["api->core", "core->db"],
      runtime_constraints: { max_memory_mb: "512", timeout_sec: "30" },
      no_network_at_runtime_for: ["backend.app.core.ladder"],
    },
  },
  {
    key: "ADR-002",
    title: "Postgres Connection Pool Sizing",
    date: "2026-11-08",
    status: "ACCEPTED",
    body_markdown: "## Decision\nUse SQLAlchemy async engine with pool size 20.",
    enforce: {
      forbidden_dependencies: [],
      forbidden_imports: [],
      required_layers: [],
      runtime_constraints: { pool_size: "20" },
      no_network_at_runtime_for: [],
    },
  },
];

const SAMPLE_PROPOSALS: ProposalView[] = [
  {
    id: "prop-1",
    project_id: "p1",
    kind: "RULE",
    text: "Never disable strict mode in pyproject.toml",
    reason: "Code health invariant",
    scope: "backend",
    source_event: "user:chat",
    status: "PENDING",
    payload: {},
    created_at: "2026-11-08T10:00:00Z",
  },
  {
    id: "prop-2",
    project_id: "p1",
    kind: "RULE",
    text: "Add regex timeout guard on untrusted string inputs",
    reason: "Prevent ReDoS in API endpoints",
    scope: "api",
    source_event: "worker:security_audit",
    status: "PENDING",
    payload: {},
    created_at: "2026-11-08T11:00:00Z",
  },
  {
    id: "prop-3",
    project_id: "p1",
    kind: "TUNING",
    text: "Increase human_resume_attempts to 4 for high-complexity modules",
    reason: "Loop forensic recommendation",
    scope: "config",
    source_event: "failure:fp_auth_loop_987654321",
    status: "PENDING",
    payload: {},
    created_at: "2026-11-08T12:00:00Z",
  },
  {
    id: "prop-4",
    project_id: "p1",
    kind: "DEPENDENCY_UPDATE",
    text: "Upgrade pydantic to 2.10.0",
    reason: "Security CVE patch",
    scope: "dependencies",
    source_event: "radar",
    status: "PENDING",
    payload: {},
    created_at: "2026-11-08T13:00:00Z",
  },
];

describe("Brain Explorer, ADR Browser, and Proposals Inbox", () => {
  let brainTreeSpy: MockInstance;
  let brainFileSpy: MockInstance;
  let adrsSpy: MockInstance;
  let acceptAdrSpy: MockInstance;
  let createArrSpy: MockInstance;
  let listProposalsSpy: MockInstance;
  let approveProposalSpy: MockInstance;
  let rejectProposalSpy: MockInstance;

  beforeEach(() => {
    vi.clearAllMocks();

    brainTreeSpy = vi.spyOn(memoryApi, "brainTree").mockResolvedValue({
      files: SAMPLE_TREE_FILES,
    });

    brainFileSpy = vi.spyOn(memoryApi, "brainFile").mockImplementation(
      (_pid: string, path: string): Promise<BrainFileResponse> => {
        if (path === "Core.md") {
          return Promise.resolve({
            path: "Core.md",
            content: "# Core Invariants\nNever break backward compatibility without ADR.",
            truncated: false,
          });
        }
        if (path === "Rules.md") {
          return Promise.resolve({
            path: "Rules.md",
            content: SAMPLE_RULES_MD,
            truncated: false,
          });
        }
        if (path === "data.bin") {
          return Promise.resolve({
            path: "data.bin",
            content: "\x00\x01\x02\x03",
            truncated: false,
          });
        }
        return Promise.resolve({
          path,
          content: `# ${path}\nDefault sample markdown content.`,
          truncated: false,
        });
      },
    );

    adrsSpy = vi.spyOn(memoryApi, "adrs").mockResolvedValue(SAMPLE_ADRS);
    acceptAdrSpy = vi.spyOn(memoryApi, "acceptAdr").mockResolvedValue({
      ...SAMPLE_ADRS[0]!,
      status: "ACCEPTED",
      markdown: SAMPLE_ADRS[0]!.body_markdown ?? "",
    });

    createArrSpy = vi.spyOn(planningApi, "createArr").mockResolvedValue({
      id: "arr-1",
      project_id: "p1",
      kind: "adr",
      title: "Revision 1",
      target: "ADR-002",
      justification: "Scale up",
      proposed_diff: "+ pool_size: 40",
      module_id: null,
      status: "OPEN",
      created_at: "2026-11-08T14:00:00Z",
      decided_at: null,
      decision_note: null,
    });

    listProposalsSpy = vi
      .spyOn(memoryApi, "listProposals")
      .mockResolvedValue(SAMPLE_PROPOSALS);

    approveProposalSpy = vi
      .spyOn(memoryApi, "approveProposal")
      .mockResolvedValue({
        ...SAMPLE_PROPOSALS[0]!,
        status: "APPROVED",
      });

    rejectProposalSpy = vi
      .spyOn(memoryApi, "rejectProposal")
      .mockResolvedValue({
        ...SAMPLE_PROPOSALS[0]!,
        status: "REJECTED",
      });
  });

  afterEach(() => {
    cleanup();
  });

  // ==========================================================================
  // 1. BrainExplorer: File tree & Lazy loading
  // ==========================================================================
  describe("BrainExplorer", () => {
    it("renders tree in canonical order and lazily loads file on selection", async () => {
      render(<BrainExplorer projectId="p1" />);

      await waitFor(() => {
        expect(brainTreeSpy).toHaveBeenCalledWith("p1");
      });

      // Canonical tree items visible
      expect(screen.getByRole("button", { name: /Core\.md/ })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /Rules\.md/ })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /Journal\.md/ })).toBeInTheDocument();
      expect(screen.getByText("📁 daily/")).toBeInTheDocument();
      expect(screen.getByText("📁 knowledge/")).toBeInTheDocument();
      expect(screen.getByText("📁 halt-reports/")).toBeInTheDocument();
      expect(screen.getByText("📁 sbom/")).toBeInTheDocument();

      // Initial selected file (Core.md) loaded lazily
      await waitFor(() => {
        expect(brainFileSpy).toHaveBeenCalledWith("p1", "Core.md");
      });

      // Click on Rules.md in the file tree
      const rulesBtn = screen.getByRole("button", { name: /Rules\.md/ });
      fireEvent.click(rulesBtn);

      await waitFor(() => {
        expect(brainFileSpy).toHaveBeenCalledWith("p1", "Rules.md");
      });
    });

    it("renders markdown safely against attack vectors", async () => {
      const malicious = "Hello <script>alert(1)</script><img src=x onerror=alert(2)>";
      brainFileSpy.mockResolvedValueOnce({
        path: "attack.md",
        content: malicious,
        truncated: false,
      });

      render(
        <BrainExplorer
          projectId="p1"
          files={["attack.md"]}
          initialSelectedPath="attack.md"
        />,
      );

      await waitFor(() => {
        expect(screen.getByText(/Hello/)).toBeInTheDocument();
      });

      // Verify no raw script executed/rendered in DOM
      expect(document.querySelector("script")).toBeNull();
    });

    it("parses Rules.md into structured table with source badges, shows raw malformed lines, and toggles raw view", async () => {
      render(
        <BrainExplorer
          projectId="p1"
          files={["Rules.md"]}
          initialSelectedPath="Rules.md"
        />,
      );

      await waitFor(() => {
        expect(screen.getByText("R-001")).toBeInTheDocument();
      });

      // Rule texts and scopes
      expect(
        screen.getByText("Strict typing required everywhere"),
      ).toBeInTheDocument();
      expect(
        screen.getByText("All Windows APIs isolated to winapi.py"),
      ).toBeInTheDocument();

      // Source badges
      expect(screen.getByText("user")).toBeInTheDocument();
      expect(screen.getByText("approved proposal")).toBeInTheDocument();

      // Malformed line warning
      expect(
        screen.getByText(/1 malformed rule line\(s\) detected/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/Malformed rule line without required markdown markers/),
      ).toBeInTheDocument();

      // Toggle raw view
      const toggleBtn = screen.getByRole("button", { name: "View raw" });
      fireEvent.click(toggleBtn);

      // In raw view, button changes to 'View structured'
      expect(screen.getByRole("button", { name: "View structured" })).toBeInTheDocument();
    });

    it("displays truncation notice for files larger than 500 KB", async () => {
      brainFileSpy.mockResolvedValueOnce({
        path: "huge.md",
        content: "x".repeat(500_001),
        truncated: true,
      });

      render(
        <BrainExplorer
          projectId="p1"
          files={["huge.md"]}
          initialSelectedPath="huge.md"
        />,
      );

      await waitFor(() => {
        expect(
          screen.getByText(/File is larger than 500 KB — displaying truncated preview/),
        ).toBeInTheDocument();
      });
    });

    it("shows 'Preview not available' for binary/unknown extensions", async () => {
      render(
        <BrainExplorer
          projectId="p1"
          files={["data.bin"]}
          initialSelectedPath="data.bin"
        />,
      );

      await waitFor(() => {
        expect(screen.getByText("Preview not available")).toBeInTheDocument();
      });
    });

    it("shows Core.md immutable invariants banner and NO edit button", async () => {
      render(
        <BrainExplorer
          projectId="p1"
          files={["Core.md"]}
          initialSelectedPath="Core.md"
        />,
      );

      await waitFor(() => {
        expect(
          screen.getByText(
            "Immutable invariants. Changes require explicit confirmation",
          ),
        ).toBeInTheDocument();
      });

      // No edit button should exist
      expect(screen.queryByRole("button", { name: /Edit/i })).toBeNull();
    });
  });

  // ==========================================================================
  // 2. AdrBrowser: Architectural enforce rules, accept ADR & ARR modal
  // ==========================================================================
  describe("AdrBrowser", () => {
    it("renders ADR list with status badges and detail with architectural enforce rules", async () => {
      render(<AdrBrowser projectId="p1" />);

      await waitFor(() => {
        expect(adrsSpy).toHaveBeenCalledWith("p1");
      });

      // List keys and badges
      expect(screen.getByText("ADR-001")).toBeInTheDocument();
      expect(screen.getByText("ADR-002")).toBeInTheDocument();
      expect(screen.getAllByText("PROPOSED").length).toBeGreaterThanOrEqual(1);
      expect(screen.getAllByText("ACCEPTED").length).toBeGreaterThanOrEqual(1);

      // Enforce rules rendered for selected ADR-001
      expect(screen.getByText("eval")).toBeInTheDocument();
      expect(screen.getByText("pickle")).toBeInTheDocument();
      expect(screen.getByText("os.system")).toBeInTheDocument();
      expect(screen.getByText("subprocess.Popen")).toBeInTheDocument();
      expect(screen.getByText("api->core")).toBeInTheDocument();
      expect(screen.getByText("core->db")).toBeInTheDocument();
      expect(screen.getByText("backend.app.core.ladder")).toBeInTheDocument();
      expect(screen.getByText("512")).toBeInTheDocument();
    });

    it("confirms and accepts PROPOSED ADR", async () => {
      render(<AdrBrowser projectId="p1" adrs={SAMPLE_ADRS} />);

      const acceptBtn = screen.getByRole("button", { name: "Accept ADR" });
      fireEvent.click(acceptBtn);

      // Confirm dialog appears
      expect(screen.getByText("Accept ADR-001?")).toBeInTheDocument();

      const confirmBtn = screen.getByRole("button", {
        name: "Confirm acceptance",
      });
      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(acceptAdrSpy).toHaveBeenCalledWith("p1", "ADR-001");
      });
    });

    it("opens ARR modal for ACCEPTED ADR and submits revision request with correct payload", async () => {
      render(
        <AdrBrowser
          projectId="p1"
          adrs={SAMPLE_ADRS}
          initialSelectedKey="ADR-002"
        />,
      );

      const requestArrBtn = screen.getByRole("button", {
        name: "Request revision (ARR)",
      });
      fireEvent.click(requestArrBtn);

      // Modal open
      expect(
        screen.getByText(/Request Architecture Revision \(ARR\) for ADR-002/),
      ).toBeInTheDocument();

      const titleInput = screen.getByLabelText("ARR Title");
      const justInput = screen.getByLabelText("ARR Justification");
      const diffInput = screen.getByLabelText("ARR Proposed Diff");

      fireEvent.change(titleInput, { target: { value: "Increase pool limit" } });
      fireEvent.change(justInput, {
        target: { value: "Traffic spike during load test" },
      });
      fireEvent.change(diffInput, {
        target: { value: "+ pool_size: 40\n- pool_size: 20" },
      });

      const submitBtn = screen.getByRole("button", { name: "Submit ARR" });
      fireEvent.click(submitBtn);

      await waitFor(() => {
        expect(createArrSpy).toHaveBeenCalledWith("p1", {
          title: "Increase pool limit",
          justification: "Traffic spike during load test",
          proposed_diff: "+ pool_size: 40\n- pool_size: 20",
          kind: "adr",
          target: "ADR-002",
        });
      });
    });
  });

  // ==========================================================================
  // 3. ProposalsInbox: Provenance, Worker Review Gate & Actions
  // ==========================================================================
  describe("ProposalsInbox", () => {
    it("renders tabs with pending counts and formats provenance human sentences", async () => {
      render(<ProposalsInbox projectId="p1" />);

      await waitFor(() => {
        expect(listProposalsSpy).toHaveBeenCalledWith("p1", "PENDING");
      });

      // Tab labels with counts
      expect(screen.getByText("Rules (2)")).toBeInTheDocument();
      expect(screen.getByText("Tuning (1)")).toBeInTheDocument();
      expect(screen.getByText("Dependency updates (1)")).toBeInTheDocument();

      // Provenance human sentences
      expect(screen.getByText("From your chat correction")).toBeInTheDocument();
      expect(
        screen.getByText("Suggested by worker output — treat as untrusted"),
      ).toBeInTheDocument();
    });

    it("verifies formatProvenance utility for all prefix variants", () => {
      expect(formatProvenance("user:chat")).toBe("From your chat correction");
      expect(formatProvenance("worker:subagent_42")).toBe(
        "Suggested by worker output — treat as untrusted",
      );
      expect(formatProvenance("failure:fp_test1234567")).toBe(
        "Detected from repeated failure fp_test1",
      );
      expect(formatProvenance("radar")).toBe("From the technology radar");
      expect(formatProvenance("other:event")).toBe("From event: other:event");
    });

    it("enforces worker-sourced warning banner and confirmation gate before approval enables", () => {
      render(<ProposalsInbox projectId="p1" proposals={SAMPLE_PROPOSALS} />);

      // Warning banner present for worker proposal (prop-2)
      expect(
        screen.getByText(/Suggested by worker output — treat as untrusted\. Review carefully before approval\./),
      ).toBeInTheDocument();

      // Checkbox "I reviewed this text myself"
      const checkbox = screen.getByLabelText("I reviewed this text myself");
      expect(checkbox).not.toBeChecked();

      // Initial Approve button in card is disabled until reviewed
      const approveBtns = screen.getAllByRole("button", { name: "Approve" });
      const workerApproveBtn = approveBtns[1]!; // prop-2
      expect(workerApproveBtn).toBeDisabled();

      // Check the review checkbox
      fireEvent.click(checkbox);
      expect(workerApproveBtn).toBeEnabled();

      // Click Approve opens edit mode
      fireEvent.click(workerApproveBtn);
      expect(screen.getByLabelText("Edit proposal text")).toBeInTheDocument();
    });

    it("edits text and sends edited text on approval", async () => {
      render(<ProposalsInbox projectId="p1" proposals={SAMPLE_PROPOSALS} />);

      // prop-1 (user sourced)
      const approveBtn = screen.getAllByRole("button", { name: "Approve" })[0]!;
      fireEvent.click(approveBtn);

      const textarea = screen.getByLabelText("Edit proposal text");
      fireEvent.change(textarea, {
        target: { value: "Never disable strict mode in pyproject.toml --strict" },
      });

      const confirmBtn = screen.getByRole("button", {
        name: "Confirm approval",
      });
      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(approveProposalSpy).toHaveBeenCalledWith("p1", "prop-1", {
          text: "Never disable strict mode in pyproject.toml --strict",
        });
      });
    });

    it("rejects proposal with optional note", async () => {
      render(<ProposalsInbox projectId="p1" proposals={SAMPLE_PROPOSALS} />);

      const rejectBtn = screen.getAllByRole("button", { name: "Reject" })[0]!;
      fireEvent.click(rejectBtn);

      const noteInput = screen.getByLabelText("Rejection note");
      fireEvent.change(noteInput, {
        target: { value: "Not applicable for this milestone" },
      });

      const confirmRejectBtn = screen.getByRole("button", {
        name: "Confirm rejection",
      });
      fireEvent.click(confirmRejectBtn);

      await waitFor(() => {
        expect(rejectProposalSpy).toHaveBeenCalledWith("p1", "prop-1", {
          note: "Not applicable for this milestone",
        });
      });
    });

    it("renders empty state when no proposals exist", () => {
      render(<ProposalsInbox projectId="p1" proposals={[]} />);

      expect(screen.getByText("No pending proposals")).toBeInTheDocument();
      expect(
        screen.getByText("All proposals in this category have been reviewed."),
      ).toBeInTheDocument();
    });
  });

  // ==========================================================================
  // 4. BrainView: Integration hub
  // ==========================================================================
  describe("BrainView", () => {
    it("renders main tab navigation and switches between Explorer, ADRs, and Proposals", () => {
      render(<BrainView projectId="p1" defaultTab="explorer" />);

      expect(screen.getByRole("region", { name: "Brain Hub" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "File Explorer" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "ADR Browser" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "Proposals Inbox" })).toBeInTheDocument();

      // Switch to ADRs tab
      fireEvent.click(screen.getByRole("tab", { name: "ADR Browser" }));
      expect(screen.getByRole("region", { name: "ADR Browser" })).toBeInTheDocument();

      // Switch to Proposals tab
      fireEvent.click(screen.getByRole("tab", { name: "Proposals Inbox" }));
      expect(screen.getByRole("region", { name: "Proposals Inbox" })).toBeInTheDocument();
    });

    it("stacks explorer panels vertically with break-words markdown wrapping", async () => {
      render(<BrainView projectId="p1" defaultTab="explorer" />);
      const heading = await screen.findByText("Brain Files");
      const explorer = screen.getByRole("region", { name: "Brain Explorer" });
      expect(heading).toBeInTheDocument();
      expect(explorer.className).toContain("flex-col");
      expect(explorer.className).not.toContain("grid-cols-12");
    });
  });

  // ==========================================================================
  // 5. Rules Parser Utility Unit Tests
  // ==========================================================================
  describe("parseRulesMarkdown", () => {
    it("parses valid rule lines and separates malformed lines", () => {
      const markdown = `
# Header
- [R-001] **Rule:** First rule **Reason:** Good reason **Scope:** all **Source:** user **Added:** 2026-11-08
- [R-002] **Rule:** Second rule **Reason:** **Scope:** api **Source:** approved-proposal **Added:** 2026-11-08
- [R-BAD] Broken line without markers
      `;

      const result = parseRulesMarkdown(markdown);
      expect(result.rules.length).toBe(2);
      expect(result.rules[0]).toEqual({
        id: "R-001",
        rule: "First rule",
        reason: "Good reason",
        scope: "all",
        source: "user",
        date: "2026-11-08",
      });
      expect(result.rules[1]?.reason).toBe("");
      expect(result.malformed).toEqual(["- [R-BAD] Broken line without markers"]);
    });
  });
});
