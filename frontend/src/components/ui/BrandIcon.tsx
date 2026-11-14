/**
 * Staged Zed brand SVG mask badge for AI providers, models, and coding CLI tools.
 */

import type { CSSProperties, ReactElement } from "react";

export type BrandSlug =
  | "anthropic"
  | "claude"
  | "claude_code"
  | "openai"
  | "codex"
  | "gemini"
  | "gemini_cli"
  | "google"
  | "antigravity"
  | "deepseek"
  | "grok"
  | "xai"
  | "mistral"
  | "ollama"
  | "local"
  | "opencode"
  | "open_code"
  | "openrouter"
  | "qwen"
  | "groq"
  | "aider"
  | "meta"
  | "custom"
  | "llama_cpp"
  | "lm_studio"
  | "vercel"
  | "zed";

export interface BrandIconSpec {
  iconPath: string;
  accentColor: string;
}

const DEFAULT_FALLBACK_SPEC: BrandIconSpec = {
  iconPath: "/assets/zed/icons/ai.svg",
  accentColor: "#94a3b8",
};

export const BRAND_ICON_MAP: Readonly<Record<string, BrandIconSpec>> = {
  anthropic: { iconPath: "/assets/zed/icons/ai_anthropic.svg", accentColor: "#d97757" },
  claude: { iconPath: "/assets/zed/icons/ai_claude.svg", accentColor: "#d97757" },
  claude_code: { iconPath: "/assets/zed/icons/ai_claude.svg", accentColor: "#d97757" },
  openai: { iconPath: "/assets/zed/icons/ai_open_ai.svg", accentColor: "#10a37f" },
  open_ai: { iconPath: "/assets/zed/icons/ai_open_ai.svg", accentColor: "#10a37f" },
  codex: { iconPath: "/assets/zed/icons/ai_open_ai.svg", accentColor: "#10a37f" },
  gemini: { iconPath: "/assets/zed/icons/ai_gemini.svg", accentColor: "#60a5fa" },
  gemini_cli: { iconPath: "/assets/zed/icons/ai_gemini.svg", accentColor: "#60a5fa" },
  google: { iconPath: "/assets/zed/icons/ai_google.svg", accentColor: "#60a5fa" },
  antigravity: { iconPath: "/assets/zed/icons/zed_agent.svg", accentColor: "#e11d48" },
  deepseek: { iconPath: "/assets/zed/icons/ai_deep_seek.svg", accentColor: "#38bdf8" },
  deep_seek: { iconPath: "/assets/zed/icons/ai_deep_seek.svg", accentColor: "#38bdf8" },
  grok: { iconPath: "/assets/zed/icons/ai_x_ai.svg", accentColor: "#f4f4f6" },
  xai: { iconPath: "/assets/zed/icons/ai_x_ai.svg", accentColor: "#f4f4f6" },
  x_ai: { iconPath: "/assets/zed/icons/ai_x_ai.svg", accentColor: "#f4f4f6" },
  mistral: { iconPath: "/assets/zed/icons/ai_mistral.svg", accentColor: "#f59e0b" },
  ollama: { iconPath: "/assets/zed/icons/ai_ollama.svg", accentColor: "#f59e0b" },
  local: { iconPath: "/assets/zed/icons/ai_ollama.svg", accentColor: "#f59e0b" },
  llama_cpp: { iconPath: "/assets/zed/icons/ai_llama_cpp.svg", accentColor: "#f59e0b" },
  lm_studio: { iconPath: "/assets/zed/icons/ai_lm_studio.svg", accentColor: "#f59e0b" },
  opencode: { iconPath: "/assets/zed/icons/ai_open_code.svg", accentColor: "#38bdf8" },
  open_code: { iconPath: "/assets/zed/icons/ai_open_code.svg", accentColor: "#38bdf8" },
  openrouter: { iconPath: "/assets/zed/icons/ai_open_router.svg", accentColor: "#a855f7" },
  open_router: { iconPath: "/assets/zed/icons/ai_open_router.svg", accentColor: "#a855f7" },
  qwen: { iconPath: "/assets/zed/icons/ai.svg", accentColor: "#a855f7" },
  groq: { iconPath: "/assets/zed/icons/ai.svg", accentColor: "#f59e0b" },
  aider: { iconPath: "/assets/zed/icons/zed_agent.svg", accentColor: "#22c55e" },
  vercel: { iconPath: "/assets/zed/icons/ai_vercel.svg", accentColor: "#f4f4f6" },
  meta: { iconPath: "/assets/zed/icons/ai.svg", accentColor: "#60a5fa" },
  custom: { iconPath: "/assets/zed/icons/ai_zed.svg", accentColor: "#94a3b8" },
  zed: { iconPath: "/assets/zed/icons/ai_zed.svg", accentColor: "#60a5fa" },
};

export function normalizeBrandSlug(brand: string): string {
  const normalized = brand.trim().toLowerCase().replace(/[\s-]+/g, "_");
  return normalized.length > 0 ? normalized : "unknown";
}

export function resolveBrandIcon(brand: string): BrandIconSpec & { normalizedBrand: string } {
  const normalizedBrand = normalizeBrandSlug(brand);
  const spec = BRAND_ICON_MAP[normalizedBrand] ?? DEFAULT_FALLBACK_SPEC;
  return {
    normalizedBrand,
    iconPath: spec.iconPath,
    accentColor: spec.accentColor,
  };
}

export interface BrandIconProps {
  brand: BrandSlug | (string & {});
  size?: number | undefined;
  className?: string | undefined;
}

export function BrandIcon({
  brand,
  size = 16,
  className,
}: BrandIconProps): ReactElement {
  const { normalizedBrand, iconPath, accentColor } = resolveBrandIcon(brand);
  const safeSize = Math.max(8, size);
  const badgeSize = Math.max(12, Math.round(safeSize * 1.375));
  const maskUrl = `url("${iconPath}")`;

  const badgeStyle: CSSProperties = {
    width: `${badgeSize}px`,
    height: `${badgeSize}px`,
    color: accentColor,
  };

  const maskStyle: CSSProperties = {
    width: `${safeSize}px`,
    height: `${safeSize}px`,
    backgroundColor: accentColor,
    maskImage: maskUrl,
    WebkitMaskImage: maskUrl,
    maskRepeat: "no-repeat",
    WebkitMaskRepeat: "no-repeat",
    maskPosition: "center",
    WebkitMaskPosition: "center",
    maskSize: "contain",
    WebkitMaskSize: "contain",
  };

  return (
    <span
      data-testid={`brand-icon-${normalizedBrand}`}
      aria-hidden="true"
      className={`inline-flex shrink-0 items-center justify-center rounded border border-border bg-raised ${className ?? ""}`.trim()}
      style={badgeStyle}
    >
      <span className="inline-block shrink-0" style={maskStyle} />
    </span>
  );
}
