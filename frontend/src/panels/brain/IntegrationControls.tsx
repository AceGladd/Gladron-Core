import { useState } from "react";
import { Aperture, Check, CodeXml, Command, Cpu, Database, Orbit, Plus, RefreshCw, ScanLine, Settings, ShieldCheck, Sparkles, Terminal, TriangleAlert } from "lucide-react";
import { Button } from "../../components/ui/primitives";
import type { ToolchainProbe } from "../../api/brainApi";
import type { ReactElement } from "react";

import { ALL_IDES } from "../../api/brainApi";
import type { BrainModelInfo, EffortTier, IdeName } from "../../api/brainApi";
import { useSettingsStore } from "../../store/settings";
import { isCleanGeminiModel, isQuotaBackedGeminiModel } from "../../utils/providerVisibility";

const IDE_CARDS = {
  antigravity: ["Antigravity", "2.0", Aperture],
  codex: ["Codex", "Desktop / CLI", Command],
  claude: ["Claude Code", "CLI", Orbit],
  gemini: ["Gemini", "CLI", Sparkles],
  cursor: ["Cursor", "Grok Build", CodeXml],
  opencode: ["OpenCode", "V1 / V2", Terminal],
} as const;

const EFFORT_SUFFIX_RE = /:(low|medium|med|high|xhigh|max|ultra|pro)$/i;

const EFFORT_TIERS = [
  ["low", "Low"], ["medium", "Med"], ["high", "High"], ["xhigh", "xHigh"],
] as const;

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
  includePhaseB?: boolean;
  selectedModel: string;
  effortTier: EffortTier;
  models: BrainModelInfo[];
  probes?: ToolchainProbe[] | undefined;
  disabled: boolean;
  onToggleIde: (ide: IdeName) => void;
  onSelectAllIdes?: () => void;
  onRefreshModels?: () => void;
  onOpenSettings?: () => void;
  onToggleCompanion: (enabled: boolean) => void;
  onTogglePhaseB?: (enabled: boolean) => void;
  onChangeModel: (modelId: string) => void;
  onChangeEffort: (tier: EffortTier) => void;
  onRunPipeline: () => void;
}

function probeForIde(ide: IdeName, probes: ToolchainProbe[]): ToolchainProbe | undefined {
  if (ide === "antigravity") {
    return probes.find((p) => {
      const n = p.name.toLowerCase();
      return n === "agy" || n.includes("antigravity");
    });
  }
  return probes.find((p) => p.name.toLowerCase().includes(ide));
}

