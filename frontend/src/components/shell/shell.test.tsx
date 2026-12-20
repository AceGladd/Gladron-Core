import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  Layout,
  ProjectDrawer,
  Sidebar,
  TopBar,
  getProjectStatusDotTone,
} from "./shell";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Gladron v2 shell components", () => {
  it("derives status dot tones for idle, working, and attention states", () => {
    expect(getProjectStatusDotTone("IDLE")).toBe("idle");
    expect(getProjectStatusDotTone("RUNNING")).toBe("working");
    expect(getProjectStatusDotTone("PAUSED")).toBe("attention");
    expect(getProjectStatusDotTone("IDLE", "error")).toBe("attention");
  });

  it("renders Layout with topBar, sidebar, main content, and bottomPanel", () => {
    render(
      <Layout
        topBar={<div data-testid="top">Top</div>}
        sidebar={<div data-testid="side">Side</div>}
        bottomPanel={<div data-testid="bottom">Bottom</div>}
      >
        <div data-testid="main">Main</div>
      </Layout>,
    );
    expect(screen.getByTestId("top")).toBeInTheDocument();
    expect(screen.getByTestId("side")).toBeInTheDocument();
    expect(screen.getByTestId("main")).toBeInTheDocument();
    expect(screen.getByTestId("bottom")).toBeInTheDocument();
  });

  it("toggles sidebar via TopBar button", () => {
    const onToggle = vi.fn();
    render(<TopBar sidebarCollapsed={false} onToggleSidebar={onToggle} />);
    const btn = screen.getByRole("button", { name: /sidebar/i });
    fireEvent.click(btn);
    expect(onToggle).toHaveBeenCalledTimes(1);
  });

  it("switches workspace views and opens new project or settings from Sidebar", () => {
    const onSelectView = vi.fn();
    const onNewProject = vi.fn();
    const onOpenSettings = vi.fn();
    render(
      <Sidebar
        activeWorkspaceView="brain"
        onSelectWorkspaceView={onSelectView}
        onNewProject={onNewProject}
        onOpenSettings={onOpenSettings}
        unresolvedErrorCount={3}
      />,
    );
    fireEvent.click(screen.getByTestId("sidebar-new-project-btn"));
    expect(onNewProject).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /Settings/i }));
    expect(onOpenSettings).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByTestId("nav-doctor"));
    expect(onSelectView).toHaveBeenCalledWith("doctor");
  });

  it("renders ProjectDrawer title and close button", () => {
    const onClose = vi.fn();
    render(
      <ProjectDrawer open projectName="Alpha" title="Details" onClose={onClose}>
        <div>Drawer body</div>
      </ProjectDrawer>,
    );
    expect(screen.getByText("Details")).toBeInTheDocument();
    expect(screen.getByText("Drawer body")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-drawer-close"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
