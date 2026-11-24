/**
 * Staged Zed brand SVG mask badge for AI providers, models, and coding CLI tools.
 */

import { useState, type CSSProperties, type ReactElement } from "react";

export type BrandSlug =
  | "gladron"
  | "gladron_core"
  | "anthropic"
  | "claude"
  | "claude_code"
  | "openai"
  | "codex"
  | "codex_cli"
  | "gemini"
  | "gemini_cli"
  | "google"
  | "antigravity"
  | "antigravity_cli"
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
  codex_cli: { iconPath: "/assets/zed/icons/ai_open_ai.svg", accentColor: "#10a37f" },
  gemini: { iconPath: "/assets/zed/icons/ai_gemini.svg", accentColor: "#60a5fa" },
  gemini_cli: { iconPath: "/assets/zed/icons/ai_gemini.svg", accentColor: "#60a5fa" },
  google: { iconPath: "/assets/zed/icons/ai_google.svg", accentColor: "#60a5fa" },
  antigravity: { iconPath: "/assets/zed/icons/zed_agent.svg", accentColor: "#e11d48" },
  antigravity_cli: { iconPath: "/assets/zed/icons/zed_agent.svg", accentColor: "#e11d48" },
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
  gladron: { iconPath: "/assets/zed/icons/zed_agent.svg", accentColor: "#e11d48" },
  gladron_core: { iconPath: "/assets/zed/icons/zed_agent.svg", accentColor: "#e11d48" },
};

export interface GladronLogoProps {
  size?: number | undefined;
  className?: string | undefined;
}

const GLADRON_LOGO_SOURCES: readonly string[] = [
  "/gladron_core_logo.png",
  "/assets/gladron_core_logo.png",
];

export function GladronLogo({
  size = 20,
  className,
}: GladronLogoProps): ReactElement {
  const [srcIndex, setSrcIndex] = useState(0);
  const safeSize = Math.max(12, size);
  const activeSrc = GLADRON_LOGO_SOURCES[srcIndex];

  if (activeSrc) {
    return (
      <img
        src={activeSrc}
        alt=""
        aria-hidden="true"
        width={safeSize}
        height={safeSize}
        onError={() => setSrcIndex((prev) => prev + 1)}
        className={`inline-block shrink-0 rounded-md object-contain ${className ?? ""}`.trim()}
        style={{ width: `${safeSize}px`, height: `${safeSize}px` }}
      />
    );
  }

  return (
    <svg
      aria-hidden="true"
      width={safeSize}
      height={safeSize}
      viewBox="0 0 24 24"
      fill="none"
      className={`inline-block shrink-0 ${className ?? ""}`.trim()}
    >
      <rect
        x="1.5"
        y="1.5"
        width="21"
        height="21"
        rx="5.5"
        fill="rgba(225, 29, 72, 0.16)"
        stroke="#e11d48"
        strokeWidth="1.5"
      />
      <path
        d="M15.8 8.6A4.8 4.8 0 1 0 16.5 14H12.5V11.8H18.5V14.8A6.9 6.9 0 1 1 17.2 7.1L15.8 8.6Z"
        fill="#f43f5e"
      />
    </svg>
  );
}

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

  if (normalizedBrand === "gladron" || normalizedBrand === "gladron_core") {
    return (
      <span
        data-testid={`brand-icon-${normalizedBrand}`}
        aria-hidden="true"
        className={`inline-flex shrink-0 items-center justify-center rounded border border-border bg-raised ${className ?? ""}`.trim()}
        style={badgeStyle}
      >
        <GladronLogo size={safeSize} />
      </span>
    );
  }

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
