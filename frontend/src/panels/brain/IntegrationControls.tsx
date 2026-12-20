import type { ReactElement } from "react";

import { ALL_IDES } from "../../api/brainApi";
import type { BrainModelInfo, EffortTier, IdeName } from "../../api/brainApi";

const IDE_LABELS: Record<IdeName, string> = {
  antigravity: "Antigravity 2.0",
  codex: "Codex Desktop/CLI",
  claude: "Claude Code",
  gemini: "Gemini CLI",
  cursor: "Cursor / Grok Build",
  opencode: "OpenCode V1/V2",
};

const EFFORT_TIERS: readonly EffortTier[] = ["low", "medium", "high", "xhigh"];

const PROVIDER_LABELS: Record<string, string> = {
  anthropic: "Anthropic · Claude",
  openai: "OpenAI · GPT",
  gemini: "Google · Gemini API",
  codex_cli: "Codex CLI (Subscription)",
  claude_cli: "Claude CLI (Subscription)",
  deepseek: "DeepSeek",
  zhipu: "Zhipu · GLM",
  ollama: "Local · Ollama",
  xai: "xAI · Grok",
  mistral: "Mistral",
  qwen: "Qwen",
  groq: "Groq",
  meta: "Meta · Llama",
  openrouter: "OpenRouter",
};

interface IntegrationControlsProps {
  selectedIdes: IdeName[];
  companionEnabled: boolean;
  includePhaseB: boolean;
  selectedModel: string;
  effortTier: EffortTier;
  models: BrainModelInfo[];
  disabled: boolean;
  onToggleIde: (ide: IdeName) => void;
  onSelectAllIdes?: () => void;
  onRefreshModels?: () => void;
  onToggleCompanion: (enabled: boolean) => void;
  onTogglePhaseB: (enabled: boolean) => void;
  onChangeModel: (modelId: string) => void;
  onChangeEffort: (tier: EffortTier) => void;
  onRunPipeline: () => void;
}

