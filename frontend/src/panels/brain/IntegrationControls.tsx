import { Aperture, Check, CodeXml, Command, Cpu, Database, Orbit, RefreshCw, ScanLine, Sparkles, Terminal, TriangleAlert } from "lucide-react";
import { Button } from "../../components/ui/primitives";
import type { ToolchainProbe } from "../../api/brainApi";
import type { ReactElement } from "react";

import { ALL_IDES } from "../../api/brainApi";
import type { BrainModelInfo, EffortTier, IdeName } from "../../api/brainApi";

const IDE_CARDS = {
  antigravity: ["Antigravity", "2.0", Aperture],
  codex: ["Codex", "Desktop / CLI", Command],
  claude: ["Claude Code", "CLI", Orbit],
  gemini: ["Gemini", "CLI", Sparkles],
  cursor: ["Cursor", "Grok Build", CodeXml],
  opencode: ["OpenCode", "V1 / V2", Terminal],
} as const;

const EFFORT_TIERS = [
  ["low", "Low"], ["medium", "Med"], ["high", "High"], ["xhigh", "xHigh"],
] as const;

const sources = ["CLI Subscription", "API Key", "Local Ollama"] as const;
function sourceOf(provider: string): typeof sources[number] {
  if (provider === "ollama") return "Local Ollama";
  return provider.endsWith("_cli") ? "CLI Subscription" : "API Key";
}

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
  probes?: ToolchainProbe[] | undefined;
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
  probes = [],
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
  const source = sourceOf(activeModel?.provider ?? selectedModel.split(":")[0] ?? "");
  const groupedModels = new Map<string, BrainModelInfo[]>();
  for (const m of safeModels) {
    if (sourceOf(m.provider) !== source) continue;
    const items = groupedModels.get(m.provider) ?? [];
    items.push(m);
    groupedModels.set(m.provider, items);
  }
  const selectValue = activeModel ? `${activeModel.provider}:${activeModel.id}` : selectedModel;
  const context = activeModel && "num_ctx" in activeModel ? activeModel.num_ctx : undefined;

  return (
    <section data-testid="integration-controls" className="surface integration" aria-label="Integration settings">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <h2 className="text-lg">IDE integrations</h2>
          <span className="chip font-mono">{selectedIdes.length} / {ALL_IDES.length}</span>
          {onSelectAllIdes && (
            <Button size="sm" variant="ghost" data-testid="select-all-ides-btn" onClick={onSelectAllIdes}>
              All 6 IDEs
            </Button>
          )}
        </div>
        <label className="companion">
          <Database size={16} />
          <span><code>codebase-memory-mcp</code><small>Auto-dedupes search tools</small></span>
          <input className="switch" type="checkbox" data-testid="companion-toggle" checked={companionEnabled}
            onChange={(e) => onToggleCompanion(e.target.checked)} />
        </label>
      </div>
      <div className="ide-grid">
        {ALL_IDES.map((ide) => {
          const on = selectedIdes.includes(ide);
          const [name, detail, Icon] = IDE_CARDS[ide];
          const probe = probes.find((p) => p.name.toLowerCase().includes(ide));
          const detection = !probe ? "Detection unavailable" : probe.installed ? "Detected on disk" : "Not detected";
          return (
            <button key={ide} type="button" data-testid={`ide-card-${ide}`} aria-pressed={on}
              onClick={() => onToggleIde(ide)} className="ide-card" title={detection}>
              <span className="flex w-full items-center justify-between">
                <span className="ide-symbol"><Icon size={19} />
                  <span aria-label={detection} role="img" className={probe?.installed ? "dot success" : "dot"} />
                </span>
                <span className="check-mark">{on && <Check size={12} strokeWidth={3} />}</span>
              </span>
              <strong>{name}</strong>
              {ide === "codex" && on
                ? <span className="flex items-center gap-1 text-warning"><TriangleAlert size={11} /> Trust /hooks</span>
                : <span className="text-muted">{detail}</span>}
            </button>
          );
        })}
      </div>
      <div className="model-strip glass">
        <label className="min-w-0">
          <span className="micro">Source</span>
          <select className="picker w-full" value={source} aria-label="Model source"
            onChange={(e) => {
              const model = safeModels.find((m) => sourceOf(m.provider) === e.target.value);
              if (model) onChangeModel(`${model.provider}:${model.id}`);
            }}>
            {sources.map((item) => (
              <option key={item} disabled={!safeModels.some((m) => sourceOf(m.provider) === item)}>{item}</option>
            ))}
          </select>
        </label>
        <div className="min-w-0">
          <div className="flex items-center gap-2"><Cpu size={12} /><span className="micro">Model</span></div>
          <div className="flex items-center gap-1">
            <select aria-label="Audit model" data-testid="brain-model-select" value={selectValue}
              onChange={(e) => onChangeModel(e.target.value)} className="picker flex-1 font-mono">
              {!activeModel && <option value={selectedModel}>{selectedModel}</option>}
              {Array.from(groupedModels.entries()).map(([provider, items]) => (
                <optgroup key={provider} label={PROVIDER_LABELS[provider] ?? provider}>
                  {items.map((m) => (
                    <option key={m.id} value={`${m.provider}:${m.id}`}>{m.display_name ?? m.id}</option>
                  ))}
                </optgroup>
              ))}
            </select>
            {onRefreshModels && (
              <button type="button" data-testid="refresh-models-btn" aria-label="Refresh models"
                title="Refresh models" onClick={onRefreshModels} className="icon-btn"><RefreshCw size={14} /></button>
            )}
          </div>
        </div>
        <div>
          <div className="micro">Reasoning effort</div>
          <div className="segments" role="group" aria-label="Reasoning effort">
            {EFFORT_TIERS.map(([tier, label]) => (
              <button key={tier} type="button" data-testid={`effort-${tier}`} aria-pressed={effortTier === tier}
                onClick={() => onChangeEffort(tier)}>{label}</button>
            ))}
            <button type="button" disabled title="Pro is unavailable for this pipeline">Pro</button>
          </div>
        </div>
        <div className="model-notes flex flex-wrap gap-1.5">
          {activeModel?.zdr_supported && <span data-testid="badge-zdr" className="chip success">ZDR</span>}
          {activeModel?.retention_warning && (
            <span data-testid="badge-retention" className="chip warning" title={activeModel.retention_warning}>30d Retention</span>
          )}
          {!!activeModel?.price_cliff_tokens && (
            <span data-testid="badge-cliff" className="chip danger">{Math.round(activeModel.price_cliff_tokens / 1000)}K Cliff</span>
          )}
          {activeModel?.provider === "gemini" && <span className="chip">API Key Only</span>}
          {typeof context === "number" && <span className="chip info font-mono">num_ctx {Math.round(context / 1024)}K</span>}
        </div>
      </div>
      <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
        <label className="flex cursor-pointer items-center gap-2.5 text-xs font-semibold">
          <input type="checkbox" data-testid="phase-b-toggle" className="switch" checked={includePhaseB}
            onChange={(e) => onTogglePhaseB(e.target.checked)} />
          Include Phase B Deep Audit <span className="chip">Read-only</span>
        </label>
        <Button data-testid="run-pipeline-btn" disabled={disabled || selectedIdes.length === 0}
          icon={<ScanLine size={17} />} className="hero" onClick={onRunPipeline}>
          Deep Analyze, Integrate &amp; Verify
        </Button>
      </div>
    </section>
  );
}
