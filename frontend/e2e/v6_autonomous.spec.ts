import { expect, test } from "@playwright/test";

import { setupMockBackend } from "./mockBackend";

const VIEWPORTS = [
  { name: "desktop-1280", width: 1280, height: 800 },
  { name: "desktop-1920", width: 1920, height: 1080 },
] as const;

for (const vp of VIEWPORTS) {
  test(`V6 zero-friction CLI+Model profile selector and Auto-Build trigger (${vp.name})`, async ({
    page,
  }) => {
    const consoleErrors: string[] = [];
    page.on("pageerror", (err) => {
      consoleErrors.push(err.message);
    });
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        consoleErrors.push(msg.text());
      }
    });

    await page.setViewportSize({ width: vp.width, height: vp.height });
    await setupMockBackend(page);
    await page.route("**/api/projects/*/chats", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([
          {
            id: "chat-v6-1",
            title: "V6 Workspace Chat",
            provider: "antigravity_cli",
            model: "gemini-4-neon-high",
            created_at: "2026-11-21T20:00:00Z",
            updated_at: "2026-11-21T20:00:00Z",
          },
        ]),
      });
    });
    await page.route("**/api/projects/*/chats/*/messages*", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([]),
      });
    });
    await page.goto("/#token=e2e-token-1234567890abcdef1234567890");

    // Wait for composer to mount
    const cliSelect = page.getByTestId("composer-cli-tool-select");
    await expect(cliSelect).toBeVisible({ timeout: 15_000 });

    // Switching CLI tool triggers unified profile sync without errors
    const profileReq = page.waitForRequest(
      (req) => req.url().includes("/profile") && req.method() === "PUT",
    );
    await cliSelect.selectOption("claude_code");
    const req = await profileReq;
    expect(req.postDataJSON()).toMatchObject({ tool_id: "claude_code" });

    // Auto-Build trigger enables when spec is entered and starts autonomous build strip
    const textarea = page.locator("textarea").first();
    await textarea.fill("Build a deterministic local markdown lint CLI with strict unit tests.");
    const autoBuildBtn = page.getByTestId("composer-autobuild-trigger");
    await expect(autoBuildBtn).toBeEnabled();
    await autoBuildBtn.click();

    const strip = page.getByTestId("autobuild-progress-strip");
    await expect(strip).toBeVisible({ timeout: 10_000 });
    await expect(strip).toContainText("Auto-Build: building");
    await expect(strip).toContainText("0/3 modules");

    expect(consoleErrors).toEqual([]);
  });
}
