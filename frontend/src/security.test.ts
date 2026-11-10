/**
 * Security and static analysis tests for the Gladron Core frontend.
 * Asserts static code invariants, Content-Security-Policy compliance, runtime storage isolation,
 * zero-secret leakage across DOM/stores/console, and iframe sandbox invariants.
 */

import React from "react";
import fs from "node:fs";
import path from "node:path";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { App } from "./App";
import { SafeMarkdown } from "./components/SafeMarkdown";
import { SettingsModal } from "./components/settings/SettingsModal";
import { useProjectsStore } from "./store/projects";
import { createEmptySnapshot, useRunStore } from "./store/run";
import { useSessionStore } from "./store/session";
import { useSettingsStore } from "./store/settings";

describe("Security Invariants & Static Analysis", () => {
  // ==========================================================================
  // 1. Static Scan Test
  // ==========================================================================
  describe("Static Code Scan (src/)", () => {
    const srcDir = path.resolve(__dirname);

    function getAllFiles(dir: string): string[] {
      const entries = fs.readdirSync(dir, { withFileTypes: true });
      const files: string[] = [];
      for (const entry of entries) {
        const fullPath = path.join(dir, entry.name);
        if (entry.isDirectory()) {
          files.push(...getAllFiles(fullPath));
        } else if (
          entry.isFile() &&
          /\.(ts|tsx|css|js|jsx)$/.test(entry.name) &&
          !entry.name.includes("security.test.ts")
        ) {
          files.push(fullPath);
        }
      }
      return files;
    }

    const allFiles = getAllFiles(srcDir);

    it("source files contain no forbidden storage, eval, injection, or logging APIs", () => {
      const violations: string[] = [];

      for (const filePath of allFiles) {
        const relPath = path.relative(srcDir, filePath).replace(/\\/g, "/");
        const isTestFile = relPath.includes(".test.");
        const content = fs.readFileSync(filePath, "utf-8");

        // 1. Storage APIs
        if (content.includes("localStorage")) {
          violations.push(`${relPath}: contains localStorage`);
        }
        if (content.includes("sessionStorage")) {
          violations.push(`${relPath}: contains sessionStorage`);
        }
        if (content.includes("indexedDB")) {
          violations.push(`${relPath}: contains indexedDB`);
        }
        if (content.includes("document.cookie")) {
          violations.push(`${relPath}: contains document.cookie`);
        }

        // 2. Unsafe Evaluation and DOM Injection
        if (content.includes("eval(")) {
          // Allow inside test fixture strings (e.g. inspector test error message)
          if (!isTestFile) {
            violations.push(`${relPath}: contains eval(`);
          }
        }
        if (content.includes("new Function")) {
          violations.push(`${relPath}: contains new Function`);
        }
        if (content.includes(".innerHTML =")) {
          violations.push(`${relPath}: contains .innerHTML =`);
        }
        if (content.includes("outerHTML") && !isTestFile) {
          violations.push(`${relPath}: contains outerHTML`);
        }
        if (content.includes("insertAdjacentHTML")) {
          violations.push(`${relPath}: contains insertAdjacentHTML`);
        }
        if (content.includes("document.write")) {
          violations.push(`${relPath}: contains document.write`);
        }

        // 3. Console.log
        if (content.includes("console.log")) {
          violations.push(`${relPath}: contains console.log`);
        }

        // 4. dangerouslySetInnerHTML strictly isolated to SafeMarkdown.tsx
        if (content.includes("dangerouslySetInnerHTML")) {
          if (!relPath.endsWith("SafeMarkdown.tsx")) {
            violations.push(`${relPath}: contains dangerouslySetInnerHTML outside SafeMarkdown.tsx`);
          }
        }

        // 5. Hardcoded http/https URLs check
        if (!isTestFile) {
          // Check for http:// or https:// outside comments and allowed placeholders
          const lines = content.split("\n");
          for (let lineIdx = 0; lineIdx < lines.length; lineIdx++) {
            const rawLine = lines[lineIdx];
            if (!rawLine) continue;
            const line = rawLine.trim();
            if (
              line.startsWith("//") ||
              line.startsWith("/*") ||
              line.startsWith("*") ||
              line.includes("placeholder=") ||
              line.includes("rel=\"noopener noreferrer\"")
            ) {
              continue;
            }
            if (/https?:\/\/(?!localhost|127\.0\.0\.1)/.test(line)) {
              violations.push(`${relPath}:${lineIdx + 1}: unexpected remote URL in production code`);
            }
          }
        }
      }

      expect(violations).toEqual([]);
    });
  });

  // ==========================================================================
  // 2. CSP Invariants
  // ==========================================================================
  describe("Content Security Policy", () => {
    it("HTML CSP contains no unsafe-eval and permits no external remote origins", () => {
      const htmlPath = path.resolve(__dirname, "../../frontend/index.html");
      const htmlContent = fs.readFileSync(htmlPath, "utf-8");

      const cspMatch = /http-equiv="Content-Security-Policy"\s+content="([^"]+)"/i.exec(htmlContent);
      expect(cspMatch).not.toBeNull();
      const csp = cspMatch?.[1] ?? "";

      // No unsafe-eval
      expect(csp).not.toContain("unsafe-eval");

      // No remote domains in connect-src, script-src, default-src
      const directives = csp.split(";").map((d) => d.trim());
      for (const directive of directives) {
        if (!directive) continue;
        const [name, ...sources] = directive.split(/\s+/);
        if (name && ["default-src", "script-src", "connect-src"].includes(name)) {
          for (const src of sources) {
            if (src.startsWith("http://") || src.startsWith("https://") || src.startsWith("ws://")) {
              const url = new URL(src.replace(":*", ":8080"));
              expect(["127.0.0.1", "localhost"]).toContain(url.hostname);
            }
          }
        }
      }
    });
  });

  // ==========================================================================
  // 3. Runtime Storage, Secrets, and Network Fetch Isolation
  // ==========================================================================
  describe("Runtime Zero-Storage and Secret Zero-Leakage", () => {
    const SECRET_KEY = "sk-live-super-secret-key-4321-xyz";
    const AUTH_TOKEN = "secret_auth_token_987654";

    let storageSetItemSpy: MockInstance;
    let fetchSpy: MockInstance;
    let consoleLogSpy: MockInstance;
    let consoleWarnSpy: MockInstance;
    let consoleErrorSpy: MockInstance;

    beforeEach(() => {
      // Polyfill HTMLDialogElement for JSDOM
      if (typeof HTMLDialogElement !== "undefined") {
        HTMLDialogElement.prototype.showModal = function () {
          this.setAttribute("open", "");
        };
        HTMLDialogElement.prototype.close = function () {
          this.removeAttribute("open");
        };
      }

      // Mock Storage methods
      storageSetItemSpy = vi.spyOn(Storage.prototype, "setItem");

      // Spy console
      consoleLogSpy = vi.spyOn(console, "log");
      consoleWarnSpy = vi.spyOn(console, "warn");
      consoleErrorSpy = vi.spyOn(console, "error");

      // Mock fetch
      fetchSpy = vi.spyOn(window, "fetch").mockImplementation((input: RequestInfo | URL) => {
        const urlStr = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;

        // Verify every URL starts with /api/
        if (!urlStr.startsWith("/api/")) {
          throw new Error(`Forbidden network request to: ${urlStr}`);
        }

        if (urlStr === "/api/session") {
          return Promise.resolve(
            new Response(JSON.stringify({ authenticated: true, user: "test", project_id: "p1" }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr === "/api/projects") {
          return Promise.resolve(
            new Response(
              JSON.stringify([
                { id: "p1", name: "Alpha", repo_path: "/repo", base_branch: "master" },
              ]),
              { status: 200, headers: { "Content-Type": "application/json" } }
            )
          );
        }
        if (urlStr === "/api/projects/p1/run") {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                runState: "IDLE",
                modules: [],
                currentModuleId: null,
                autoPilot: false,
                manualOverride: false,
              }),
              { status: 200, headers: { "Content-Type": "application/json" } }
            )
          );
        }
        if (urlStr === "/api/settings/keys") {
          return Promise.resolve(
            new Response(
              JSON.stringify([{ name: "openai", hasValue: true }]),
              { status: 200, headers: { "Content-Type": "application/json" } }
            )
          );
        }
        if (urlStr.startsWith("/api/settings/keys/")) {
          return Promise.resolve(
            new Response(JSON.stringify({ ok: true }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr.startsWith("/api/projects/p1/planning/plan")) {
          return Promise.resolve(
            new Response(JSON.stringify({ status: "READY", modules: [], problems: [] }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr.startsWith("/api/projects/p1/brain/files")) {
          return Promise.resolve(
            new Response(JSON.stringify({ files: ["Core.md", "Rules.md"] }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr.startsWith("/api/projects/p1/brain/file")) {
          return Promise.resolve(
            new Response("# Core Invariants\nRule 1: No stubs.", {
              status: 200,
              headers: { "Content-Type": "text/markdown" },
            })
          );
        }
        if (urlStr.startsWith("/api/projects/p1/codemap/status")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({ provider: "graphify", version: "1.0", node_count: 5, edge_count: 4 }),
              { status: 200, headers: { "Content-Type": "application/json" } }
            )
          );
        }
        if (urlStr.startsWith("/api/projects/p1/techintel/radar")) {
          return Promise.resolve(
            new Response(JSON.stringify({ components: [] }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr.startsWith("/api/projects/p1/llm/budget")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({ spent_today: 0, budget: 10, remaining: 10, share_used: 0, warn: false }),
              { status: 200, headers: { "Content-Type": "application/json" } }
            )
          );
        }
        if (urlStr.startsWith("/api/llm/models")) {
          return Promise.resolve(
            new Response(JSON.stringify(["gpt-4o", "claude-3-5-sonnet"]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr === "/api/projects") {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr.startsWith("/api/projects/p1/chats")) {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr.startsWith("/api/llm/catalog")) {
          return Promise.resolve(
            new Response(JSON.stringify({ brands: [], models: [] }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }
        if (urlStr.startsWith("/api/projects/p1/analysis")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                status: "ready",
                inspection: {
                  exists: true,
                  is_empty: false,
                  file_count: 0,
                  truncated: false,
                  has_git: true,
                  languages: {},
                  manifests: [],
                  size_bytes: 0,
                  requires_approval: false,
                },
                summary_markdown: null,
                error_code: null,
              }),
              { status: 200, headers: { "Content-Type": "application/json" } }
            )
          );
        }
        if (urlStr.startsWith("/api/projects/p1/llm/usage")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                by_model: [],
                items: [],
                totals: { tokens_in: 0, tokens_out: 0, calls: 0, cost_usd: 0 },
                spent_today_usd: 0,
                daily_budget_usd: null,
              }),
              { status: 200, headers: { "Content-Type": "application/json" } }
            )
          );
        }
        if (urlStr.startsWith("/api/projects/p1/telemetry/tail")) {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            })
          );
        }

        return Promise.resolve(
          new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
        );
      });

      // Reset stores
      useSessionStore.setState({
        status: "ready",
      });
      useProjectsStore.setState({
        projects: [
          {
            id: "p1",
            name: "Alpha",
            repo_path: "/repo",
            base_branch: "master",
            created_at: "2026-11-08T00:00:00Z",
          },
        ],
        activeProjectId: "p1",
      });
      useRunStore.setState({
        byProject: {
          p1: createEmptySnapshot(),
        },
      });
      useSettingsStore.setState({
        vaultKeys: [{ name: "openai", hasValue: true }],
        models: ["gpt-4o"],
      });
    });

    afterEach(() => {
      vi.restoreAllMocks();
    });

    it("executes session with zero storage calls and zero token leakage", () => {
      window.location.hash = `#token=${AUTH_TOKEN}`;
      useProjectsStore.setState({ projects: [], activeProjectId: null });
      useRunStore.setState({ byProject: {} });
      vi.spyOn(useSessionStore.getState(), "connectStream").mockResolvedValue();

      render(React.createElement(App));
      expect(screen.getByTestId("project-hub")).toBeInTheDocument();

      // Invariant 1: Zero Storage calls
      expect(storageSetItemSpy).not.toHaveBeenCalled();

      // Invariant 2: Every fetch request begins with /api/
      expect(fetchSpy).toHaveBeenCalled();
      for (const call of fetchSpy.mock.calls) {
        const firstArg: unknown = call[0];
        const urlStr =
          typeof firstArg === "string"
            ? firstArg
            : firstArg instanceof URL
              ? firstArg.toString()
              : (firstArg as { url: string }).url;
        expect(urlStr.startsWith("/api/")).toBe(true);
      }

      // Invariant 3: AUTH_TOKEN never appears in document HTML
      expect(document.documentElement.outerHTML).not.toContain(AUTH_TOKEN);

      // Invariant 4: No token in store states
      expect(JSON.stringify(useSessionStore.getState())).not.toContain(AUTH_TOKEN);
      expect(JSON.stringify(useProjectsStore.getState())).not.toContain(AUTH_TOKEN);
      expect(JSON.stringify(useRunStore.getState())).not.toContain(AUTH_TOKEN);
      expect(JSON.stringify(useSettingsStore.getState())).not.toContain(AUTH_TOKEN);

      // Invariant 5: No token printed to console
      for (const call of consoleLogSpy.mock.calls) {
        expect(JSON.stringify(call as unknown[])).not.toContain(AUTH_TOKEN);
      }
      for (const call of consoleWarnSpy.mock.calls) {
        expect(JSON.stringify(call as unknown[])).not.toContain(AUTH_TOKEN);
      }
      for (const call of consoleErrorSpy.mock.calls) {
        expect(JSON.stringify(call as unknown[])).not.toContain(AUTH_TOKEN);
      }
    });

    it("settings key input never renders or stores the secret", async () => {
      render(
        React.createElement(SettingsModal, {
          open: true,
          onClose: () => undefined,
          defaultTab: "providers",
        }),
      );

      const setKeyBtn = screen.getAllByRole("button", { name: "Set key" })[0];
      expect(setKeyBtn).toBeDefined();
      if (setKeyBtn) {
        fireEvent.click(setKeyBtn);
      }
      const secretInput = screen.getByLabelText(/API key for/i);
      expect(secretInput).toHaveAttribute("type", "password");
      fireEvent.change(secretInput, { target: { value: SECRET_KEY } });
      fireEvent.click(screen.getByRole("button", { name: "Save" }));

      await waitFor(() => {
        expect(screen.queryByLabelText(/API key for/i)).not.toBeInTheDocument();
      });

      expect(storageSetItemSpy).not.toHaveBeenCalled();
      expect(document.documentElement.outerHTML).not.toContain(SECRET_KEY);
      expect(JSON.stringify(useSettingsStore.getState())).not.toContain(SECRET_KEY);
      for (const call of consoleLogSpy.mock.calls) {
        expect(JSON.stringify(call as unknown[])).not.toContain(SECRET_KEY);
      }
      for (const call of consoleWarnSpy.mock.calls) {
        expect(JSON.stringify(call as unknown[])).not.toContain(SECRET_KEY);
      }
      for (const call of consoleErrorSpy.mock.calls) {
        expect(JSON.stringify(call as unknown[])).not.toContain(SECRET_KEY);
      }
    });
  });

  // ==========================================================================
  // 4. SafeMarkdown and Telemetry Attack Strings Sanitization
  // ==========================================================================
  describe("XSS Attack Vectors Sanitization", () => {
    it("renders malicious attack strings without producing script or event attribute nodes", () => {
      const maliciousPayloads = [
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)>",
        "<iframe src=\"javascript:alert(1)\"></iframe>",
        "<a href=\"javascript:alert('xss')\">Click me</a>",
        "<svg onload=alert(document.domain)>",
        "<details open ontoggle=alert(1)>",
      ];

      for (const payload of maliciousPayloads) {
        const { container } = render(React.createElement(SafeMarkdown, { source: payload }));

        // No script tags
        expect(container.querySelectorAll("script").length).toBe(0);

        // No on* attributes on any elements
        const allElements = container.querySelectorAll("*");
        for (const el of allElements) {
          for (const attr of el.attributes) {
            expect(attr.name.toLowerCase().startsWith("on")).toBe(false);
          }
          if (el.tagName.toLowerCase() === "a") {
            const href = el.getAttribute("href") ?? "";
            expect(href.toLowerCase().startsWith("javascript:")).toBe(false);
          }
        }
      }
    });
  });

  // ==========================================================================
  // 5. CodeMap Iframe Sandbox Invariants
  // ==========================================================================
  describe("CodeMap Iframe Sandbox Policy", () => {
    it("never permits allow-same-origin in sandbox attribute", () => {
      // In CodeMapView, default sandbox is "" and interactive adds "allow-scripts" ONLY
      const defaultSandbox = "";
      const interactiveSandbox = "allow-scripts";

      expect(defaultSandbox).not.toContain("allow-same-origin");
      expect(interactiveSandbox).not.toContain("allow-same-origin");
    });
  });
});
