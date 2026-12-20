import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";
import { useShellStore } from "./store/useShellStore";

vi.mock("./api/brainApi", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api/brainApi")>();
  return {
    ...actual,
    fetchFleet: vi.fn().mockResolvedValue({ projects: [] }),
    fetchBrainModels: vi.fn().mockResolvedValue({ models: [] }),
    fetchProjectMemory: vi.fn().mockResolvedValue({ files: {} }),
    fetchHookLogs: vi.fn().mockResolvedValue({ logs: [] }),
    fetchMcpInspect: vi.fn().mockResolvedValue({ discover: {}, tools: [], skills: [] }),
  };
});

describe("Gladron v2 Dual-Panel App shell", () => {
  beforeEach(() => {
    useShellStore.setState({ activePanel: "splash", settingsOpen: false });
  });

  it("launches Gladron Brain Studio from splash and switches to lazy Core panel", async () => {
    render(<App />);
    expect(screen.getByTestId("startup-splash")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("launch-brain-card"));
    expect(screen.getByTestId("brain-studio-app")).toBeInTheDocument();
    expect(screen.getByTestId("window-controls")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("switch-to-core-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("classic-core-app")).toBeInTheDocument();
    });
    expect(screen.getByTestId("window-controls")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("switch-to-brain-btn"));
    expect(screen.getByTestId("brain-studio-app")).toBeInTheDocument();
  });
});
