/**
 * Unit tests for <BrandIcon /> staged Zed SVG mask badges.
 */

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { BrandIcon, resolveBrandIcon } from "./BrandIcon";

afterEach(() => {
  cleanup();
});

const REQUIRED_SLUG_EXPECTATIONS: ReadonlyArray<{
  slug: string;
  expectedTestId: string;
  expectedIcon: string;
  expectedRgb: string;
}> = [
  {
    slug: "anthropic",
    expectedTestId: "brand-icon-anthropic",
    expectedIcon: "/assets/zed/icons/ai_anthropic.svg",
    expectedRgb: "rgb(217, 119, 87)",
  },
  {
    slug: "claude",
    expectedTestId: "brand-icon-claude",
    expectedIcon: "/assets/zed/icons/ai_claude.svg",
    expectedRgb: "rgb(217, 119, 87)",
  },
  {
    slug: "claude_code",
    expectedTestId: "brand-icon-claude_code",
    expectedIcon: "/assets/zed/icons/ai_claude.svg",
    expectedRgb: "rgb(217, 119, 87)",
  },
  {
    slug: "openai",
    expectedTestId: "brand-icon-openai",
    expectedIcon: "/assets/zed/icons/ai_open_ai.svg",
    expectedRgb: "rgb(16, 163, 127)",
  },
  {
    slug: "codex",
    expectedTestId: "brand-icon-codex",
    expectedIcon: "/assets/zed/icons/ai_open_ai.svg",
    expectedRgb: "rgb(16, 163, 127)",
  },
  {
    slug: "gemini",
    expectedTestId: "brand-icon-gemini",
    expectedIcon: "/assets/zed/icons/ai_gemini.svg",
    expectedRgb: "rgb(96, 165, 250)",
  },
  {
    slug: "gemini_cli",
    expectedTestId: "brand-icon-gemini_cli",
    expectedIcon: "/assets/zed/icons/ai_gemini.svg",
    expectedRgb: "rgb(96, 165, 250)",
  },
  {
    slug: "google",
    expectedTestId: "brand-icon-google",
    expectedIcon: "/assets/zed/icons/ai_google.svg",
    expectedRgb: "rgb(96, 165, 250)",
  },
  {
    slug: "deepseek",
    expectedTestId: "brand-icon-deepseek",
    expectedIcon: "/assets/zed/icons/ai_deep_seek.svg",
    expectedRgb: "rgb(56, 189, 248)",
  },
  {
    slug: "grok",
    expectedTestId: "brand-icon-grok",
    expectedIcon: "/assets/zed/icons/ai_x_ai.svg",
    expectedRgb: "rgb(244, 244, 246)",
  },
  {
    slug: "xai",
    expectedTestId: "brand-icon-xai",
    expectedIcon: "/assets/zed/icons/ai_x_ai.svg",
    expectedRgb: "rgb(244, 244, 246)",
  },
  {
    slug: "mistral",
    expectedTestId: "brand-icon-mistral",
    expectedIcon: "/assets/zed/icons/ai_mistral.svg",
    expectedRgb: "rgb(245, 158, 11)",
  },
  {
    slug: "ollama",
    expectedTestId: "brand-icon-ollama",
    expectedIcon: "/assets/zed/icons/ai_ollama.svg",
    expectedRgb: "rgb(245, 158, 11)",
  },
  {
    slug: "opencode",
    expectedTestId: "brand-icon-opencode",
    expectedIcon: "/assets/zed/icons/ai_open_code.svg",
    expectedRgb: "rgb(56, 189, 248)",
  },
  {
    slug: "antigravity",
    expectedTestId: "brand-icon-antigravity",
    expectedIcon: "/assets/zed/icons/zed_agent.svg",
    expectedRgb: "rgb(225, 29, 72)",
  },
  {
    slug: "antigravity_cli",
    expectedTestId: "brand-icon-antigravity_cli",
    expectedIcon: "/assets/zed/icons/zed_agent.svg",
    expectedRgb: "rgb(225, 29, 72)",
  },
  {
    slug: "aider",
    expectedTestId: "brand-icon-aider",
    expectedIcon: "/assets/zed/icons/zed_agent.svg",
    expectedRgb: "rgb(34, 197, 94)",
  },
  {
    slug: "openrouter",
    expectedTestId: "brand-icon-openrouter",
    expectedIcon: "/assets/zed/icons/ai_open_router.svg",
    expectedRgb: "rgb(168, 85, 247)",
  },
  {
    slug: "qwen",
    expectedTestId: "brand-icon-qwen",
    expectedIcon: "/assets/zed/icons/ai.svg",
    expectedRgb: "rgb(168, 85, 247)",
  },
  {
    slug: "groq",
    expectedTestId: "brand-icon-groq",
    expectedIcon: "/assets/zed/icons/ai.svg",
    expectedRgb: "rgb(245, 158, 11)",
  },
  {
    slug: "meta",
    expectedTestId: "brand-icon-meta",
    expectedIcon: "/assets/zed/icons/ai.svg",
    expectedRgb: "rgb(96, 165, 250)",
  },
  {
    slug: "custom",
    expectedTestId: "brand-icon-custom",
    expectedIcon: "/assets/zed/icons/ai_zed.svg",
    expectedRgb: "rgb(148, 163, 184)",
  },
  {
    slug: "unknown_vendor",
    expectedTestId: "brand-icon-unknown_vendor",
    expectedIcon: "/assets/zed/icons/ai.svg",
    expectedRgb: "rgb(148, 163, 184)",
  },
];

describe("BrandIcon", () => {
  it.each(REQUIRED_SLUG_EXPECTATIONS)(
    "renders staged SVG mask badge for '$slug'",
    ({ slug, expectedTestId, expectedIcon, expectedRgb }) => {
      render(<BrandIcon brand={slug} />);

      const badge = screen.getByTestId(expectedTestId);
      expect(badge).toHaveAttribute("aria-hidden", "true");

      const maskSpan = badge.querySelector("span");
      expect(maskSpan).not.toBeNull();
      expect(maskSpan).toHaveStyle({ backgroundColor: expectedRgb });

      const styleAttr = maskSpan?.getAttribute("style") ?? "";
      const inlineMask =
        maskSpan?.style.maskImage ||
        maskSpan?.style.webkitMaskImage ||
        styleAttr;
      expect(inlineMask).toContain(expectedIcon);
      expect(expectedIcon).toMatch(/^\/assets\/zed\/icons\/(ai|zed_agent).*\.svg$/);
    },
  );

  it("applies custom size, className, and normalized slugs", () => {
    render(<BrandIcon brand="Claude-Code" size={24} className="ring-1" />);

    const badge = screen.getByTestId("brand-icon-claude_code");
    expect(badge).toHaveClass("ring-1");
    expect(badge).toHaveStyle({ width: "33px", height: "33px" });

    const maskSpan = badge.querySelector("span");
    expect(maskSpan).toHaveStyle({ width: "24px", height: "24px" });
    expect(resolveBrandIcon("Claude-Code").iconPath).toBe("/assets/zed/icons/ai_claude.svg");
  });

  it("falls back cleanly on empty brand strings", () => {
    render(<BrandIcon brand="   " />);
    const badge = screen.getByTestId("brand-icon-unknown");
    expect(badge).toHaveAttribute("aria-hidden", "true");
    expect(resolveBrandIcon("   ").iconPath).toBe("/assets/zed/icons/ai.svg");
  });
});
