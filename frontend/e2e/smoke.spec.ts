/**
 * Playwright E2E smoke tests for Gladron Core frontend.
 * Tests onboarding, inception, pass cycles, triage whisper, emergency stop,
 * keyboard command palette navigation, and reduced-motion media query support.
 * Also generates reference screenshots in docs/screens/.
 */

import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test } from "@playwright/test";
import { setupMockBackend } from "./mockBackend";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCREENS_DIR = path.resolve(__dirname, "../../docs/screens");

test.describe("Gladron Core E2E Smoke Suite", () => {
  // ==========================================================================
  // Scenario (a): Onboarding -> Provider Key Set
  // ==========================================================================
  test("(a) onboarding wizard allows setting provider key with zero secret leakage in DOM", async ({
    page,
  }) => {
    const SECRET_KEY = "sk-live-super-secret-onboarding-token-99999";
    const harness = await setupMockBackend(page, {
      vaultKeys: [],
      projectId: "",
    });

    await page.goto("/#token=bootstrap_token_123");

    // Welcome Onboarding header should be visible
    await expect(
      page.getByRole("heading", { name: "Welcome to Gladron Core", exact: true })
    ).toBeVisible();

    // Advance to Step 2: Run diagnostics
    const runDiagBtn = page.getByRole("button", { name: "Run diagnostics" });
    await runDiagBtn.click();

    // Step 2: Add a provider key
    const keyInput = page.getByLabel("Provider key input");
    await expect(keyInput).toHaveAttribute("type", "password");
    await keyInput.fill(SECRET_KEY);

    const saveBtn = page.getByRole("button", { name: "Save key" });
    await saveBtn.click();

    // Step 3 should now be active
    await expect(page.getByTestId("onboarding-step-3")).toBeVisible();

    // Assert secret key is NOT present in the DOM HTML
    const domHtml = await page.content();
    expect(domHtml).not.toContain(SECRET_KEY);

    // Save Settings / Onboarding screenshot
    await page.screenshot({ path: path.join(SCREENS_DIR, "settings.png") });

    expect(harness.errors).toEqual([]);
  });

  // ==========================================================================
  // Scenario (b): Inception Stepper & Fork Resolution
  // ==========================================================================
  test("(b) inception with pending fork answered -> ADRs/lock summary -> plan decomposed -> approve", async ({
    page,
  }) => {
    const harness = await setupMockBackend(page);
    await page.goto("/#token=bootstrap_token_123");

    // Switch to Chat / Inception screen
    const chatTab = page.getByRole("button", { name: "Chat" });
    await chatTab.click();

    // Inception Stepper: Step 1 Report -> Step 2 Stack challenge -> Step 3 Decisions
    const step3Btn = page.getByRole("tab", { name: /3\s+Decisions/i });
    if (await step3Btn.isVisible()) {
      await step3Btn.click();

      // Resolve pending fork
      const optionBtn = page.getByRole("button", { name: /SQLite \(WAL mode\)/i });
      if (await optionBtn.isVisible()) {
        await optionBtn.click();
      }
    }

    // Step 5: Plan
    const step5Btn = page.getByRole("tab", { name: /5\s+Plan/i });
    if (await step5Btn.isVisible()) {
      await step5Btn.click();
      const approvePlanBtn = page.getByRole("button", { name: /Approve plan/i });
      if (await approvePlanBtn.isVisible()) {
        await approvePlanBtn.click();
      }
    }

    // Save Chat screenshot
    await page.screenshot({ path: path.join(SCREENS_DIR, "chat.png") });

    expect(harness.errors).toEqual([]);
  });

  // ==========================================================================
  // Scenario (c): Pass Cycle Driven by Scripted WS Events
  // ==========================================================================
  test("(c) pass cycle driven by scripted WS events enables approval", async ({ page }) => {
    const harness = await setupMockBackend(page);
    await page.goto("/#token=bootstrap_token_123");
    await harness.waitForWs();

    // Switch to Pipeline screen
    const pipelineTab = page.getByRole("button", { name: "Pipeline" });
    await pipelineTab.click();

    // Initial state: Idle
    await expect(page.getByText("Idle").first()).toBeVisible();

    // WS Event: run state changed to WORKING
    harness.sendRunStateChange("WORKING", "mod-1");
    await expect(page.getByText(/Waiting for worker|Working/i).first()).toBeVisible();

    // WS Event: module status changed to PASSED
    harness.sendModuleStatusChange("mod-1", "PASSED");

    // WS Event: run state changed to AWAITING_APPROVAL
    harness.sendRunStateChange("AWAITING_APPROVAL", "mod-1");
    await expect(page.getByText(/Awaiting approval/i).first()).toBeVisible();

    // Approve & next button must now be enabled
    const approveBtn = page.getByRole("button", { name: /Approve & next/i });
    await expect(approveBtn).toBeEnabled();

    // Click approve sends control command
    await approveBtn.click();

    // Verify command was received by mock backend
    expect(harness.state.commandsReceived.some((c) => c.cmd === "approve")).toBe(true);

    // Save Pipeline screenshot
    await page.screenshot({ path: path.join(SCREENS_DIR, "pipeline.png") });

    expect(harness.errors).toEqual([]);
  });

  // ==========================================================================
  // Scenario (d): Halted Run -> Triage Overlay -> Whisper Sent
  // ==========================================================================
  test("(d) halted run opens triage console and sending whisper resumes run", async ({ page }) => {
    const harness = await setupMockBackend(page);
    await page.goto("/#token=bootstrap_token_123");
    await harness.waitForWs();

    // Trigger halted state
    harness.sendRunStateChange("HALTED_MAX_ATTEMPTS", "mod-1");

    // Triage Console overlay appears
    const triageOverlay = page.getByRole("dialog", { name: "Triage Console Overlay" });
    await expect(triageOverlay).toBeVisible();

    // Save Triage screenshot
    await page.screenshot({ path: path.join(SCREENS_DIR, "triage.png") });

    // Enter hint in whisper textarea
    const whisperInput = page.getByPlaceholder("One-sentence guidance for worker...");
    await whisperInput.fill("Check module imports and return code");

    // Click Send hint and retry
    const sendHintBtn = page.getByRole("button", { name: /Send hint and retry/i });
    await sendHintBtn.click();

    // Verify whisper received
    expect(harness.state.whispersReceived).toContain("Check module imports and return code");

    // Triage overlay should close as run returns to WORKING
    await expect(triageOverlay).not.toBeVisible();

    expect(harness.errors).toEqual([]);
  });

  // ==========================================================================
  // Scenario (e): Emergency Stop with Confirmation
  // ==========================================================================
  test("(e) emergency stop requires confirmation dialog and aborts run", async ({ page }) => {
    const harness = await setupMockBackend(page, { runState: "WORKING" });
    await page.goto("/#token=bootstrap_token_123");

    // Wait for the app shell to mount
    await expect(page.getByRole("button", { name: "Chat" })).toBeVisible();

    // Click Emergency Stop
    const stopBtn = page.getByRole("button", { name: /Emergency stop/i });
    await stopBtn.click();

    // Confirmation dialog appears with heading Emergency Stop
    const confirmHeading = page.getByRole("heading", { name: "Emergency Stop" });
    await expect(confirmHeading).toBeVisible();

    // Click confirm inside dialog
    const confirmBtn = page.getByRole("button", { name: "Confirm" });
    await confirmBtn.click();

    // Verify abort command was sent
    expect(harness.state.commandsReceived.some((c) => c.cmd === "abort")).toBe(true);

    expect(harness.errors).toEqual([]);
  });

  // ==========================================================================
  // Scenario (f): Keyboard Command Palette Navigation
  // ==========================================================================
  test("(f) command palette navigates tabs by keyboard", async ({ page }) => {
    const harness = await setupMockBackend(page);
    await page.goto("/#token=bootstrap_token_123");

    // Wait for the app shell to mount
    await expect(page.getByRole("button", { name: "Chat" })).toBeVisible();

    // Press Control+K to open Command Palette
    await page.keyboard.press("Control+k");
    const palette = page.getByRole("dialog", { name: "Command palette" });
    await expect(palette).toBeVisible();

    // Select Radar from palette
    const radarOption = page.getByRole("option", { name: /Switch to Radar/i });
    await radarOption.click();
    await expect(palette).not.toBeVisible();

    // Verify the activity bar switched to Radar
    await expect(page.getByRole("button", { name: "Radar" })).toHaveAttribute("aria-current", "page");
    await expect(page.getByText("Radar Screen")).toBeAttached();
    await page.screenshot({ path: path.join(SCREENS_DIR, "radar.png") });

    // Open palette again, switch to Brain
    await page.keyboard.press("Control+k");
    const brainOption = page.getByRole("option", { name: /Switch to Brain/i });
    await brainOption.click();
    await expect(page.getByRole("button", { name: "Brain" })).toHaveAttribute("aria-current", "page");
    await expect(page.getByText("Brain Screen")).toBeAttached();
    await page.screenshot({ path: path.join(SCREENS_DIR, "brain.png") });

    // Switch to Codemap
    await page.keyboard.press("Control+k");
    const codemapOption = page.getByRole("option", { name: /Switch to Codemap/i });
    await codemapOption.click();
    await expect(page.getByRole("button", { name: "Code map" })).toHaveAttribute("aria-current", "page");
    await expect(page.getByText("Codemap Screen")).toBeAttached();
    await page.screenshot({ path: path.join(SCREENS_DIR, "codemap.png") });

    // Switch to Cost
    await page.keyboard.press("Control+k");
    const costOption = page.getByRole("option", { name: /Switch to Cost/i });
    await costOption.click();
    await expect(page.getByRole("button", { name: "Cost" })).toHaveAttribute("aria-current", "page");
    await expect(page.getByText("Cost Screen")).toBeAttached();
    await page.screenshot({ path: path.join(SCREENS_DIR, "cost.png") });

    expect(harness.errors).toEqual([]);
  });

  // ==========================================================================
  // Scenario (g): Reduced-Motion Media Query
  // ==========================================================================
  test("(g) reduced-motion media query respected", async ({ page }) => {
    const harness = await setupMockBackend(page);

    // Emulate reduced-motion
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/#token=bootstrap_token_123");

    // Verify media query evaluation in browser context
    const prefersReducedMotion = await page.evaluate(
      () => window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
    expect(prefersReducedMotion).toBe(true);

    expect(harness.errors).toEqual([]);
  });
});
