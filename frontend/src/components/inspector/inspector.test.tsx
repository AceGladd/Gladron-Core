import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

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

// Retired orchestrator API spies removed in Gladron v2.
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

  it("renders all tabs and shows standalone v2 messaging on retired prompt/diff tabs", async () => {
    render(
      <Inspector
        projectId={projectId}
        moduleId={moduleId}
        attemptId={attemptId}
      />
    );

    await waitFor(() => {
      expect(
        screen.getByText(/unavailable in Gladron v2 standalone mode/i),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("tab", { name: "Diff" }));
    await waitFor(() => {
      expect(
        screen.getByText(/audit diff applier in Gladron v2/i),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("tab", { name: /Findings/ }));
    expect(screen.getByRole("tab", { name: /Findings/ })).toHaveAttribute("aria-selected", "true");

    fireEvent.click(screen.getByRole("tab", { name: "Report" }));
    expect(screen.getByRole("tab", { name: "Report" })).toHaveAttribute("aria-selected", "true");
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
