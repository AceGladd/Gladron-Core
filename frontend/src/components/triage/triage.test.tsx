import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { MockInstance } from "vitest";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { control as controlApi, projects as projectsApi } from "../../api/endpoints";
import { useRunStore } from "../../store/run";
import {
  AttemptCompare,
  OverrideBanner,
  TriageConsole,
  assignFingerprintGroups,
  extractInspectCommands,
  extractLoopAnalysis,
  isHaltedState,
  type AttemptItem,
} from "./TriageConsole";

// Polyfill native HTMLDialogElement methods and clipboard for JSDOM
beforeAll(() => {
  if (typeof HTMLDialogElement !== "undefined") {
    HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    };
    HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
      this.removeAttribute("open");
    };
  }

  if (typeof navigator !== "undefined" && !navigator.clipboard) {
    Object.defineProperty(navigator, "clipboard", {
      writable: true,
      configurable: true,
      value: {
        writeText: vi.fn().mockResolvedValue(undefined),
      },
    });
  }
});

const SAMPLE_HALT_REPORT = `# Halt Report: Module 1 — User Authentication
- **Project**: Gladron Test
- **Reason**: max_attempts
- **Branch**: \`gladron/mod-1\`
- **Checkpoint**: \`gladron/pre-mod-1\`

## Attempts Table
| Attempt | Level | Adapter | Commit | Failure Class | Fingerprint | Top Findings |
|---|---|---|---|---|---|---|
| 1 | 2 | agy_headless | a1b2c3d | TEST_FAILURE | fp_auth_timeout | [G3 HIGH] pytest timeout |
| 2 | 3 | agy_headless | e4f5a6b | SYNTAX_ERROR | fp_syntax_error | [G1 ERROR] invalid syntax |
| 3 | 4 | agy_headless | c7d8e9f | TEST_FAILURE | fp_auth_timeout | [G3 HIGH] pytest timeout |

## Loop Analysis
Loop pattern detected: repeating failure fingerprint fp_auth_timeout across attempts 1 and 3.

## How to Inspect
\`\`\`bash
git checkout gladron/mod-1
pytest tests/test_auth.py -q
\`\`\`

## Actions Available
- Whisper
- Time Machine
`;

const SAMPLE_ATTEMPTS: AttemptItem[] = [
  {
    id: "att-1",
    module_id: "mod-1",
    number: 1,
    ladder_level: 2,
    adapter: "agy_headless",
    commit_sha: "a1b2c3d4e5f",
    passed: false,
    failure_class: "TEST_FAILURE",
    failure_fingerprint: "fp_auth_timeout",
    top_findings: ["[G3 HIGH] pytest timeout"],
  },
  {
    id: "att-2",
    module_id: "mod-1",
    number: 2,
    ladder_level: 3,
    adapter: "agy_headless",
    commit_sha: "e4f5a6b7c8d",
    passed: false,
    failure_class: "SYNTAX_ERROR",
    failure_fingerprint: "fp_syntax_error",
    top_findings: ["[G1 ERROR] invalid syntax"],
  },
  {
    id: "att-3",
    module_id: "mod-1",
    number: 3,
    ladder_level: 4,
    adapter: "agy_headless",
    commit_sha: "c7d8e9f0a1b",
    passed: false,
    failure_class: "TEST_FAILURE",
    failure_fingerprint: "fp_auth_timeout",
    top_findings: ["[G3 HIGH] pytest timeout"],
  },
  {
    id: "att-4",
    module_id: "mod-1",
    number: 4,
    ladder_level: 5,
    adapter: "mcp_file",
    commit_sha: "11223344556",
    passed: false,
    failure_class: "SYNTAX_ERROR",
    failure_fingerprint: "fp_syntax_error",
    top_findings: ["[G1 ERROR] invalid syntax"],
  },
];

