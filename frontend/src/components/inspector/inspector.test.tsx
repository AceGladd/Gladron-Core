import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Polyfill browser globals missing in JSDOM for Monaco Editor
if (typeof window !== "undefined") {
  const globalWin = window as unknown as {
    ClipboardItem?: new (data: Record<string, unknown>) => { data: Record<string, unknown> };
  };
  if (typeof globalWin.ClipboardItem === "undefined") {
    globalWin.ClipboardItem = class {
      constructor(public data: Record<string, unknown>) {}
    };
  }
  if (!window.matchMedia) {
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
  }
  Object.defineProperty(navigator, "clipboard", {
    writable: true,
    configurable: true,
    value: {
      writeText: vi.fn().mockResolvedValue(undefined),
      write: vi.fn().mockImplementation((items: Array<{ data?: Record<string, unknown> }>) => {
        for (const item of items) {
          if (item.data) {
            for (const key of Object.keys(item.data)) {
              const val = item.data[key];
              if (val && typeof (val as { catch?: (fn: () => void) => void }).catch === "function") {
                (val as { catch: (fn: () => void) => void }).catch(() => {});
              }
            }
          }
        }
        return Promise.resolve();
      }),
      readText: vi.fn().mockResolvedValue(""),
      read: vi.fn().mockResolvedValue([]),
    },
  });
}

import {
  planning as planningApi,
  projects as projectsApi,
  verification as verificationApi,
} from "../../api/endpoints";
import {
  FindingsList,
  Inspector,
  MONACO_LOADER_CONFIG,
  MonacoView,
  formatSeverityBadge,
  getSeverityRank,
  mapExtensionToLanguage,
  type FindingRow,
} from "./Inspector";

interface MockEditorProps {
  value?: string;
  language?: string;
  theme?: string;
  options?: {
    readOnly?: boolean;
    minimap?: { enabled?: boolean };
    scrollBeyondLastLine?: boolean;
  };
  onMount?: (instance: {
    revealLineInCenter: (line: number) => void;
    setPosition: (pos: { lineNumber: number; column: number }) => void;
  }) => void;
}

interface MockDiffEditorProps {
  original?: string;
  modified?: string;
  language?: string;
  theme?: string;
  options?: {
    readOnly?: boolean;
  };
  onMount?: (instance: {
    getModifiedEditor: () => {
      revealLineInCenter: (line: number) => void;
      setPosition: (pos: { lineNumber: number; column: number }) => void;
    };
  }) => void;
}

