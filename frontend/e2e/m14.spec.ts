/**
 * M14 end-to-end proof: project hub, brownfield approval, chats, per-project models,
 * layout geometry, and zero-network/zero-console-error invariants.
 */

import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";
import { setupMockBackend } from "./mockBackend";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCREENS_DIR = path.resolve(__dirname, "../../docs/screens");

interface Project {
  id: string;
  name: string;
  repo_path: string;
  base_branch: string;
  created_at: string;
  onboarding_status: "ready" | "pending_approval" | "analyzing" | "failed";
  is_existing_codebase: boolean;
}

interface ChatSession {
  id: string;
  title: string;
  provider: string | null;
  model: string | null;
  created_at: string;
  updated_at: string;
}

interface ChatMessage {
  id: string;
  role: "user" | "assistant" | "system";
  content: string;
  provider: string | null;
  model: string | null;
  used_fallback: boolean;
  tokens_in: number;
  tokens_out: number;
  created_at: string;
}

interface AnalysisState {
  status: "pending_approval" | "analyzing" | "ready" | "failed";
  inspection: Record<string, unknown>;
  summary_markdown: string | null;
  error_code: string | null;
}

const BRANDS = [
  "anthropic",
  "openai",
  "gemini",
  "deepseek",
  "xai",
  "mistral",
  "qwen",
  "groq",
  "openrouter",
  "ollama",
] as const;

function asText(value: unknown, fallback = ""): string {
  return typeof value === "string" && value.length > 0 ? value : fallback;
}

function inspection(existing: boolean): Record<string, unknown> {
  return {
    exists: true,
    is_empty: !existing,
    file_count: existing ? 15 : 0,
    truncated: false,
    has_git: false,
    languages: existing ? { Python: 12, TypeScript: 3 } : {},
    manifests: existing ? ["pyproject.toml"] : [],
    size_bytes: existing ? 4096 : 0,
    requires_approval: existing,
  };
}

function catalog(status: string = "ok"): Record<string, unknown> {
  return {
    brands: BRANDS.map((id) => ({
      id,
      label: id.toUpperCase(),
      keyless: id === "ollama",
      local: id === "ollama",
      key_set: id !== "ollama",
      models: 2,
      status,
      fetched_at: "2026-11-10T10:00:00.000Z",
    })),
    models: BRANDS.flatMap((provider) => [
      {
        id: `${provider}-large`,
        provider,
        context_window: 128000,
        input_price_per_mtok: 3,
        output_price_per_mtok: 15,
        tags: ["coding"],
      },
      {
        id: `${provider}-mini`,
        provider,
        context_window: 32000,
        input_price_per_mtok: 0.5,
        output_price_per_mtok: 1.5,
        tags: ["cheap"],
      },
    ]),
  };
}

function usage(pid: string): Record<string, unknown> {
  const row = {
    provider: "openai",
    model: "openai-large",
    tokens_in: pid === "p1" ? 120 : 20,
    tokens_out: 30,
    calls: 4,
    cost_usd: 0.12,
    last_used_at: null,
  };
  return {
    by_model: [row],
    items: [row],
    totals: { tokens_in: row.tokens_in, tokens_out: 30, calls: 4, cost_usd: 0.12 },
    spent_today_usd: 0.12,
    daily_budget_usd: 5,
  };
}

interface M14Options {
  projects?: Project[];
  chats?: Record<string, ChatSession[]>;
  messages?: Record<string, ChatMessage[]>;
  analysis?: Record<string, AnalysisState>;
  routes?: Record<string, Record<string, unknown>>;
  fallbackReply?: boolean;
  startInFocus?: boolean;
}

interface M14Harness {
  state: {
    projects: Project[];
    chats: Record<string, ChatSession[]>;
    messages: Record<string, ChatMessage[]>;
    analysis: Record<string, AnalysisState>;
    putRoutesCalls: Array<{ pid: string; body: unknown }>;
    refreshCalls: number;
  };
  errors: string[];
}

function session(id: string, title: string): ChatSession {
  return {
    id,
    title,
    provider: null,
    model: null,
    created_at: "2026-11-10T00:00:00.000Z",
    updated_at: "2026-11-10T00:00:00.000Z",
  };
}

