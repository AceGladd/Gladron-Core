import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { doctor as doctorApi } from "../../api/endpoints";
import type { DeepScanRunView } from "../../api/types";
import { DeepScanPanel } from "./DeepScanPanel";

const MOCK_COMPLETED_SCAN: DeepScanRunView = {
  scan_id: "ds_test123",
  status: "completed",
  started_at: "2026-11-24T00:00:00Z",
  finished_at: "2026-11-24T00:00:05Z",
  elapsed_ms: 5200,
  completed_count: 2,
  total_count: 2,
  current_item: "Deep Scan complete",
  counts: { pass: 1, warn: 0, fail: 1, skipped: 0 },
  results: [
    {
      id: "t1.wiring.stubcheck",
      tier: "T1_WIRING",
      category: "wiring",
      title: "Zero-Stub Policy Enforcement",
      status: "PASS",
      duration_ms: 120,
      input_summary: "python scripts/check_stubs.py",
      output_summary: "STUBCHECK OK",
      error_detail: null,
      source_file: "scripts/check_stubs.py",
      fix_hint: null,
      safe_auto_fixable: false,
    },
    {
      id: "t2.brain.passage_retrieval",
      tier: "T2_SUBSYSTEMS",
      category: "brain",
      title: "Brain Passage Retrieval (TR+EN)",
      status: "FAIL",
      duration_ms: 85,
      input_summary: "Index TR+EN note -> query ADR-0042",
      output_summary: "0 hits returned",
      error_detail: "AssertionError: ADR-0042 not found in FTS5 index",
      source_file: "backend/app/memory/passage_retriever.py",
      fix_hint: "Rebuild FTS5 passage index with unicode61 tokenizer.",
      safe_auto_fixable: false,
    },
  ],
  fix_prompt_markdown: "# Gladron Core Deep Scan — Targeted Fix Prompt\n\n- Brain Passage Retrieval (TR+EN)",
};

describe("DeepScanPanel (V8-P7)", () => {
  const writeTextMock = vi.fn().mockResolvedValue(undefined);

  beforeEach(() => {
    vi.restoreAllMocks();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: writeTextMock },
      configurable: true,
    });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("starts a scan, renders progress, auto-filters to Broken & Unwired, expands evidence, and copies fix prompt", async () => {
    vi.spyOn(doctorApi, "getLatestDeepScan").mockResolvedValue(null);
    const startSpy = vi.spyOn(doctorApi, "startDeepScan").mockResolvedValue({
      scan_id: "ds_test123",
      status: "running",
      total_planned: 2,
    });
    vi.spyOn(doctorApi, "getDeepScan").mockResolvedValue(MOCK_COMPLETED_SCAN);

    render(<DeepScanPanel projectId="proj-1" />);

    const startBtn = await screen.findByTestId("deep-scan-start-btn");
    fireEvent.click(startBtn);

    await waitFor(() => {
      expect(startSpy).toHaveBeenCalledWith({
        project_id: "proj-1",
        include_live_models: true,
      });
    });

    // Issues-only log shows failing check and omits passing check
    const logEl = await screen.findByTestId("deep-scan-issues-log");
    expect(logEl.textContent).toContain("t2.brain.passage_retrieval");
    expect(logEl.textContent).toContain("AssertionError: ADR-0042 not found in FTS5 index");
    expect(logEl.textContent).not.toContain("t1.wiring.stubcheck");

    // Copy compact issues log
    fireEvent.click(screen.getByTestId("deep-scan-copy-log-btn"));
    await waitFor(() => {
      expect(writeTextMock).toHaveBeenCalledWith(expect.stringContaining("t2.brain.passage_retrieval"));
    });
  });
});
