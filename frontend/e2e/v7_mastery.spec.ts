import { expect, test } from "@playwright/test";

import { setupMockBackend } from "./mockBackend";

const VIEWPORTS = [
  { name: "desktop-1280", width: 1280, height: 800 },
  { name: "desktop-1920", width: 1920, height: 1080 },
] as const;

for (const vp of VIEWPORTS) {
  test(`V7 live TokenEconomicsBar and zero-friction workspace (${vp.name})`, async ({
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
            id: "chat-v7-1",
            title: "V7 Mastery Chat",
            provider: "antigravity_cli",
            model: "gemini-4-neon-high",
            created_at: "2026-11-22T00:00:00Z",
            updated_at: "2026-11-22T00:00:00Z",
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

    const econBar = page.getByTestId("token-economics-bar");
    await expect(econBar).toBeVisible({ timeout: 15_000 });
    await expect(econBar).toContainText("Verified Green: 80%");
    await expect(econBar).toContainText("2.8K tok");
    await expect(econBar).toContainText("Cache Hit: 84%");
    await expect(econBar).toContainText("Tier-0 Saves: 4");

    expect(consoleErrors).toEqual([]);
  });
}
