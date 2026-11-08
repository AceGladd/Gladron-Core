import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { planning as planningApi } from "../../api/endpoints";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { ChatPane } from "./ChatPane";
import { PlanReview } from "./PlanReview";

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

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("ChatPane (Report & Corrections Console)", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      projects: [
        {
          id: "p1",
          name: "Project 1",
          repo_path: "C:/p1",
          base_branch: "master",
          created_at: "2026-11-08T00:00:00Z",
        },
      ],
      activeProjectId: "p1",
      loading: false,
      error: null,
    });
  });

  describe("Report Upload Size and Type Limits", () => {
    it("rejects files exceeding 2 MB with an error message", () => {
      render(<ChatPane projectId="p1" />);

      const fileInput = document.getElementById("report-file-input") as HTMLInputElement;
      const hugeFile = new File([new ArrayBuffer(3 * 1024 * 1024)], "large_spec.md", {
        type: "text/markdown",
      });

      fireEvent.change(fileInput, { target: { files: [hugeFile] } });

      expect(screen.getByText("File exceeds 2 MB limit")).toBeInTheDocument();
      expect(screen.getByLabelText("Report specification")).toHaveValue("");
    });

    it("rejects non-markdown/non-text file extensions with an error message", () => {
      render(<ChatPane projectId="p1" />);

      const fileInput = document.getElementById("report-file-input") as HTMLInputElement;
      const invalidFile = new File(["binary data"], "document.pdf", {
        type: "application/pdf",
      });

      fireEvent.change(fileInput, { target: { files: [invalidFile] } });

      expect(screen.getByText("Only .md and .txt files are accepted")).toBeInTheDocument();
      expect(screen.getByLabelText("Report specification")).toHaveValue("");
    });

    it("reads valid .md file under 2 MB using FileReader and populates textarea", async () => {
      render(<ChatPane projectId="p1" />);

      const fileInput = document.getElementById("report-file-input") as HTMLInputElement;
      const validContent = "# Feature Specifications\nBuild authentication module";
      const validFile = new File([validContent], "spec.md", {
        type: "text/markdown",
      });

      fireEvent.change(fileInput, { target: { files: [validFile] } });

      await waitFor(() => {
        expect(screen.getByLabelText("Report specification")).toHaveValue(validContent);
      });
      expect(screen.queryByText("File exceeds 2 MB limit")).not.toBeInTheDocument();
    });
  });

  describe("Inception and Decompose Endpoints", () => {
    it("calls startInception with report spec when Start Inception is clicked", async () => {
      const startSpy = vi
        .spyOn(usePlanningStore.getState(), "startInception")
        .mockResolvedValueOnce();

      render(<ChatPane projectId="p1" />);

      const textarea = screen.getByLabelText("Report specification");
      fireEvent.change(textarea, { target: { value: "Build e-commerce cart" } });

      const startBtn = screen.getByRole("button", { name: "Start inception" });
      fireEvent.click(startBtn);

      await waitFor(() => {
        expect(startSpy).toHaveBeenCalledWith("p1", { spec: "Build e-commerce cart" });
      });

      expect(screen.getByText(/Inception initiated for report spec/)).toBeInTheDocument();
    });

    it("calls decompose when Decompose button is clicked", async () => {
      const decomposeSpy = vi
        .spyOn(usePlanningStore.getState(), "decompose")
        .mockResolvedValueOnce();

      render(<ChatPane projectId="p1" />);

      const decomposeBtn = screen.getByRole("button", { name: "Decompose" });
      fireEvent.click(decomposeBtn);

      await waitFor(() => {
        expect(decomposeSpy).toHaveBeenCalledWith("p1");
      });

      expect(screen.getByText(/Decomposition executed/)).toBeInTheDocument();
    });
  });

  describe("Correction to Proposal / Rule Flows", () => {
    it("submits correction as proposal and shows Brain tab link", async () => {
      const submitCorrectionMock = vi.fn().mockResolvedValue({
        id: "prop-123",
        kind: "proposal",
        title: "Fix validation rule",
      });

      render(
        <ChatPane projectId="p1" onSubmitCorrection={submitCorrectionMock} />,
      );

      // Add a correction
      const input = screen.getByPlaceholderText(/Type a correction/);
      fireEvent.change(input, { target: { value: "Fix validation rule on user emails" } });
      fireEvent.click(screen.getByRole("button", { name: "Add correction" }));

      // Message is rendered
      expect(screen.getByText("Fix validation rule on user emails")).toBeInTheDocument();

      // Click 'Send as correction'
      const sendCorrectionBtn = screen.getByRole("button", { name: "Send as correction" });
      fireEvent.click(sendCorrectionBtn);

      await waitFor(() => {
        expect(submitCorrectionMock).toHaveBeenCalledWith(
          "Fix validation rule on user emails",
          false,
        );
      });

      expect(screen.getByText("Proposal Created")).toBeInTheDocument();
      expect(screen.getByText(/Fix validation rule \(View in Brain\)/)).toBeInTheDocument();
    });

    it("saves correction as rule with confirmation dialog and shows Brain tab link", async () => {
      const submitCorrectionMock = vi.fn().mockResolvedValue({
        id: "rule-456",
        kind: "rule",
        title: "Strict email check",
      });

      render(
        <ChatPane projectId="p1" onSubmitCorrection={submitCorrectionMock} />,
      );

      // Add a correction
      const input = screen.getByPlaceholderText(/Type a correction/);
      fireEvent.change(input, { target: { value: "Strict email check requirement" } });
      fireEvent.click(screen.getByRole("button", { name: "Add correction" }));

      // Click 'Save as rule' -> confirm dialog
      const saveRuleBtn = screen.getByRole("button", { name: "Save as rule" });
      fireEvent.click(saveRuleBtn);

      const confirmBtn = screen.getByRole("button", { name: "Confirm" });
      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(submitCorrectionMock).toHaveBeenCalledWith(
          "Strict email check requirement",
          true,
        );
      });

      expect(screen.getByText("Rule Created")).toBeInTheDocument();
      expect(screen.getByText(/Strict email check \(View in Brain\)/)).toBeInTheDocument();
    });
  });

  describe("Honest Caption & SafeMarkdown Attack Strings", () => {
    it("displays honest caption stating lack of chat endpoint", () => {
      render(<ChatPane projectId="p1" />);

      expect(screen.getByText("Report and Corrections Console")).toBeInTheDocument();
      expect(
        screen.getByText(/Interactive assistant chat endpoints are not available/i),
      ).toBeInTheDocument();
    });

    it("renders malicious markdown strings safely without creating hostile elements", () => {
      render(<ChatPane projectId="p1" />);

      const hostile = '<img src="x" onerror="window.__attack=true" />';
      const input = screen.getByPlaceholderText(/Type a correction/);
      fireEvent.change(input, { target: { value: hostile } });
      fireEvent.click(screen.getByRole("button", { name: "Add correction" }));

      // No image element should be created in DOM
      expect(document.querySelector("img")).toBeNull();
    });
  });
});