describe("Triage Diagnostics, AttemptCompare, and TriageConsole", () => {
  let sendSpy: MockInstance;
  let writeTextSpy: MockInstance;

  beforeEach(() => {
    vi.clearAllMocks();
    useRunStore.setState({
      byProject: {
        "proj-1": {
          runState: "HALTED_MAX_ATTEMPTS",
          runVersion: 1,
          currentModuleId: "mod-1",
          autoPilot: false,
          pause: null,
          modules: [
            {
              id: "mod-1",
              order_index: 1,
              title: "User Authentication",
              status: "FAILED",
              code_attempts: 5,
              kind: "CODE",
            },
          ],
          attempts: {
            "mod-1": SAMPLE_ATTEMPTS as unknown as Array<{
              id: string;
              module_id: string;
              number: number;
              ladder_level: number;
              passed: boolean | null;
              failure_class: string | null;
              failure_fingerprint: string | null;
              created_at: string;
              finished_at: string | null;
            }>,
          },
          lastEventSeq: 1,
          pendingDecisions: [],
        },
      },
    });

    vi.spyOn(projectsApi, "haltReport").mockResolvedValue({
      path: "halt-reports/mod-1.md",
      content: SAMPLE_HALT_REPORT,
    });

    sendSpy = vi.spyOn(controlApi, "send").mockResolvedValue({
      ok: true,
      state: "DISPATCHED",
      message: "Command accepted",
    });

    writeTextSpy = vi
      .spyOn(navigator.clipboard, "writeText")
      .mockResolvedValue(undefined);
  });

  afterEach(() => {
    cleanup();
  });

  // 1. Helper utilities
  describe("Helper Utilities", () => {
    it("identifies halted states and awaiting decision correctly", () => {
      expect(isHaltedState("HALTED_MAX_ATTEMPTS")).toBe(true);
      expect(isHaltedState("HALTED_STALLED")).toBe(true);
      expect(isHaltedState("HALTED_POLICY")).toBe(true);
      expect(isHaltedState("HALTED_INFRA")).toBe(true);
      expect(isHaltedState("AWAITING_DECISION")).toBe(true);
      expect(isHaltedState("RUNNING")).toBe(false);
      expect(isHaltedState("IDLE")).toBe(false);
      expect(isHaltedState("COMPLETED")).toBe(false);
      expect(isHaltedState("PAUSED")).toBe(false);
    });

    it("extracts loop analysis section from markdown report", () => {
      const text = extractLoopAnalysis(SAMPLE_HALT_REPORT);
      expect(text).toContain(
        "Loop pattern detected: repeating failure fingerprint fp_auth_timeout",
      );
    });

    it("extracts inspect bash commands from markdown report", () => {
      const cmds = extractInspectCommands(SAMPLE_HALT_REPORT);
      expect(cmds).toEqual([
        "git checkout gladron/mod-1",
        "pytest tests/test_auth.py -q",
      ]);
    });

    it("assigns stable fingerprint group letters [A], [B] to repeated fingerprints", () => {
      const fps = [
        "fp_auth_timeout",
        "fp_syntax_error",
        "fp_auth_timeout",
        "fp_syntax_error",
        "fp_unique",
      ];
      const groups = assignFingerprintGroups(fps);

      expect(groups.size).toBe(2);
      expect(groups.get("fp_auth_timeout")).toEqual({
        letter: "A",
        icon: "🔁",
        isRepeated: true,
      });
      expect(groups.get("fp_syntax_error")).toEqual({
        letter: "B",
        icon: "🔁",
        isRepeated: true,
      });
      expect(groups.get("fp_unique")).toBeUndefined();
    });
  });

  // 2. Visibility
  describe("Visibility Rules", () => {
    it("renders null when run state is IDLE, RUNNING, or COMPLETED", () => {
      const { container, rerender } = render(
        <TriageConsole projectId="proj-1" runState="IDLE" />,
      );
      expect(container.firstChild).toBeNull();

      rerender(<TriageConsole projectId="proj-1" runState="RUNNING" />);
      expect(container.firstChild).toBeNull();

      rerender(<TriageConsole projectId="proj-1" runState="COMPLETED" />);
      expect(container.firstChild).toBeNull();
    });

    it("renders console when run state is HALTED_* or AWAITING_DECISION", () => {
      const { rerender } = render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );
      expect(
        screen.getByRole("region", { name: "Triage Console" }),
      ).toBeInTheDocument();
      expect(screen.getByText(/Triage Console: Module 1/)).toBeInTheDocument();

      rerender(
        <TriageConsole
          projectId="proj-1"
          runState="AWAITING_DECISION"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );
      expect(
        screen.getByRole("region", { name: "Triage Console" }),
      ).toBeInTheDocument();
    });
  });

  // 3. Halt report rendering
  describe("Halt Report", () => {
    it("renders diagnostic halt report safely and extracts loop analysis", () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
          attempts={SAMPLE_ATTEMPTS}
        />,
      );

      // SafeMarkdown renders report content
      expect(screen.getByText(/Halt Report: Module 1/)).toBeInTheDocument();
      expect(
        screen.getAllByText(/Loop pattern detected/).length,
      ).toBeGreaterThanOrEqual(1);

      // Loop analysis callout box
      const loopBox = screen.getByTestId("loop-analysis-box");
      expect(loopBox).toBeInTheDocument();
      expect(loopBox).toHaveTextContent("Where the model looped");
    });

    it("sanitizes malicious markup in halt report safely", () => {
      const maliciousReport = `## Loop Analysis\nMalicious attack <script>window.pwned = true;</script><img src=x onerror=alert(1)>`;
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={maliciousReport}
          attempts={SAMPLE_ATTEMPTS}
        />,
      );

      expect(
        screen.getAllByText(/Malicious attack/).length,
      ).toBeGreaterThanOrEqual(1);
      expect(document.querySelector("script")).toBeNull();
    });
  });

  // 4. AttemptCompare
  describe("AttemptCompare", () => {
    it("renders attempts with short commit (7 chars), adapter, and fingerprint grouping letters [A], [B]", () => {
      render(
        <AttemptCompare
          attempts={SAMPLE_ATTEMPTS}
          loopAnalysis="Loop analysis text"
        />,
      );

      // Short commit (7 characters)
      expect(screen.getByText("a1b2c3d")).toBeInTheDocument();
      expect(screen.getByText("e4f5a6b")).toBeInTheDocument();

      // Fingerprint grouping letters [A] and [B]
      const groupAs = screen.getAllByText(/\[A\]/);
      expect(groupAs.length).toBe(2);

      const groupBs = screen.getAllByText(/\[B\]/);
      expect(groupBs.length).toBe(2);

      // Adapter names
      expect(screen.getAllByText("agy_headless").length).toBeGreaterThan(0);
      expect(screen.getByText("mcp_file")).toBeInTheDocument();
    });

    it("allows selecting two attempts and triggers onCompareDiff", () => {
      const compareDiffSpy = vi.fn();
      render(
        <AttemptCompare
          attempts={SAMPLE_ATTEMPTS}
          onCompareDiff={compareDiffSpy}
        />,
      );

      const pickerA = screen.getByLabelText("Select first attempt to compare");
      const pickerB = screen.getByLabelText("Select second attempt to compare");
      const compareBtn = screen.getByRole("button", { name: "Compare diffs" });

      fireEvent.change(pickerA, { target: { value: "att-1" } });
      fireEvent.change(pickerB, { target: { value: "att-3" } });
      fireEvent.click(compareBtn);

      expect(compareDiffSpy).toHaveBeenCalledWith("att-1", "att-3");
    });
  });

  // 5. Action 1: Whisper
  describe("Action 1: Whisper", () => {
    it("enforces 500 characters limit and live counter", () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
          humanResumeAttempts={3}
        />,
      );

      const textarea = screen.getByLabelText("Whisper hint");
      expect(textarea).toHaveAttribute("maxLength", "500");

      expect(screen.getByText("0/500")).toBeInTheDocument();
      expect(
        screen.getByText(
          "Gives the worker one sentence of guidance and 3 more attempts",
        ),
      ).toBeInTheDocument();

      fireEvent.change(textarea, {
        target: { value: "Focus on verifying JWT expiration" },
      });
      expect(screen.getByText("33/500")).toBeInTheDocument();
    });

    it("dispatches whisper command and clears input on success", async () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      const textarea = screen.getByLabelText("Whisper hint");
      const submitBtn = screen.getByRole("button", {
        name: "Send hint and retry",
      });

      // Disabled when empty
      expect(submitBtn).toBeDisabled();

      fireEvent.change(textarea, {
        target: { value: "Use PyJWT instead of jose" },
      });
      expect(submitBtn).toBeEnabled();

      fireEvent.click(submitBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("proj-1", "whisper", {
          text: "Use PyJWT instead of jose",
        });
      });
      expect(textarea).toHaveValue("");
    });
  });

  // 6. Action 2: Time Machine
  describe("Action 2: Time Machine", () => {
    it("shows ladder level select, optional criteria, confirmation dialog mentioning branch reset, and sends command", async () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      const levelSelect = screen.getByLabelText("Ladder level");
      expect(levelSelect).toHaveValue("4"); // default 4

      fireEvent.change(levelSelect, { target: { value: "3" } });
      const criteriaTextarea = screen.getByLabelText("Edited criteria");
      fireEvent.change(criteriaTextarea, {
        target: { value: '{"criteria": "mock test"}' },
      });

      const rollbackBtn = screen.getByRole("button", {
        name: "Roll back to checkpoint and restart",
      });
      fireEvent.click(rollbackBtn);

      // Confirm modal appears stating branch will be reset to gladron/pre-mod-1
      expect(screen.getByText("Roll back to checkpoint?")).toBeInTheDocument();
      expect(
        screen.getByText(/The branch will be reset to gladron\/pre-mod-1/),
      ).toBeInTheDocument();

      const confirmBtn = screen.getByRole("button", {
        name: "Roll back branch",
      });
      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("proj-1", "time_machine", {
          level: 3,
          edited_spec: { criteria: "mock test" },
        });
      });
    });
  });

  // 7. Action 3: Fix by Hand and Continue
  describe("Action 3: Fix by Hand and Continue", () => {
    it("renders copyable inspect commands, explains gate running, and dispatches manual_fix_continue", async () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      expect(
        screen.getByText("Gladron will still run all gates on your commit."),
      ).toBeInTheDocument();
      expect(
        screen.getAllByText(/git checkout gladron\/mod-1/).length,
      ).toBeGreaterThanOrEqual(1);

      const copyBtn = screen.getByRole("button", { name: "Copy commands" });
      fireEvent.click(copyBtn);

      await waitFor(() => {
        expect(writeTextSpy).toHaveBeenCalledWith(
          "git checkout gladron/mod-1\npytest tests/test_auth.py -q",
        );
      });

      const verifyBtn = screen.getByRole("button", {
        name: "I committed a fix — verify it",
      });
      fireEvent.click(verifyBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith(
          "proj-1",
          "manual_fix_continue",
          undefined,
        );
      });
    });
  });

  // 8. Action 4: Retry from Level
  describe("Action 4: Retry from Level", () => {
    it("selects ladder level and sends retry_from_level command", async () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      const levelSelect = screen.getByLabelText("Retry ladder level");
      fireEvent.change(levelSelect, { target: { value: "4" } });

      const retryBtn = screen.getByRole("button", { name: "Retry from level" });
      fireEvent.click(retryBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("proj-1", "retry_from_level", {
          level: 4,
        });
      });
    });
  });

  // 9. Action 5: Edit Module and Retry
  describe("Action 5: Edit Module and Retry", () => {
    it("opens edit modal, edits patch criteria, and dispatches edit_module_and_retry", async () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      const openModalBtn = screen.getByRole("button", {
        name: "Edit module and retry",
      });
      fireEvent.click(openModalBtn);

      // Modal open
      expect(screen.getByText("Edit Module and Retry")).toBeInTheDocument();
      const patchInput = screen.getByLabelText("Module patch criteria");
      fireEvent.change(patchInput, {
        target: { value: '{"acceptance_criteria": ["JWT auth working"]}' },
      });

      const saveBtn = screen.getByRole("button", { name: "Save and retry" });
      fireEvent.click(saveBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith(
          "proj-1",
          "edit_module_and_retry",
          {
            patch: { acceptance_criteria: ["JWT auth working"] },
          },
        );
      });
    });
  });

  // 10. Action 6: Skip Module
  describe("Action 6: Skip Module", () => {
    it("validates reason length >= 10, opens confirm dialog, and dispatches skip_module", async () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      const reasonInput = screen.getByLabelText("Skip module reason");
      const skipBtn = screen.getByRole("button", { name: "Skip module" });

      expect(skipBtn).toBeDisabled();

      // Input < 10 characters -> still disabled
      fireEvent.change(reasonInput, { target: { value: "Short" } });
      expect(
        screen.getByText(/Reason must be at least 10 characters/),
      ).toBeInTheDocument();
      expect(skipBtn).toBeDisabled();

      // Input >= 10 characters -> enabled
      fireEvent.change(reasonInput, {
        target: {
          value: "Skipping module because external API is temporarily down",
        },
      });
      expect(skipBtn).toBeEnabled();

      fireEvent.click(skipBtn);

      // Confirm modal opens
      expect(screen.getByText("Skip module 1?")).toBeInTheDocument();
      const confirmBtn = screen.getByRole("button", { name: "Confirm skip" });
      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("proj-1", "skip_module", {
          reason: "Skipping module because external API is temporarily down",
        });
      });
    });
  });

  // 11. Action 7: Force Pass (Danger Zone)
  describe("Action 7: Force Pass", () => {
    it("is collapsed by default in danger zone, explains risk, requires reason >= 20 and typed module number", async () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      const dangerZone = screen
        .getByText("Danger zone: Force pass module")
        .closest("details");
      expect(dangerZone).not.toHaveAttribute("open");

      // Open details
      if (dangerZone) {
        dangerZone.setAttribute("open", "");
      }

      // Check explanation
      expect(
        screen.getByText(
          /This marks the module as passed WITHOUT passing the gates. It is recorded in the audit log, flagged in the UI and disables auto-pilot until you acknowledge it./,
        ),
      ).toBeInTheDocument();

      const reasonTextarea = screen.getByLabelText("Force pass reason");
      const confirmOrderInput = screen.getByLabelText("Confirm module number");
      const forcePassBtn = screen.getByRole("button", {
        name: "Force pass module",
      });

      expect(forcePassBtn).toBeDisabled();

      // Reason < 20 chars
      fireEvent.change(reasonTextarea, {
        target: { value: "Too short reason" },
      });
      fireEvent.change(confirmOrderInput, { target: { value: "1" } });
      expect(forcePassBtn).toBeDisabled();

      // Reason >= 20 chars but wrong module number
      fireEvent.change(reasonTextarea, {
        target: {
          value:
            "Verified manually by security team under emergency override",
        },
      });
      fireEvent.change(confirmOrderInput, { target: { value: "99" } });
      expect(forcePassBtn).toBeDisabled();

      // Both conditions satisfied
      fireEvent.change(confirmOrderInput, { target: { value: "1" } });
      expect(forcePassBtn).toBeEnabled();

      fireEvent.click(forcePassBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("proj-1", "force_pass", {
          reason:
            "Verified manually by security team under emergency override",
        });
      });
    });
  });

  // 12. Action 8: Abort Run
  describe("Action 8: Abort Run", () => {
    it("triggers emergency stop confirm dialog and sends abort command", async () => {
      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      const abortBtn = screen.getByRole("button", { name: "Abort" });
      fireEvent.click(abortBtn);

      // Confirm dialog opens
      expect(
        screen.getByText("Emergency Stop / Abort Run?"),
      ).toBeInTheDocument();

      const confirmAbortBtn = screen.getByRole("button", { name: "Abort run" });
      fireEvent.click(confirmAbortBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith("proj-1", "abort", undefined);
      });
    });
  });

  // 13. In-flight command disable & alert message
  describe("In-Flight Disabling & Feedback", () => {
    it("disables all action buttons while a command is in-flight and renders returned message", async () => {
      let resolveControl!: (val: {
        ok: boolean;
        state: string;
        message: string;
      }) => void;
      sendSpy.mockImplementation(
        () =>
          new Promise((resolve) => {
            resolveControl = resolve;
          }),
      );

      render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      const whisperInput = screen.getByLabelText("Whisper hint");
      fireEvent.change(whisperInput, { target: { value: "Hint" } });
      const sendHintBtn = screen.getByRole("button", {
        name: "Send hint and retry",
      });
      fireEvent.click(sendHintBtn);

      // Command is now in flight -> buttons disabled
      expect(sendHintBtn).toBeDisabled();
      expect(
        screen.getByRole("button", {
          name: "Roll back to checkpoint and restart",
        }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "I committed a fix — verify it" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Retry from level" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Edit module and retry" }),
      ).toBeDisabled();
      expect(screen.getByRole("button", { name: "Abort" })).toBeDisabled();

      // Resolve API call
      resolveControl({
        ok: true,
        state: "DISPATCHED",
        message: "Hint dispatched to worker",
      });

      await waitFor(() => {
        expect(
          screen.getByText("Hint dispatched to worker"),
        ).toBeInTheDocument();
      });
    });
  });

  // 14. Auto-closing behavior
  describe("Auto-closing behavior", () => {
    it("calls onClose when state transitions from HALTED to RUNNING", () => {
      const closeSpy = vi.fn();
      const { rerender } = render(
        <TriageConsole
          projectId="proj-1"
          runState="HALTED_MAX_ATTEMPTS"
          onClose={closeSpy}
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      rerender(
        <TriageConsole
          projectId="proj-1"
          runState="RUNNING"
          onClose={closeSpy}
          haltReportContent={SAMPLE_HALT_REPORT}
        />,
      );

      expect(closeSpy).toHaveBeenCalled();
    });
  });

  // 15. OverrideBanner
  describe("OverrideBanner", () => {
    it("renders when override is active and dispatches acknowledge_override command", async () => {
      const acknowledgeSpy = vi.fn();
      render(
        <OverrideBanner
          projectId="proj-1"
          active={true}
          onAcknowledge={acknowledgeSpy}
        />,
      );

      expect(screen.getByRole("alert")).toBeInTheDocument();
      expect(screen.getByText("Manual override active")).toBeInTheDocument();

      const ackBtn = screen.getByRole("button", { name: "Acknowledge" });
      fireEvent.click(ackBtn);

      await waitFor(() => {
        expect(sendSpy).toHaveBeenCalledWith(
          "proj-1",
          "acknowledge_override",
        );
        expect(acknowledgeSpy).toHaveBeenCalled();
      });

      // Banner hides after acknowledge
      await waitFor(() => {
        expect(screen.queryByText("Manual override active")).toBeNull();
      });
    });

    it("renders automatically from runStore pause.reason === 'manual_override'", () => {
      useRunStore.setState({
        byProject: {
          "proj-override": {
            runState: "PAUSED",
            runVersion: 1,
            currentModuleId: "mod-1",
            autoPilot: false,
            pause: { reason: "manual_override" },
            modules: [],
            attempts: {},
            lastEventSeq: 1,
            pendingDecisions: [],
          },
        },
      });

      render(<OverrideBanner projectId="proj-override" />);
      expect(screen.getByText("Manual override active")).toBeInTheDocument();
    });
  });
});