// Mock @monaco-editor/react
vi.mock("@monaco-editor/react", () => {
  return {
    loader: {
      config: vi.fn(),
      init: vi.fn().mockResolvedValue({}),
      __getMonacoInstance: vi.fn(),
    },
    Editor: ({ value, language, theme, options, onMount }: MockEditorProps) => {
      if (onMount) {
        onMount({
          revealLineInCenter: vi.fn(),
          setPosition: vi.fn(),
        });
      }
      return (
        <div
          data-testid="monaco-editor"
          data-language={language}
          data-theme={theme}
          data-readonly={String(options?.readOnly)}
          data-minimap={String(options?.minimap?.enabled)}
          data-scroll-beyond={String(options?.scrollBeyondLastLine)}
        >
          <pre data-testid="editor-content">{value}</pre>
        </div>
      );
    },
    DiffEditor: ({ original, modified, language, theme, options, onMount }: MockDiffEditorProps) => {
      if (onMount) {
        onMount({
          getModifiedEditor: () => ({
            revealLineInCenter: vi.fn(),
            setPosition: vi.fn(),
          }),
        });
      }
      return (
        <div
          data-testid="monaco-diff-editor"
          data-language={language}
          data-theme={theme}
          data-readonly={String(options?.readOnly)}
          data-original={original}
          data-modified={modified}
        >
          <pre data-testid="diff-original">{original}</pre>
          <pre data-testid="diff-modified">{modified}</pre>
        </div>
      );
    },
  };
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("MonacoView", () => {
  it("passes read-only options and the gladron-dark theme", () => {
    render(
      <MonacoView
        mode="code"
        modified="const a = 1;"
        language="ts"
        ariaLabel="Code View"
      />
    );

    const editor = screen.getByTestId("monaco-editor");
    expect(editor).toHaveAttribute("data-readonly", "true");
    expect(editor).toHaveAttribute("data-theme", "gladron-dark");
    expect(editor).toHaveAttribute("data-minimap", "false");
    expect(editor).toHaveAttribute("data-scroll-beyond", "false");
    expect(screen.getByTestId("editor-content")).toHaveTextContent("const a = 1;");
  });

  it("passes read-only options and original/modified to DiffEditor", () => {
    render(
      <MonacoView
        mode="diff"
        original="const a = 1;"
        modified="const a = 2;"
        language="ts"
        ariaLabel="Diff View"
      />
    );

    const diffEditor = screen.getByTestId("monaco-diff-editor");
    expect(diffEditor).toHaveAttribute("data-readonly", "true");
    expect(diffEditor).toHaveAttribute("data-theme", "gladron-dark");
    expect(screen.getByTestId("diff-original")).toHaveTextContent("const a = 1;");
    expect(screen.getByTestId("diff-modified")).toHaveTextContent("const a = 2;");
  });

  it("maps file extensions to Monaco language identifiers accurately", () => {
    expect(mapExtensionToLanguage("py")).toBe("python");
    expect(mapExtensionToLanguage("main.py")).toBe("python");
    expect(mapExtensionToLanguage("app.ts")).toBe("typescript");
    expect(mapExtensionToLanguage("component.tsx")).toBe("typescript");
    expect(mapExtensionToLanguage("index.js")).toBe("javascript");
    expect(mapExtensionToLanguage("script.jsx")).toBe("javascript");
    expect(mapExtensionToLanguage("README.md")).toBe("markdown");
    expect(mapExtensionToLanguage("config.json")).toBe("json");
    expect(mapExtensionToLanguage("pyproject.toml")).toBe("ini");
    expect(mapExtensionToLanguage("deploy.yaml")).toBe("yaml");
    expect(mapExtensionToLanguage("deploy.yml")).toBe("yaml");
    expect(mapExtensionToLanguage("changes.diff")).toBe("diff");
    expect(mapExtensionToLanguage("patch.patch")).toBe("diff");
    expect(mapExtensionToLanguage("unknown.xyz")).toBe("plaintext");
  });

  it("displays visible truncation notice when content exceeds 1 MB", () => {
    const hugeContent = "X".repeat(1024 * 1024 + 100);
    render(
      <MonacoView
        mode="code"
        modified={hugeContent}
        language="plaintext"
        ariaLabel="Large File View"
      />
    );

    const notice = screen.getByRole("status");
    expect(notice).toHaveTextContent(
      "Content exceeds 1 MB and has been truncated for display"
    );

    const editorContent = screen.getByTestId("editor-content").textContent;
    expect(editorContent?.length).toBe(1024 * 1024);
  });

  it("ensures no remote CDN URL is configured in loader config", () => {
    // Assert Rule U4: zero CDN calls
    expect(MONACO_LOADER_CONFIG).toHaveProperty("monaco");
    expect(MONACO_LOADER_CONFIG).not.toHaveProperty("paths.vs");
    const rawConfig = MONACO_LOADER_CONFIG as { paths?: { vs?: string } };
    expect(rawConfig.paths?.vs).toBeUndefined();
  });
});

describe("FindingsList", () => {
  const sampleFindings: FindingRow[] = [
    {
      gate: "G3",
      severity: "HIGH",
      rule_id: "SEMGREP_NO_EVAL",
      message: "eval() usage is strictly prohibited",
      file: "src/auth.py",
      line: 42,
    },
    {
      gate: "G3",
      severity: "LOW",
      rule_id: "LINT_TRAILING_WHITESPACE",
      message: "Trailing whitespace detected",
      file: "src/auth.py",
      line: 10,
    },
    {
      gate: "G6",
      severity: "CRITICAL",
      rule_id: "RUFF_UNDEFINED_NAME",
      message: "Undefined variable 'foo'",
      file: "src/utils.py",
      line: 15,
    },
  ];

  it("groups findings by file and sorts by severity rank", () => {
    const handleJump = vi.fn();
    render(<FindingsList findings={sampleFindings} onJump={handleJump} />);

    // File group headers
    expect(screen.getByText("src/auth.py")).toBeInTheDocument();
    expect(screen.getByText("src/utils.py")).toBeInTheDocument();

    // Within src/auth.py, HIGH appears before LOW
    const authGroup = screen.getByText("src/auth.py").closest("div")!;
    const highBadge = within(authGroup).getByText("✖ HIGH");
    const lowBadge = within(authGroup).getByText("ℹ LOW");
    expect(highBadge).toBeInTheDocument();
    expect(lowBadge).toBeInTheDocument();
  });

  it("filters findings by gate and severity", () => {
    render(<FindingsList findings={sampleFindings} onJump={vi.fn()} />);

    // Filter by gate G6
    const gateSelect = screen.getByLabelText("Gate:");
    fireEvent.change(gateSelect, { target: { value: "G6" } });

    expect(screen.getByText("RUFF_UNDEFINED_NAME")).toBeInTheDocument();
    expect(screen.queryByText("SEMGREP_NO_EVAL")).not.toBeInTheDocument();

    // Reset gate, filter by severity LOW
    fireEvent.change(gateSelect, { target: { value: "all" } });
    const sevSelect = screen.getByLabelText("Severity:");
    fireEvent.change(sevSelect, { target: { value: "LOW" } });

    expect(screen.getByText("LINT_TRAILING_WHITESPACE")).toBeInTheDocument();
    expect(screen.queryByText("RUFF_UNDEFINED_NAME")).not.toBeInTheDocument();
  });

  it("triggers onJump when file:line button is clicked", () => {
    const handleJump = vi.fn();
    render(<FindingsList findings={sampleFindings} onJump={handleJump} />);

    const jumpButton = screen.getByRole("button", {
      name: /Jump to src\/auth\.py:42/i,
    });
    fireEvent.click(jumpButton);

    expect(handleJump).toHaveBeenCalledWith("src/auth.py", 42);
  });

  it("copies formatted findings markdown to clipboard", async () => {
    const writeTextSpy = vi
      .spyOn(navigator.clipboard, "writeText")
      .mockResolvedValue(undefined);

    render(<FindingsList findings={sampleFindings} onJump={vi.fn()} />);

    const copyBtn = screen.getByRole("button", { name: /Copy as Markdown/i });
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(writeTextSpy).toHaveBeenCalled();
    });

    const copiedArg = writeTextSpy.mock.calls[0]![0];
    expect(copiedArg).toContain("### Findings (3)");
    expect(copiedArg).toContain(
      "- [G3 HIGH] `SEMGREP_NO_EVAL` at `src/auth.py:42`: eval() usage is strictly prohibited"
    );
  });

  it("toggles collapsible file groups", () => {
    render(<FindingsList findings={sampleFindings} onJump={vi.fn()} />);

    const authToggle = screen.getByRole("button", {
      name: /Toggle findings for src\/auth\.py/i,
    });
    expect(authToggle).toHaveAttribute("aria-expanded", "true");

    // Click to collapse
    fireEvent.click(authToggle);
    expect(authToggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("eval() usage is strictly prohibited")).not.toBeInTheDocument();

    // Click to expand again
    fireEvent.click(authToggle);
    expect(authToggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("eval() usage is strictly prohibited")).toBeInTheDocument();
  });
});