describe("PlanReview", () => {
  beforeEach(() => {
    useProjectsStore.setState({
      activeProjectId: "p1",
    });

    usePlanningStore.setState({
      plan: {
        state: "DRAFT",
        problems: [],
        dependencies: [
          { module_id: "m2", depends_on_module_id: "m1" },
        ],
        modules: [
          {
            id: "m1",
            order_index: 1,
            title: "Database Models",
            kind: "CODE",
            status: "PENDING",
            description: "Define database entities and relationships",
            acceptance_criteria: ["Model migrations run cleanly in isolated environment"],
            allowed_paths: ["backend/app/models"],
            allowed_dependencies: ["sqlalchemy"],
            risk_tags: ["db_migration"],
          },
          {
            id: "m2",
            order_index: 2,
            title: "Authentication API",
            kind: "CODE",
            status: "PENDING",
            description: "Endpoints for login and token refresh",
            acceptance_criteria: ["Password validation meets NIST standard"],
            allowed_paths: ["backend/app/api"],
            allowed_dependencies: [],
            risk_tags: ["security"],
          },
        ],
      },
      draftModules: {},
      loading: false,
      error: null,
    });
  });

  describe("Approval Blockers and Validation Problems", () => {
    it("disables approve button when an error-level problem exists", () => {
      usePlanningStore.setState({
        plan: {
          state: "DRAFT",
          problems: [
            {
              code: "ERR_CYCLIC_DEPENDENCY",
              message: "Cycle detected between m1 and m2",
              module_index: 1,
            },
          ],
          modules: [
            {
              id: "m1",
              order_index: 1,
              title: "Module 1",
              kind: "CODE",
              status: "PENDING",
              description: "Test module description",
            },
          ],
        },
      });

      render(<PlanReview projectId="p1" />);

      const approveBtn = screen.getByRole("button", { name: "Approve plan" });
      expect(approveBtn).toBeDisabled();
      expect(screen.getByText("Cycle detected between m1 and m2")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Jump to module" })).toBeInTheDocument();
    });

    it("disables approve button when an active unsaved draft exists", () => {
      render(<PlanReview projectId="p1" />);

      // Initially enabled
      const approveBtn = screen.getByRole("button", { name: "Approve plan" });
      expect(approveBtn).not.toBeDisabled();

      // Enter edit mode on module 1
      const editButtons = screen.getAllByRole("button", { name: "Edit module" });
      fireEvent.click(editButtons[0]!);

      // Now approve button should be disabled due to unsaved draft
      expect(approveBtn).toBeDisabled();
    });
  });

  describe("Inline Module Editor & Criteria Validation", () => {
    it("prevents saving module when any criterion is under 15 characters", () => {
      render(<PlanReview projectId="p1" />);

      const editBtn = screen.getAllByRole("button", { name: "Edit module" })[0]!;
      fireEvent.click(editBtn);

      const critInput = screen.getByLabelText("Criterion 1");
      fireEvent.change(critInput, { target: { value: "Too short" } });

      const saveBtn = screen.getByRole("button", { name: "Save module" });
      fireEvent.click(saveBtn);

      expect(
        screen.getByText("Acceptance criteria must each be at least 15 characters long."),
      ).toBeInTheDocument();
    });

    it("reorders, adds, and removes criteria via keyboard buttons", () => {
      render(<PlanReview projectId="p1" />);

      const editBtn = screen.getAllByRole("button", { name: "Edit module" })[0]!;
      fireEvent.click(editBtn);

      // Add new criterion
      const addCritBtn = screen.getByRole("button", { name: "+ Add criterion" });
      fireEvent.click(addCritBtn);

      const critInputs = screen.getAllByRole("textbox", { name: /Criterion/ });
      expect(critInputs.length).toBe(2);

      // Move criterion 2 up
      const moveUpBtn = screen.getByRole("button", { name: "Move criterion 2 up" });
      fireEvent.click(moveUpBtn);

      // Remove criterion
      const removeBtn = screen.getAllByRole("button", { name: /Remove criterion/ })[0]!;
      fireEvent.click(removeBtn);

      const remainingInputs = screen.getAllByRole("textbox", { name: /Criterion/ });
      expect(remainingInputs.length).toBe(1);
    });

    it("calls editModule with only changed fields upon saving", async () => {
      const editModuleSpy = vi
        .spyOn(usePlanningStore.getState(), "editModule")
        .mockResolvedValueOnce();

      render(<PlanReview projectId="p1" />);

      const editBtn = screen.getAllByRole("button", { name: "Edit module" })[0]!;
      fireEvent.click(editBtn);

      const titleInput = screen.getByLabelText("Title");
      fireEvent.change(titleInput, { target: { value: "Database Models V2" } });

      const saveBtn = screen.getByRole("button", { name: "Save module" });
      fireEvent.click(saveBtn);

      await waitFor(() => {
        expect(editModuleSpy).toHaveBeenCalledWith("p1", "m1", {
          title: "Database Models V2",
        });
      });
    });
  });

  describe("Plan Approval Confirmation and Read-Only State", () => {
    it("confirms plan approval and switches to read-only state with badge", async () => {
      const approveSpy = vi
        .spyOn(usePlanningStore.getState(), "approvePlan")
        .mockImplementation(() => {
          usePlanningStore.setState({
            plan: {
              ...usePlanningStore.getState().plan!,
              state: "APPROVED",
            },
          });
          return Promise.resolve();
        });

      render(<PlanReview projectId="p1" />);

      const approveBtn = screen.getByRole("button", { name: "Approve plan" });
      fireEvent.click(approveBtn);

      // Confirmation dialog opens
      const confirmDialogBtn = screen.getByRole("button", { name: "Confirm" });
      fireEvent.click(confirmDialogBtn);

      await waitFor(() => {
        expect(approveSpy).toHaveBeenCalledWith("p1");
      });

      // Verify read-only state
      expect(screen.getByText("Plan approved")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Edit module" })).not.toBeInTheDocument();
    });
  });

  describe("Contract Tests Drawer", () => {
    it("fetches and renders contract tests for a module", async () => {
      vi.spyOn(planningApi, "contractTests").mockResolvedValueOnce({
        module_order: 1,
        files: [
          {
            path: "backend/tests/contracts/test_m1_contract.py",
            content: "def test_database_contract(): assert True",
          },
        ],
      });

      render(<PlanReview projectId="p1" />);

      const contractBtn = screen.getAllByRole("button", { name: "Contract tests" })[0]!;
      fireEvent.click(contractBtn);

      await waitFor(() => {
        expect(screen.getByText("backend/tests/contracts/test_m1_contract.py")).toBeInTheDocument();
        expect(screen.getByText("def test_database_contract(): assert True")).toBeInTheDocument();
      });

      // Toggle to hide
      fireEvent.click(screen.getByRole("button", { name: "Hide contract tests" }));
      expect(
        screen.queryByText("backend/tests/contracts/test_m1_contract.py"),
      ).not.toBeInTheDocument();
    });
  });
});