function message(
  id: string,
  role: ChatMessage["role"],
  content: string,
  usedFallback = false,
): ChatMessage {
  return {
    id,
    role,
    content,
    provider: role === "assistant" ? "anthropic" : null,
    model: role === "assistant" ? "claude-sonnet-4-5" : null,
    used_fallback: usedFallback,
    tokens_in: 10,
    tokens_out: 5,
    created_at: "2026-11-10T12:00:00.000Z",
  };
}

async function setupM14(page: Page, options: M14Options = {}): Promise<M14Harness> {
  if (!options.startInFocus) {
    await page.addInitScript(() => {
      window.history.replaceState(null, "", `/?ui=pro${window.location.hash}`);
    });
  }
  const base = await setupMockBackend(page, { projectId: "" });
  let chatCounter = 10;
  const state: M14Harness["state"] = {
    projects: options.projects ?? [],
    chats: options.chats ?? {},
    messages: options.messages ?? {},
    analysis: options.analysis ?? {},
    putRoutesCalls: [],
    refreshCalls: 0,
  };
  const routes = options.routes ?? {
    p1: {
      default: {
        provider: "anthropic",
        model: "anthropic-large",
        fallback_provider: "groq",
        fallback_model: "groq-large",
      },
    },
    p2: {
      default: { provider: "openai", model: "openai-mini" },
    },
  };
  const analysisPolls: Record<string, number> = {};

  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const pathname = url.pathname;
    const method = request.method();

    if (
      pathname === "/api/workers/catalog" ||
      pathname === "/api/workers/custom-clis" ||
      pathname === "/api/llm/execution-mode" ||
      /^\/api\/projects\/[^/]+\/execution-mode(\/preflight)?$/.test(pathname) ||
      /^\/api\/workers\/[^/]+\/verify$/.test(pathname) ||
      /^\/api\/projects\/[^/]+\/workers\/config$/.test(pathname) ||
      pathname === "/api/logs/ui" ||
      pathname === "/api/logs/flight" ||
      pathname === "/api/logs/flight/report"
    ) {
      return route.fallback();
    }

    const json = async (body: unknown, status = 200): Promise<void> => {
      await route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(body),
      });
    };
    const body = (): Record<string, unknown> => {
      try {
        return (request.postDataJSON() as Record<string, unknown>) ?? {};
      } catch {
        return {};
      }
    };

    if (pathname === "/api/workers/probe" && method === "GET") {
      return json({
        claude: { ok: true, detail: "Detected on PATH", version: "1.0.24" },
        opencode: { ok: false, detail: "Not found on PATH" },
      });
    }

    if (pathname === "/api/workers/priority" && method === "GET") {
      return json({ priority: ["claude", "codex", "opencode"] });
    }

    if (pathname === "/api/workers/priority" && method === "PUT") {
      return json({ ok: true });
    }

    if (pathname === "/api/projects" && method === "GET") {
      return json(state.projects);
    }

    if (pathname === "/api/projects" && method === "POST") {
      const payload = body();
      const id = state.projects.length === 0 ? "p1" : `p${state.projects.length + 1}`;
      const existing = asText(payload.repo_path).toLowerCase().includes("existing");
      const project: Project = {
        id,
        name: asText(payload.name, "Project"),
        repo_path: asText(payload.repo_path, "C:/work/project"),
        base_branch: asText(payload.base_branch, "main"),
        created_at: "2026-11-10T00:00:00.000Z",
        onboarding_status: existing ? "pending_approval" : "ready",
        is_existing_codebase: existing,
      };
      state.projects.push(project);
      if (existing) {
        state.analysis[id] = {
          status: "pending_approval",
          inspection: inspection(true),
          summary_markdown: null,
          error_code: null,
        };
      }
      return json(project);
    }

    const workspace = pathname.match(/^\/api\/workspace\/([a-z-]+)$/);
    if (workspace?.[1] === "inspect" && method === "POST") {
      const target = asText(body().path);
      return json(inspection(target.toLowerCase().includes("existing")));
    }
    if (workspace?.[1] === "pick-folder") {
      return json({ cancelled: false, path: "C:/work/new-empty" });
    }
    if (workspace?.[1] === "roots") {
      const target = asText(body().path);
      return json({ added: target, roots: [target] });
    }

    const projectPath = pathname.match(/^\/api\/projects\/([^/]+)(\/.*)?$/);
    if (projectPath) {
      const pid = projectPath[1] ?? "";
      const rest = projectPath[2] ?? "";

      if (rest === "/state" && method === "GET") {
        return json({
          run_state: "IDLE",
          run_version: 1,
          current_module_id: null,
          auto_pilot: false,
          pause: null,
          last_event_seq: 0,
          modules: [],
        });
      }

      if (rest === "/analysis" && method === "GET") {
        let current = state.analysis[pid];
        if (!current) {
          current = {
            status: "pending_approval",
            inspection: inspection(true),
            summary_markdown: null,
            error_code: null,
          };
          state.analysis[pid] = current;
        }
        if (current.status === "analyzing") {
          analysisPolls[pid] = (analysisPolls[pid] ?? 0) + 1;
          if ((analysisPolls[pid] ?? 0) >= 2) {
            state.analysis[pid] = {
              ...current,
              status: "ready",
              summary_markdown: "# Project Analysis\n\n- languages: Python\n- manifests: pyproject.toml",
            };
          }
        }
        return json(state.analysis[pid]);
      }

      if (rest === "/analysis/approve" && method === "POST") {
        state.analysis[pid] = {
          status: "analyzing",
          inspection: inspection(true),
          summary_markdown: null,
          error_code: null,
        };
        analysisPolls[pid] = 0;
        const project = state.projects.find((item) => item.id === pid);
        if (project) {
          project.onboarding_status = "analyzing";
        }
        return json({ status: "analyzing" });
      }

      if (rest === "/chats" && method === "GET") {
        if (!state.chats[pid] || state.chats[pid].length === 0) {
          state.chats[pid] = [session(`chat-${pid}-1`, "Chat 1")];
        }
        return json(state.chats[pid]);
      }

      if (rest === "/chats" && method === "POST") {
        chatCounter += 1;
        const created = session(
          `chat-${pid}-${chatCounter}`,
          asText(body().title, "New chat"),
        );
        state.chats[pid] = [...(state.chats[pid] ?? []), created];
        return json(created);
      }

      const chatMatch = rest.match(/^\/chats\/([^/]+)(\/messages)?$/);
      if (chatMatch) {
        const chatId = chatMatch[1] ?? "";
        const isMessages = chatMatch[2] === "/messages";

        if (method === "PATCH" && !isMessages) {
          const sessions = state.chats[pid] ?? [];
          const found = sessions.find((item) => item.id === chatId);
          if (found) {
            found.title = asText(body().title, found.title);
          }
          return json(found ?? session(chatId, "Chat"));
        }

        if (method === "DELETE" && !isMessages) {
          state.chats[pid] = (state.chats[pid] ?? []).filter((item) => item.id !== chatId);
          return json({ deleted: true });
        }

        if (isMessages && method === "GET") {
          return json(state.messages[chatId] ?? []);
        }

        if (isMessages && method === "POST") {
          const content = asText(body().content);
          const user = message(`u-${Date.now()}`, "user", content);
          const assistant = message(
            `a-${Date.now()}`,
            "assistant",
            `Assistant reply: ${content}`,
            options.fallbackReply ?? false,
          );
          state.messages[chatId] = [
            ...(state.messages[chatId] ?? []),
            user,
            assistant,
          ];
          return json({
            user_message: user,
            assistant_message: assistant,
            system_message: null,
          });
        }
      }

      if (rest === "/llm/routes" && method === "GET") {
        return json(routes[pid] ?? {});
      }

      if (rest === "/llm/routes" && method === "PUT") {
        const payload = body() as { routes?: Record<string, unknown> };
        state.putRoutesCalls.push({ pid, body: payload });
        routes[pid] = payload.routes ?? {};
        return json({ ok: true });
      }

      if (rest === "/llm/usage" && method === "GET") {
        return json(usage(pid));
      }
    }

    if (pathname === "/api/llm/catalog" && method === "GET") {
      return json(catalog(state.refreshCalls > 0 ? "ok" : "cached"));
    }

    if (pathname === "/api/llm/models/refresh" && method === "POST") {
      state.refreshCalls += 1;
      return json({ ok: true });
    }

    await route.fallback();
  });

  return { state, errors: base.errors };
}

