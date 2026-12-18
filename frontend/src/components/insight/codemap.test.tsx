import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { setToken } from "../../api/client";
import { codemap as codemapApi } from "../../api/endpoints";
import { CodeMapView } from "./InsightView";

describe("CodeMapView report availability contracts", () => {
  afterEach(() => {
    cleanup();
    setToken(null);
    vi.restoreAllMocks();
  });

  it("does not request /codemap/report when initial status has no built report", async () => {
    const statusSpy = vi.spyOn(codemapApi, "status").mockResolvedValue({
      provider: null,
      version: null,
      commit: "",
      built_at: null,
      node_count: 0,
      edge_count: 0,
      degraded: false,
      has_report: false,
    });
    const reportSpy = vi.spyOn(codemapApi, "report").mockResolvedValue({ report: "" });

    render(<CodeMapView projectId="proj-01" />);

    await waitFor(() => {
      expect(statusSpy).toHaveBeenCalledWith("proj-01");
    });
    expect(reportSpy).not.toHaveBeenCalled();
  });

  it("fetches plain-text report when status reports has_report=true", async () => {
    vi.spyOn(codemapApi, "status").mockResolvedValue({
      provider: "graphify",
      version: "0.4.0",
      commit: "abcdef123456",
      built_at: "2026-11-14T12:00:00Z",
      node_count: 12,
      edge_count: 20,
      degraded: false,
      has_report: true,
    });
    const reportSpy = vi
      .spyOn(codemapApi, "report")
      .mockResolvedValue({ report: "# Code Map Summary\n12 nodes indexed" });

    render(<CodeMapView projectId="proj-01" />);

    await waitFor(() => {
      expect(reportSpy).toHaveBeenCalledWith("proj-01");
    });
    expect(await screen.findByText(/12 nodes indexed/)).toBeInTheDocument();
  });

  it("permanently omits visual graph controls and iframe", () => {
    render(
      <CodeMapView
        projectId="proj-01"
        initialStatus={{
          provider: "builtin_python",
          version: "1.0.0",
          commit: "abcdef123456",
          built_at: "2026-11-14T12:00:00Z",
          node_count: 5,
          edge_count: 8,
          degraded: false,
          has_report: true,
        }}
        initialReport="# Report"
      />,
    );

    expect(screen.queryByRole("button", { name: "View graph" })).toBeNull();
    expect(screen.queryByTestId("codemap-iframe")).toBeNull();
    expect(screen.getByTestId("status-nodes")).toHaveTextContent("5");
    expect(screen.getByTestId("status-edges")).toHaveTextContent("8");
  });

  it("handles refresh timeout cleanly without unhandled rejection", async () => {
    const refreshSpy = vi.spyOn(codemapApi, "refresh").mockRejectedValueOnce(
      new DOMException("signal timed out", "TimeoutError"),
    );

    render(
      <CodeMapView
        projectId="proj-refresh-timeout"
        initialStatus={{ provider: "builtin", version: "1.0.0", commit: "1234567" }}
        initialReport="# Report"
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Refresh map" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Refresh map" })).not.toBeDisabled();
    });
    expect(refreshSpy).toHaveBeenCalledWith("proj-refresh-timeout");
  });
});