export function IntegrationControls({
  selectedIdes,
  companionEnabled,
  selectedModel,
  effortTier,
  models,
  probes = [],
  disabled,
  onToggleIde,
  onSelectAllIdes,
  onRefreshModels,
  onOpenSettings,
  onToggleCompanion,
  onChangeModel,
  onChangeEffort,
  onRunPipeline,
}: IntegrationControlsProps): ReactElement {
  const [pickerOpen, setPickerOpen] = useState(false);
  const geminiQuotaOnly = useSettingsStore((s) => s.geminiQuotaOnlyModels);
  const safeModels = (Array.isArray(models) ? models : []).filter((m) => {
    if (EFFORT_SUFFIX_RE.test(m.id)) return false;
    if (m.provider === "gemini") {
      return geminiQuotaOnly
        ? isQuotaBackedGeminiModel(m.id)
        : isCleanGeminiModel(m.id);
    }
    return true;
  });
  const activeIdes = ALL_IDES.filter((ide) => selectedIdes.includes(ide));
  const hiddenIdes = ALL_IDES.filter((ide) => !selectedIdes.includes(ide)).sort((a, b) => {
    const aDet = probeForIde(a, probes)?.installed ? 1 : 0;
    const bDet = probeForIde(b, probes)?.installed ? 1 : 0;
    return bDet - aDet;
  });
  const activeModel = safeModels.find(
    (m) => `${m.provider}:${m.id}` === selectedModel || m.id === selectedModel,
  );
  const availableProviders: string[] = [];
  for (const m of safeModels) {
    if (!availableProviders.includes(m.provider)) {
      availableProviders.push(m.provider);
    }
  }
  const activeProvider =
    activeModel?.provider ?? selectedModel.split(":")[0] ?? availableProviders[0] ?? "";
  const providerModels = safeModels.filter((m) => m.provider === activeProvider);
  const selectValue = activeModel ? `${activeModel.provider}:${activeModel.id}` : selectedModel;
  const aiReady = Boolean(activeModel && safeModels.length > 0);
  const supportsEffort = activeProvider.endsWith("_cli");
  const context = activeModel && "num_ctx" in activeModel ? activeModel.num_ctx : undefined;

  return (
    <section data-testid="integration-controls" className="surface integration" aria-label="Integration settings">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5">
          <h2 className="text-lg">IDE integrations</h2>
          <span className="chip font-mono">{activeIdes.length} / {ALL_IDES.length}</span>
          {hiddenIdes.length > 0 && (
            <Button
              size="sm"
              variant="secondary"
              data-testid="add-ide-panel-toggle"
              aria-expanded={pickerOpen}
              icon={<Plus size={13} />}
              onClick={() => setPickerOpen((v) => !v)}
            >
              Add IDE ({hiddenIdes.length})
            </Button>
          )}
          {onSelectAllIdes && hiddenIdes.length > 0 && (
            <Button size="sm" variant="ghost" data-testid="select-all-ides-btn" onClick={onSelectAllIdes}>
              All 6 IDEs
            </Button>
          )}
          {activeIdes.length > 0 && (
            <Button
              size="sm"
              variant="ghost"
              data-testid="clear-ides-btn"
              onClick={() => {
                for (const ide of activeIdes) {
                  onToggleIde(ide);
                }
              }}
            >
              Clear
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

      {pickerOpen && hiddenIdes.length > 0 && (
        <div
          data-testid="add-ide-panel"
          className="mt-2 rounded-lg border border-border bg-background/60 p-2.5"
        >
          <div className="mb-1.5 text-[10px] font-semibold uppercase tracking-wide text-muted">
            Inactive / Hidden IDEs — click to enable
          </div>
          <div className="flex flex-wrap gap-2">
            {hiddenIdes.map((ide) => {
              const [name, detail, Icon] = IDE_CARDS[ide];
              const probe = probeForIde(ide, probes);
              const detection = !probe
                ? "Not detected"
                : probe.installed
                  ? "Detected on disk"
                  : "Not detected";
              return (
                <button
                  key={ide}
                  type="button"
                  data-testid={`ide-card-${ide}`}
                  aria-pressed={false}
                  onClick={() => onToggleIde(ide)}
                  title={`${name} ${detail} — ${detection}`}
                  className="flex items-center gap-2 rounded-md border border-border bg-surface px-2.5 py-1.5 text-xs text-foreground transition hover:border-accent"
                >
                  <Icon size={14} className="text-muted" />
                  <span className="font-medium">{name}</span>
                  <span
                    aria-label={detection}
                    role="img"
                    className={probe?.installed ? "dot success" : "dot"}
                  />
                  <span className="text-[10px] text-muted">{detection}</span>
                  <Plus size={12} className="text-accent" />
                </button>
              );
            })}
          </div>
        </div>
      )}

      {activeIdes.length === 0 ? (
        <div
          data-testid="no-active-ides-hint"
          className="my-2 rounded-md border border-dashed border-border px-3 py-2.5 text-xs text-muted"
        >
          No IDEs active yet — click <strong>Add IDE</strong> or <strong>All 6 IDEs</strong> to enable strict Brain hooks.
        </div>
      ) : (
        <div className="ide-grid">
          {activeIdes.map((ide) => {
            const [name, detail, Icon] = IDE_CARDS[ide];
            const probe = probeForIde(ide, probes);
            const detection = !probe ? "Detection unavailable" : probe.installed ? "Detected on disk" : "Not detected";
            return (
              <div key={ide} data-testid={`ide-card-${ide}`} data-active="true" className="ide-card" title={detection}>
                <span className="flex w-full items-center justify-between">
                  <span className="ide-symbol"><Icon size={19} />
                    <span aria-label={detection} role="img" className={probe?.installed ? "dot success" : "dot"} />
                  </span>
                  <button
                    type="button"
                    data-testid={`ide-card-toggle-${ide}`}
                    aria-pressed={true}
                    aria-label={`Disable ${name}`}
                    title={`Remove ${name}`}
                    onClick={() => onToggleIde(ide)}
                    className="check-mark"
                  >
                    <Check size={12} strokeWidth={3} />
                  </button>
                </span>
                <strong>{name}</strong>
                {ide === "codex"
                  ? <span className="flex items-center gap-1 text-warning"><TriangleAlert size={11} /> Trust /hooks</span>
                  : <span className="text-muted">{detail}</span>}
              </div>
            );
          })}
        </div>
      )}
      <div className="model-strip glass">
        <label className="min-w-0">
          <span className="micro">Source</span>
          <select
            className="picker w-full"
            data-testid="brain-source-select"
            value={activeProvider}
            aria-label="Model source"
            onChange={(e) => {
              const model = safeModels.find((m) => m.provider === e.target.value);
              if (model) onChangeModel(`${model.provider}:${model.id}`);
            }}
          >
            {availableProviders.length === 0 && (
              <option value="">No AI provider configured</option>
            )}
            {availableProviders.map((prov) => (
              <option key={prov} value={prov}>
                {PROVIDER_LABELS[prov] ?? prov}
              </option>
            ))}
          </select>
        </label>
        <div className="min-w-0">
          <div className="flex items-center gap-2"><Cpu size={12} /><span className="micro">Model</span></div>
          <div className="flex items-center gap-1">
            <select aria-label="Audit model" data-testid="brain-model-select" value={selectValue}
              onChange={(e) => onChangeModel(e.target.value)} className="picker flex-1 font-mono">
              {!activeModel && (
                <option value={selectedModel}>
                  {safeModels.length === 0 ? "Configure AI API key or CLI in Settings" : selectedModel}
                </option>
              )}
              <optgroup label={PROVIDER_LABELS[activeProvider] ?? activeProvider}>
                {providerModels.map((m) => (
                  <option key={`${m.provider}:${m.id}`} value={`${m.provider}:${m.id}`}>
                    {m.display_name ?? m.id}
                  </option>
                ))}
              </optgroup>
            </select>
            {onRefreshModels && (
              <button type="button" data-testid="refresh-models-btn" aria-label="Refresh models"
                title="Refresh models" onClick={onRefreshModels} className="icon-btn"><RefreshCw size={14} /></button>
            )}
          </div>
        </div>
        {supportsEffort && (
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
        )}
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
        {aiReady ? (
          <div className="flex flex-col gap-1" data-testid="ai-mandatory-ready">
            <div className="flex flex-wrap items-center gap-2 text-xs font-semibold">
              <ShieldCheck size={15} className="text-success" />
              <span>AI Deep Audit &amp; Brain Synthesis Required</span>
              <span className="chip success">Active</span>
              <span className="chip">Read-only + Non-destructive</span>
            </div>
            <span className="text-[11px] text-muted">
              Single-button flagship pipeline: AST CodeMap, PageRank RepoMap, SARIF Security Scanners, Live Tech Radar, Multi-Pass AI Audit &amp; 6-IDE Brain Sync.
            </span>
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-2.5 text-xs" data-testid="ai-required-warning">
            <TriangleAlert size={16} className="shrink-0 text-warning" />
            <div className="flex flex-col">
              <strong className="text-warning">AI Provider Required</strong>
              <span className="text-[11px] text-muted">
                Configure an API key (Anthropic, OpenAI, Gemini, etc.) or CLI subscription in Settings to unlock Deep Analyze &amp; Integrate.
              </span>
            </div>
            {onOpenSettings && (
              <Button
                size="sm"
                variant="secondary"
                data-testid="open-settings-ai-btn"
                icon={<Settings size={13} />}
                onClick={onOpenSettings}
              >
                Configure AI / API Key
              </Button>
            )}
          </div>
        )}
        <Button
          data-testid="run-pipeline-btn"
          disabled={disabled || selectedIdes.length === 0 || !aiReady}
          icon={<ScanLine size={17} />}
          className="hero"
          onClick={onRunPipeline}
        >
          Deep Analyze, AI Synthesize &amp; Integrate
        </Button>
      </div>
    </section>
  );
}