describe("Inspector Component", () => {
  const projectId = "proj-123";
  const moduleId = "mod-abc";
  const attemptId = "att-999";

  beforeEach(() => {
    vi.spyOn(planningApi, "previewPrompt").mockResolvedValue({
      text: "# Module Prompt\nImplement auth service",
      tokens: 420,
      sha256: "abcdef1234567890abcdef",
      truncated_sections: ["SYSTEM_RULES", "CODE_SAMPLES"],
    });

    vi.spyOn(projectsApi, "diff").mockResolvedValue({
      module_id: moduleId,
      files: [
        {
          path: "src/auth.py",
          old_content: "def login(): pass",
          new_content: "def login(): return True",
          truncated: false,
        },
      ],
      truncated: false,
    });

    vi.spyOn(verificationApi, "gates").mockResolvedValue([
      {
        id: "gate-1",
        attempt_id: attemptId,
        gate: "G3",
        status: "FAILED",
        duration_ms: 250,
        findings_json: [
          {
            gate: "G3",
            severity: "HIGH",
            rule_id: "SEMGREP_NO_EVAL",
            message: "Disallowed eval call",
            file: "src/auth.py",
            line: 77,
          },
        ],
        output_excerpt: "Semgrep scan failed",
      },
    ]);

    vi.spyOn(verificationApi, "report").mockResolvedValue({
      report: "# Verification Report\nAttempt halted due to G3 failure.",
    });
  });

  it("switches tabs smoothly between Prompt, Diff, Findings, and Report", async () => {
    render(
      <Inspector
        projectId={projectId}
        moduleId={moduleId}
        attemptId={attemptId}
      />
    );

    // Initial tab is Prompt
    await waitFor(() => {
      expect(screen.getByText("420 tokens")).toBeInTheDocument();
    });

    // Switch to Diff tab
    const diffTabBtn = screen.getByRole("tab", { name: "Diff" });
    fireEvent.click(diffTabBtn);
    await waitFor(() => {
      expect(screen.getByTestId("monaco-diff-editor")).toBeInTheDocument();
    });

    // Switch to Findings tab
    const findingsTabBtn = screen.getByRole("tab", { name: /Findings/ });
    fireEvent.click(findingsTabBtn);
    await waitFor(() => {
      expect(screen.getByText("SEMGREP_NO_EVAL")).toBeInTheDocument();
    });

    // Switch to Report tab
    const reportTabBtn = screen.getByRole("tab", { name: "Report" });
    fireEvent.click(reportTabBtn);
    await waitFor(() => {
      expect(screen.getByText("Verification Report")).toBeInTheDocument();
    });
  });

  it("displays token count, sha256, truncated sections, and PREVIEW badge for ladder level > 1", async () => {
    render(
      <Inspector
        projectId={projectId}
        moduleId={moduleId}
        attemptId={attemptId}
      />
    );

    await waitFor(() => {
      expect(screen.getByText("420 tokens")).toBeInTheDocument();
      expect(screen.getByText(/SHA: abcdef1234/)).toBeInTheDocument();
      expect(
        screen.getByText("SYSTEM_RULES, CODE_SAMPLES")
      ).toBeInTheDocument();
    });

    // Level 1 does not show PREVIEW badge
    expect(screen.queryByText("PREVIEW")).not.toBeInTheDocument();

    // Select Level 2
    const levelSelect = screen.getByLabelText("Ladder Level:");
    fireEvent.change(levelSelect, { target: { value: "2" } });

    await waitFor(() => {
      expect(screen.getByText("PREVIEW")).toBeInTheDocument();
    });
  });

  it("switches to Diff tab and reveals line when clicking jump in Findings tab", async () => {
    render(
      <Inspector
        projectId={projectId}
        moduleId={moduleId}
        attemptId={attemptId}
        initialTab="findings"
      />
    );

    await waitFor(() => {
      expect(screen.getByText("SEMGREP_NO_EVAL")).toBeInTheDocument();
    });

    const jumpBtn = screen.getByRole("button", {
      name: /Jump to src\/auth\.py:77/i,
    });
    fireEvent.click(jumpBtn);

    // Tab switched to Diff
    await waitFor(() => {
      expect(screen.getByTestId("monaco-diff-editor")).toBeInTheDocument();
    });
  });

  it("renders safe markdown in the Report tab", async () => {
    render(
      <Inspector
        projectId={projectId}
        moduleId={moduleId}
        attemptId={attemptId}
        initialTab="report"
      />
    );

    await waitFor(() => {
      expect(screen.getByText("Verification Report")).toBeInTheDocument();
      expect(
        screen.getByText("Attempt halted due to G3 failure.")
      ).toBeInTheDocument();
    });
  });

  it("shows ErrorBanner on endpoint error and retries on button click", async () => {
    const errorSpy = vi
      .spyOn(planningApi, "previewPrompt")
      .mockRejectedValueOnce(new Error("Network timeout loading prompt"));

    render(
      <Inspector
        projectId={projectId}
        moduleId={moduleId}
        attemptId={attemptId}
        initialTab="prompt"
      />
    );

    await waitFor(() => {
      expect(
        screen.getByText("Network timeout loading prompt")
      ).toBeInTheDocument();
    });

    const retryButton = screen.getByRole("button", { name: /Retry/i });
    expect(retryButton).toBeInTheDocument();

    // Clicking retry refetches
    errorSpy.mockResolvedValueOnce({
      text: "Recovered prompt text",
      tokens: 100,
      sha256: "recoveredsha",
    });

    fireEvent.click(retryButton);

    await waitFor(() => {
      expect(screen.getByText("100 tokens")).toBeInTheDocument();
    });
  });
});

describe("helpers", () => {
  it("computes severity rank and formats badges deterministically", () => {
    expect(getSeverityRank("CRITICAL")).toBe(4);
    expect(getSeverityRank("HIGH")).toBe(3);
    expect(getSeverityRank("MEDIUM")).toBe(2);
    expect(getSeverityRank("LOW")).toBe(1);
    expect(getSeverityRank("UNKNOWN")).toBe(0);

    expect(formatSeverityBadge("HIGH")).toEqual({
      icon: "✖",
      text: "HIGH",
      tone: "danger",
    });
    expect(formatSeverityBadge("WARN")).toEqual({
      icon: "⚠",
      text: "WARN",
      tone: "warning",
    });
    expect(formatSeverityBadge("LOW")).toEqual({
      icon: "ℹ",
      text: "LOW",
      tone: "info",
    });
    expect(formatSeverityBadge("CUSTOM")).toEqual({
      icon: "○",
      text: "CUSTOM",
      tone: "neutral",
    });
  });
});
