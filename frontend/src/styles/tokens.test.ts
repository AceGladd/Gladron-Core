import { readdirSync, readFileSync } from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SRC_ROOT = path.resolve(HERE, "..");
const TOKENS_PATH = path.join(HERE, "tokens.css");

const SEMANTIC_TOKENS = [
  "background",
  "card",
  "raised",
  "border",
  "foreground",
  "muted-bg",
  "muted",
  "primary-fg",
  "primary",
  "success",
  "warning",
  "danger",
  "info",
  "activity",
  "statusbar",
] as const;

const REQUIRED_TOKENS = [...SEMANTIC_TOKENS];

const UTILITY_PREFIXES = ["bg", "text", "border", "ring", "outline", "fill", "stroke"];

const UTILITY_RE = new RegExp(
  `\\b(?:${UTILITY_PREFIXES.join("|")})-(${SEMANTIC_TOKENS.join("|")})\\b`,
  "g",
);

const THEME_BLOCK_RE = /@theme\s*\{([\s\S]*?)\}/;
const THEME_TOKEN_RE = /--color-([a-z0-9-]+)\s*:/g;

function listSourceFiles(dir: string): string[] {
  const files: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...listSourceFiles(fullPath));
      continue;
    }
    if (!entry.isFile()) {
      continue;
    }
    const extension = path.extname(entry.name);
    if (extension === ".ts" || extension === ".tsx") {
      files.push(fullPath);
    }
  }
  return files.sort();
}

function themeTokens(): Set<string> {
  const css = readFileSync(TOKENS_PATH, "utf8");
  const match = THEME_BLOCK_RE.exec(css);
  expect(match, "tokens.css must contain an @theme block").not.toBeNull();
  const body = match?.[1] ?? "";
  const tokens = new Set<string>();
  for (const tokenMatch of body.matchAll(THEME_TOKEN_RE)) {
    const name = tokenMatch[1];
    if (name) {
      tokens.add(name);
    }
  }
  return tokens;
}

function referencedTokens(): Map<string, Set<string>> {
  const references = new Map<string, Set<string>>();
  for (const file of listSourceFiles(SRC_ROOT)) {
    const relative = path.relative(SRC_ROOT, file).split(path.sep).join("/");
    const source = readFileSync(file, "utf8");
    for (const match of source.matchAll(UTILITY_RE)) {
      const token = match[1];
      if (!token) {
        continue;
      }
      const files = references.get(token) ?? new Set<string>();
      files.add(relative);
      references.set(token, files);
    }
  }
  return references;
}

describe("design tokens", () => {
  it("defines every semantic color token used by the source tree", () => {
    const defined = themeTokens();
    const references = referencedTokens();

    expect(references.size).toBeGreaterThan(0);

    const missing: string[] = [];
    for (const [token, files] of references) {
      if (!defined.has(token)) {
        missing.push(`${token} (used in ${[...files].sort().join(", ")})`);
      }
    }

    expect(missing, `Undefined @theme color tokens: ${missing.join("; ")}`).toEqual([]);
  });

  it("defines the full canonical token set in the @theme block", () => {
    const defined = themeTokens();
    const missing = REQUIRED_TOKENS.filter((token) => !defined.has(token));
    expect(missing).toEqual([]);
  });

  it("uses Antigravity dark crimson and obsidian palette, Zed @font-face fonts, and centered dialogs", () => {
    const css = readFileSync(TOKENS_PATH, "utf8");

    expect(css).toContain("--color-primary: #e11d48;");
    expect(css).toContain("--color-background: #050507;");
    expect(css).toContain("--color-card: #0a0a0f;");
    expect(css).toContain("--color-raised: #12121a;");
    expect(css).toContain("--accent-glow: rgba(225, 29, 72, 0.28);");

    expect(css).toContain("@font-face");
    expect(css).toContain('font-family: "IBM Plex Sans";');
    expect(css).toContain('font-family: "Lilex";');
    for (const fontFile of [
      "/assets/zed/fonts/IBMPlexSans-Regular.ttf",
      "/assets/zed/fonts/IBMPlexSans-Italic.ttf",
      "/assets/zed/fonts/IBMPlexSans-SemiBold.ttf",
      "/assets/zed/fonts/IBMPlexSans-SemiBoldItalic.ttf",
      "/assets/zed/fonts/Lilex-Regular.ttf",
      "/assets/zed/fonts/Lilex-Italic.ttf",
      "/assets/zed/fonts/Lilex-Bold.ttf",
      "/assets/zed/fonts/Lilex-BoldItalic.ttf",
    ]) {
      expect(css).toContain(fontFile);
    }

    expect(css).toMatch(/dialog\s*\{[\s\S]*margin:\s*auto;/);
    expect(css).toMatch(/dialog\s*\{[\s\S]*inset:\s*0;/);
    expect(css).toContain("dialog::backdrop");
    expect(css).toContain(".agy-titlebar-drag");
    expect(css).toContain(".agy-titlebar-nodrag");
  });
});