function expectNoOverlap(
  first: { x: number; y: number; width: number; height: number },
  second: { x: number; y: number; width: number; height: number },
  label: string,
): void {
  const overlaps =
    first.x < second.x + second.width &&
    second.x < first.x + first.width &&
    first.y < second.y + second.height &&
    second.y < first.y + first.height;
  expect(overlaps, `${label} overlaps another workbench region`).toBe(false);
}

test.describe("M14 project-first experience", () => {
  test("(a) hub -> empty project -> chat -> answer", async ({ page }) => {
    const harness = await setupM14(page);
    await page.goto("/#token=bootstrap_token_123");

    await expect(page.getByTestId("project-hub")).toBeVisible();
    await page.getByTestId("project-hub").getByLabel("Project name").fill("Fresh App");
    await page.getByLabel("Folder").fill("C:/work/new-empty");
    await expect(page.getByTestId("inspection-summary")).toContainText(
      "Empty folder",
      { timeout: 5000 },
    );
    await page.screenshot({ path: path.join(SCREENS_DIR, "m14-project-hub.png") });

    await page.getByRole("button", { name: "Create project" }).click();
    await expect(page.getByTestId("chat-workspace")).toBeVisible({ timeout: 10000 });

    await page.getByLabel("Message").fill("hello gladron");
    await page.getByLabel("Message").press("Enter");
    await expect(page.getByText("Assistant reply: hello gladron")).toBeVisible({
      timeout: 10000,
    });
    await page.screenshot({ path: path.join(SCREENS_DIR, "m14-chat-answer.png") });

    expect(harness.errors).toEqual([]);
  });

  test("(b) existing folder -> approval -> analyzing -> ready", async ({ page }) => {
    const harness = await setupM14(page);
    await page.goto("/#token=bootstrap_token_123");

    await page.getByTestId("project-hub").getByLabel("Project name").fill("Legacy App");
    await page.getByLabel("Folder").fill("C:/work/existing-app");
    await expect(page.getByTestId("inspection-summary")).toContainText(
      "Existing code base",
      { timeout: 5000 },
    );
    await page.getByRole("button", { name: "Create project" }).click();

    await expect(page.getByTestId("analysis-approval")).toBeVisible({ timeout: 10000 });
    await page.screenshot({ path: path.join(SCREENS_DIR, "m14-approval.png") });
    await page.getByLabel("Initialize git repository").check();
    await page.getByLabel("Create initial commit").check();
    await page.getByTestId("approve-analysis").click();

    await expect(page.getByTestId("analysis-progress")).toBeVisible();
    await expect(page.getByTestId("analysis-summary")).toContainText(
      "Project Analysis",
      { timeout: 10000 },
    );
    await page.screenshot({ path: path.join(SCREENS_DIR, "m14-analysis-ready.png") });

    expect(harness.errors).toEqual([]);
  });

  test("(c) two chats in one project and one in another stay isolated", async ({ page }) => {
    const projects: Project[] = [
      {
        id: "p1",
        name: "Alpha Project",
        repo_path: "C:/work/alpha",
        base_branch: "main",
        created_at: "2026-11-10T00:00:00.000Z",
        onboarding_status: "ready",
        is_existing_codebase: false,
      },
      {
        id: "p2",
        name: "Beta Project",
        repo_path: "C:/work/beta",
        base_branch: "main",
        created_at: "2026-11-10T00:00:00.000Z",
        onboarding_status: "ready",
        is_existing_codebase: false,
      },
    ];
    const harness = await setupM14(page, {
      projects,
      chats: {
        p1: [session("a1", "Alpha chat"), session("a2", "Alpha second")],
        p2: [session("b1", "Beta chat")],
      },
      messages: {
        a1: [message("m-a1", "user", "alpha one message")],
        a2: [message("m-a2", "user", "alpha two message")],
        b1: [message("m-b1", "user", "beta only message")],
      },
    });
    await page.goto("/#token=bootstrap_token_123");

    await expect(page.getByRole("tab", { name: "Alpha chat" })).toBeVisible({
      timeout: 10000,
    });
    await page.getByRole("tab", { name: "Alpha second" }).click();
    await expect(page.getByText("alpha two message")).toBeVisible();

    await page.getByRole("button", { name: "Beta Project" }).click();
    await expect(page.getByRole("tab", { name: "Beta chat" })).toBeVisible({
      timeout: 10000,
    });
    await expect(page.getByText("beta only message")).toBeVisible();
    await expect(page.getByText("alpha two message")).not.toBeVisible();
    await page.screenshot({ path: path.join(SCREENS_DIR, "m14-chat-isolation.png") });

    expect(harness.errors).toEqual([]);
  });

  test("(d) project models: 10 brands, usage, sync, and per-project routes", async ({
    page,
  }) => {
    const projects: Project[] = [
      {
        id: "p1",
        name: "Alpha Project",
        repo_path: "C:/work/alpha",
        base_branch: "main",
        created_at: "2026-11-10T00:00:00.000Z",
        onboarding_status: "ready",
        is_existing_codebase: false,
      },
      {
        id: "p2",
        name: "Beta Project",
        repo_path: "C:/work/beta",
        base_branch: "main",
        created_at: "2026-11-10T00:00:00.000Z",
        onboarding_status: "ready",
        is_existing_codebase: false,
      },
    ];
    const harness = await setupM14(page, { projects });
    await page.goto("/#token=bootstrap_token_123");

    await expect(page.getByTestId("chat-workspace")).toBeVisible({ timeout: 10000 });
    await page.getByRole("button", { name: "Settings" }).click();
    await page.getByTestId("settings-nav-models").click();

    await expect(page.getByTestId("models-panel")).toBeVisible();
    await expect(page.getByLabel("Project scope")).toHaveValue("p1");
    expect(await page.locator('[data-testid^="brand-row-"]').count()).toBe(10);

    await page.getByTestId("brand-row-openai").click();
    await expect(page.getByTestId("model-row-openai-large")).toBeVisible();
    await expect(page.getByTestId("model-usage-openai-large")).toContainText(
      "120 in",
      { timeout: 5000 },
    );

    await page.getByRole("button", { name: "Sync models" }).click();
    await expect
      .poll(() => harness.state.refreshCalls, { timeout: 5000 })
      .toBeGreaterThan(0);

    await page.getByLabel("Default primary brand").selectOption("openai");
    await page.getByLabel("Default fallback brand").selectOption("gemini");
    await page.waitForTimeout(600);

    const saved = harness.state.putRoutesCalls.at(-1);
    expect(saved?.pid).toBe("p1");
    expect(JSON.stringify(saved?.body)).toContain('"fallback_provider":"gemini"');
    expect(harness.state.putRoutesCalls.some((call) => call.pid === "p2")).toBe(false);
    await page.screenshot({ path: path.join(SCREENS_DIR, "m14-models.png") });

    expect(harness.errors).toEqual([]);
  });

  test("(e) quota fallback badge and no model select in the top bar", async ({
    page,
  }) => {
    const projects: Project[] = [
      {
        id: "p1",
        name: "Alpha Project",
        repo_path: "C:/work/alpha",
        base_branch: "main",
        created_at: "2026-11-10T00:00:00.000Z",
        onboarding_status: "ready",
        is_existing_codebase: false,
      },
    ];
    const harness = await setupM14(page, {
      projects,
      chats: { p1: [session("a1", "Alpha chat")] },
      messages: {
        a1: [message("m-fallback", "assistant", "fallback answer", true)],
      },
    });
    await page.goto("/#token=bootstrap_token_123");

    await expect(page.getByText("Quota fallback")).toBeVisible({ timeout: 10000 });
    await expect(page.getByTestId("model-pill")).toBeVisible();
    expect(await page.getByTestId("layout-topbar").locator("select").count()).toBe(0);
    await page.screenshot({ path: path.join(SCREENS_DIR, "m14-fallback.png") });

    expect(harness.errors).toEqual([]);
  });

  test("(g) workbench regions never overlap at 1024x640 and 1920x1080", async ({
    page,
  }) => {
    const projects: Project[] = [
      {
        id: "p1",
        name: "Alpha Project",
        repo_path: "C:/work/alpha",
        base_branch: "main",
        created_at: "2026-11-10T00:00:00.000Z",
        onboarding_status: "ready",
        is_existing_codebase: false,
      },
    ];
    const harness = await setupM14(page, {
      projects,
      chats: { p1: [session("a1", "Alpha chat")] },
      messages: { a1: [message("m1", "user", "layout check")] },
    });

    for (const viewport of [
      { width: 1024, height: 640, name: "1024" },
      { width: 1920, height: 1080, name: "1920" },
    ]) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto("/#token=bootstrap_token_123");
      await expect(page.getByTestId("layout-workbench")).toBeVisible({
        timeout: 10000,
      });

      const ids = [
        "layout-activity-bar",
        "layout-sidebar",
        "layout-topbar",
        "layout-content",
        "layout-panel",
        "layout-statusbar",
      ];
      const boxes: Record<string, { x: number; y: number; width: number; height: number }> =
        {};
      for (const id of ids) {
        const box = await page.getByTestId(id).boundingBox();
        expect(box, `${id} must have a bounding box`).not.toBeNull();
        if (box) {
          boxes[id] = box;
        }
      }

      for (let i = 0; i < ids.length; i += 1) {
        for (let j = i + 1; j < ids.length; j += 1) {
          const first = boxes[ids[i] as string];
          const second = boxes[ids[j] as string];
          if (first && second) {
            expectNoOverlap(first, second, `${ids[i]} vs ${ids[j]}`);
          }
        }
      }

      await page.screenshot({
        path: path.join(SCREENS_DIR, `m14-layout-${viewport.name}.png`),
        fullPage: false,
      });
    }

    expect(harness.errors).toEqual([]);
  });

  test("(h) Antigravity dark crimson theme, 1280x800 Emergency stop, centered Modal, CLI wizard & Flight Recorder", async ({
    page,
  }) => {
    const projects: Project[] = [
      {
        id: "p1",
        name: "Alpha Project",
        repo_path: "C:/work/alpha",
        base_branch: "main",
        created_at: "2026-11-10T00:00:00.000Z",
        onboarding_status: "ready",
        is_existing_codebase: false,
      },
    ];
    const harness = await setupM14(page, {
      projects,
      chats: { p1: [session("a1", "Alpha chat")] },
      messages: { a1: [message("m1", "assistant", "M15 verification ready")] },
      startInFocus: true,
    });

    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto("/#token=bootstrap_token_123");
    await expect(page.getByTestId("layout-workbench")).toBeVisible({ timeout: 10000 });
    await expect(page.getByTestId("focus-workspace")).toBeVisible({ timeout: 5000 });
    await page.getByTestId("ui-mode-toggle-pro").click();
    await expect(page.getByTestId("telemetry-tab-flight")).toBeVisible({ timeout: 5000 });

    const bgColor = await page.evaluate(() =>
      getComputedStyle(document.documentElement).getPropertyValue("--color-background").trim(),
    );
    expect(bgColor).toBe("#050507");

    const viewport = page.viewportSize();
    expect(viewport).not.toBeNull();
    if (!viewport) {
      throw new Error("Expected non-null viewport size");
    }

    const stopButton = page.getByRole("button", { name: "Emergency stop" });
    await expect(stopButton).toBeVisible();
    const stopBox = await stopButton.boundingBox();
    expect(stopBox).not.toBeNull();
    if (!stopBox) {
      throw new Error("Expected Emergency stop bounding box");
    }
    expect(stopBox.x).toBeGreaterThanOrEqual(0);
    expect(stopBox.x + stopBox.width).toBeLessThanOrEqual(viewport.width);

    await page.getByTestId("telemetry-tab-flight").click();
    await expect(page.getByTestId("flight-recorder-panel")).toBeVisible({ timeout: 5000 });
    await page.screenshot({
      path: path.join(SCREENS_DIR, "m15-flight-recorder.png"),
      fullPage: false,
    });

    await page.getByRole("button", { name: "Settings" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible({ timeout: 5000 });
    const modalBox = await dialog.boundingBox();
    expect(modalBox).not.toBeNull();
    if (!modalBox) {
      throw new Error("Expected Settings modal bounding box");
    }
    expect(Math.abs(modalBox.x + modalBox.width / 2 - viewport.width / 2)).toBeLessThan(80);

    await page.getByTestId("settings-nav-workers").click();
    await expect(page.getByTestId("execution-mode-section")).toBeVisible({ timeout: 5000 });
    await expect(page.getByTestId("cli-tool-wizard")).toBeVisible({ timeout: 5000 });
    await page.getByTestId("cli-tool-card-opencode").click();
    await expect(page.getByTestId("cli-setup-steps")).toBeVisible({ timeout: 5000 });
    expect(await page.locator('[data-testid^="cli-setup-step-"]').count()).toBe(5);
    await expect(page.getByTestId("cli-tool-model-select")).toBeVisible();
    await page.screenshot({
      path: path.join(SCREENS_DIR, "m15-workers-cli.png"),
      fullPage: false,
      animations: "disabled",
    });

    expect(harness.errors).toEqual([]);
  });
});