export function IntegrationControls({
  selectedIdes,
  companionEnabled,
  includePhaseB,
  selectedModel,
  effortTier,
  models,
  disabled,
  onToggleIde,
  onSelectAllIdes,
  onRefreshModels,
  onToggleCompanion,
  onTogglePhaseB,
  onChangeModel,
  onChangeEffort,
  onRunPipeline,
}: IntegrationControlsProps): ReactElement {
  const safeModels = Array.isArray(models) ? models : [];
  const activeModel = safeModels.find(
    (m) => `${m.provider}:${m.id}` === selectedModel || m.id === selectedModel,
  );
  const groupedModels = new Map<string, BrainModelInfo[]>();
  for (const m of safeModels) {
    const existing = groupedModels.get(m.provider);
    if (existing) {
      existing.push(m);
    } else {
      groupedModels.set(m.provider, [m]);
    }
  }
  const selectValue = activeModel ? `${activeModel.provider}:${activeModel.id}` : selectedModel;

  return (
    <section
      data-testid="integration-controls"
      className="rounded-lg border border-border bg-surface p-3"
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="text-xs font-semibold uppercase tracking-wide text-muted">
            6-IDE Adapter Matrix (Strict Hooks)
          </span>
          {onSelectAllIdes && (
            <button
              type="button"
              data-testid="select-all-ides-btn"
              onClick={onSelectAllIdes}
              className="rounded border border-border px-1.5 py-0.5 text-[10px] text-muted hover:text-foreground"
            >
              All 6 IDEs
            </button>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-3 text-xs">
          <label className="flex cursor-pointer items-center gap-1.5">
            <input
              type="checkbox"
              data-testid="companion-toggle"
              checked={companionEnabled}
              onChange={(e) => onToggleCompanion(e.target.checked)}
            />
            <span>codebase-memory-mcp companion</span>
          </label>
          <label className="flex cursor-pointer items-center gap-1.5">
            <input
              type="checkbox"
              data-testid="phase-b-toggle"
              checked={includePhaseB}
              onChange={(e) => onTogglePhaseB(e.target.checked)}
            />
            <span>Include Phase B Read-Only Audit</span>
          </label>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-2 md:grid-cols-3 lg:grid-cols-6">
        {ALL_IDES.map((ide) => {
          const on = selectedIdes.includes(ide);
          return (
            <button
              key={ide}
              type="button"
              data-testid={`ide-card-${ide}`}
              aria-pressed={on}
              onClick={() => onToggleIde(ide)}
              className={`rounded-md border px-2.5 py-2 text-left text-xs transition ${
                on
                  ? "border-accent bg-accent/15 text-foreground"
                  : "border-border bg-background text-muted hover:text-foreground"
              }`}
            >
              <div className="font-medium">{IDE_LABELS[ide]}</div>
              <div className="text-[10px]">{on ? "Hooks + MCP Active" : "Off"}</div>
            </button>
          );
        })}
      </div>

      <div className="mt-3 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-3">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <select
            aria-label="Audit model"
            data-testid="brain-model-select"
            value={selectValue}
            onChange={(e) => onChangeModel(e.target.value)}
            className="rounded border border-border bg-background px-2 py-1 text-xs text-foreground"
          >
            {safeModels.length === 0 && <option value={selectedModel}>{selectedModel}</option>}
            {Array.from(groupedModels.entries()).map(([provider, items]) => (
              <optgroup key={provider} label={PROVIDER_LABELS[provider] ?? provider}>
                {items.map((m) => (
                  <option key={`${m.provider}:${m.id}`} value={`${m.provider}:${m.id}`}>
                    {m.display_name ?? m.id}
                  </option>
                ))}
              </optgroup>
            ))}
          </select>
          {onRefreshModels && (
            <button
              type="button"
              data-testid="refresh-models-btn"
              aria-label="Refresh models"
              title="Refresh models"
              onClick={onRefreshModels}
              className="rounded border border-border px-1.5 py-1 text-[11px] text-muted hover:text-foreground"
            >
              ↻
            </button>
          )}

          <div className="flex overflow-hidden rounded border border-border" role="group">
            {EFFORT_TIERS.map((tier) => (
              <button
                key={tier}
                type="button"
                data-testid={`effort-${tier}`}
                onClick={() => onChangeEffort(tier)}
                className={`px-2 py-1 text-[10px] uppercase ${
                  effortTier === tier ? "bg-accent text-white" : "bg-background text-muted"
                }`}
              >
                {tier}
              </button>
            ))}
          </div>

          {activeModel?.zdr_supported && (
            <span
              data-testid="badge-zdr"
              className="rounded bg-emerald-600/20 px-1.5 py-0.5 text-[10px] text-emerald-400"
            >
              ZDR
            </span>
          )}
          {activeModel?.retention_warning && (
            <span
              data-testid="badge-retention"
              className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] text-amber-300"
            >
              30d Retention
            </span>
          )}
          {activeModel?.price_cliff_tokens && (
            <span
              data-testid="badge-cliff"
              className="rounded bg-rose-500/20 px-1.5 py-0.5 text-[10px] text-rose-300"
            >
              {Math.round(activeModel.price_cliff_tokens / 1000)}K Cliff
            </span>
          )}
          {activeModel?.provider === "gemini" && (
            <span className="rounded bg-sky-500/20 px-1.5 py-0.5 text-[10px] text-sky-300">
              API Key Only
            </span>
          )}
        </div>

        <button
          type="button"
          data-testid="run-pipeline-btn"
          disabled={disabled || selectedIdes.length === 0}
          onClick={onRunPipeline}
          className="rounded-md bg-emerald-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500 disabled:opacity-50"
        >
          Deep Analyze, Integrate & Verify
        </button>
      </div>
    </section>
  );
}
