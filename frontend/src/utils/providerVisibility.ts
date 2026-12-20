/**
 * Centralized visibility rules for LLM providers and CLI tools (Gladron v2).
 * Defaults surface official Gemini API, ChatGPT Pro Codex CLI, and Claude Code CLI.
 * Personal Google OAuth subprocess wrappers (such as antigravity_cli) are prohibited.
 */

export const DEFAULT_ENABLED_PROVIDERS: readonly string[] = [
  "gemini",
  "codex_cli",
  "claude_cli",
];

export const CORE_LLM_PROVIDERS: ReadonlySet<string> = new Set(
  DEFAULT_ENABLED_PROVIDERS,
);

export const CORE_CLI_TOOLS: ReadonlySet<string> = new Set([
  "codex",
  "claude_code",
]);

const CLI_TOOL_TO_PROVIDER: Readonly<Record<string, string>> = {
  codex: "codex_cli",
  claude_code: "claude_cli",
  gemini_cli: "gemini",
  opencode: "openai",
  aider: "openai",
};

export function normalizeProviderId(providerId: string | null | undefined): string {
  const cleaned = (providerId ?? "").trim().toLowerCase();
  if (cleaned === "codex") {
    return "codex_cli";
  }
  if (cleaned === "claude_code") {
    return "claude_cli";
  }
  return cleaned;
}

export function providerIdForCliTool(toolId: string | null | undefined): string | null {
  const cleaned = (toolId ?? "").trim().toLowerCase();
  if (!cleaned) return null;
  return CLI_TOOL_TO_PROVIDER[cleaned] ?? null;
}

function buildEnabledSet(
  enabledProviders?: readonly string[] | ReadonlySet<string>,
): ReadonlySet<string> {
  if (!enabledProviders) {
    return CORE_LLM_PROVIDERS;
  }
  const out = new Set<string>();
  for (const raw of enabledProviders) {
    const norm = normalizeProviderId(raw);
    if (norm) out.add(norm);
  }
  return out;
}

export function isVisibleLlmProvider(
  providerId: string | null | undefined,
  showExtraProviders: boolean,
  enabledProviders?: readonly string[] | ReadonlySet<string>,
): boolean {
  if (showExtraProviders) {
    return true;
  }
  const normalized = normalizeProviderId(providerId);
  if (!normalized) return false;
  return buildEnabledSet(enabledProviders).has(normalized);
}

export function isVisibleCliTool(
  toolId: string | null | undefined,
  showExtraProviders: boolean,
  enabledProviders?: readonly string[] | ReadonlySet<string>,
): boolean {
  if (showExtraProviders) {
    return true;
  }
  const normalized = (toolId ?? "").trim().toLowerCase();
  if (!normalized) return false;
  const mappedProvider = providerIdForCliTool(normalized);
  if (mappedProvider) {
    return buildEnabledSet(enabledProviders).has(mappedProvider);
  }
  return CORE_CLI_TOOLS.has(normalized);
}

export function filterVisibleBrands<T extends { id: string }>(
  brands: readonly T[],
  showExtraProviders: boolean,
  enabledProviders?: readonly string[] | ReadonlySet<string>,
): T[] {
  if (showExtraProviders) {
    return [...brands];
  }
  return brands.filter((brand) =>
    isVisibleLlmProvider(brand.id, false, enabledProviders),
  );
}

export const QUOTA_BACKED_GEMINI_PREFIXES: readonly string[] = [
  "gemini-4-carbon",
  "gemini-4-neon",
  "gemini-4-hydrogen",
  "gemini-3.5-flash-lite",
  "gemma4",
];

const EXCLUDED_GEMINI_MARKERS: readonly string[] = [
  ":batch",
  ":free",
  "tts",
  "image",
  "transcribe",
  "robotics",
  "computer-use",
  "lyria",
  "deep-research",
  "embedding",
  "imagen",
  "veo",
  "banana",
  "omni",
  "live",
  "audio",
  "aqa",
];

const LEGACY_GEMINI_PREFIXES: readonly string[] = [
  "gemini-1.",
  "gemini-2.",
  "gemma-2",
  "gemma-3",
];

export function isCleanGeminiModel(modelId: string): boolean {
  const lower = modelId.trim().toLowerCase();
  if (!lower) return false;
  if (EXCLUDED_GEMINI_MARKERS.some((m) => lower.includes(m))) {
    return false;
  }
  return !LEGACY_GEMINI_PREFIXES.some((p) => lower.startsWith(p));
}

export function isQuotaBackedGeminiModel(modelId: string): boolean {
  if (!isCleanGeminiModel(modelId)) return false;
  const lower = modelId.trim().toLowerCase();
  return QUOTA_BACKED_GEMINI_PREFIXES.some((p) => lower.startsWith(p));
}

export function filterVisibleModels<T extends { id?: string; provider: string }>(
  models: readonly T[],
  showExtraProviders: boolean,
  geminiQuotaOnly = true,
  enabledProviders?: readonly string[] | ReadonlySet<string>,
): T[] {
  return models.filter((model) => {
    if (
      !showExtraProviders &&
      !isVisibleLlmProvider(model.provider, false, enabledProviders)
    ) {
      return false;
    }
    if (normalizeProviderId(model.provider) === "gemini" && typeof model.id === "string") {
      return geminiQuotaOnly
        ? isQuotaBackedGeminiModel(model.id)
        : isCleanGeminiModel(model.id);
    }
    return true;
  });
}

export function filterVisibleCliTools<T extends { tool_id: string }>(
  tools: readonly T[],
  showExtraProviders: boolean,
  enabledProviders?: readonly string[] | ReadonlySet<string>,
): T[] {
  if (showExtraProviders) {
    return [...tools];
  }
  return tools.filter((tool) =>
    isVisibleCliTool(tool.tool_id, false, enabledProviders),
  );
}
