/**
 * Gladron Prompt Studio — 0-token Context & Architecture Prompt Compiler,
 * 1-call Strongest-Model Master Prompt Synthesizer, and Optional 0-token Verifier.
 */

import { useMemo, useState, type KeyboardEvent, type ReactElement } from "react";

import {
  Check,
  Copy,
  Download,
  FileCode2,
  Layers,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Wand2,
  Zap,
} from "lucide-react";

import { promptStudio as promptStudioApi } from "../../api/endpoints";
import type {
  FileIncludeMode,
  PromptCompileResponse,
  PromptMode,
  PromptSynthesizeResponse,
  PromptVerifyResponse,
} from "../../api/types";
import { useProjectsStore } from "../../store/projects";
import { useSettingsStore } from "../../store/settings";
import { filterVisibleModels } from "../../utils/providerVisibility";
import { BUILTIN_ANTIGRAVITY_MODELS } from "../chat/ChatWorkspace";
import { Badge, Button } from "../ui/primitives";

export interface PromptStudioWorkspaceProps {
  projectId: string;
  onOpenSettings?: ((tab?: "general" | "providers" | "models" | "workers" | "project") => void) | undefined;
}

const MODE_OPTIONS: readonly { id: PromptMode; label: string; hint: string }[] = [
  { id: "task", label: "Task / Feature", hint: "Target files + types + callers" },
  { id: "architecture", label: "Full Architecture", hint: "Repo topology + module skeletons" },
  { id: "refactor", label: "Safe Refactor", hint: "Blast-radius focused" },
];

const BUDGET_PRESETS: readonly { value: number; label: string }[] = [
  { value: 4_000, label: "4K" },
  { value: 8_000, label: "8K" },
  { value: 16_000, label: "16K" },
  { value: 32_000, label: "32K" },
  { value: 64_000, label: "64K" },
];

const QUICK_STARTERS: readonly { label: string; mode: PromptMode; text: string }[] = [
  {
    label: "Architecture Blueprint",
    mode: "architecture",
    text: "Analyze this repository's current architecture and produce a clean, extensible, high-performance implementation/refactor blueprint.",
  },
  {
    label: "New Feature",
    mode: "task",
    text: "Implement a new feature following existing code conventions and interface contracts, including unit tests.",
  },
  {
    label: "Bug Analysis & Fix",
    mode: "task",
    text: "Identify the root cause of the bug in the target module, fix it without side effects, and add a regression test.",
  },
  {
    label: "Safe Refactor",
    mode: "refactor",
    text: "Simplify the target module and improve readability without breaking external interfaces or existing tests.",
  },
];

function formatTokens(n: number): string {
  if (n >= 1_000) {
    return `${(n / 1_000).toFixed(1)}K`;
  }
  return String(n);
}

async function copyToClipboard(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      return false;
    }
  }
  return false;
}

function downloadMarkdown(filename: string, content: string): void {
  if (typeof document === "undefined" || typeof URL === "undefined") return;
  if (typeof URL.createObjectURL !== "function") return;
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  if (typeof URL.revokeObjectURL === "function") {
    URL.revokeObjectURL(url);
  }
}

export function PromptStudioWorkspace({
  projectId,
  onOpenSettings,
}: PromptStudioWorkspaceProps): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const catalog = useSettingsStore((s) => s.catalog);
  const globalModelTiers = useSettingsStore((s) => s.globalModelTiers);
  const showExtraProviders = useSettingsStore((s) => s.showExtraProviders);
  const geminiQuotaOnlyModels = useSettingsStore((s) => s.geminiQuotaOnlyModels);
  const securityGatesEnabled = useSettingsStore((s) => s.securityGatesEnabled);

  const activeProject = projects.find((p) => p.id === projectId) ?? null;

  const [goal, setGoal] = useState("");
  const [mode, setMode] = useState<PromptMode>("task");
  const [tokenBudget, setTokenBudget] = useState<number>(32_000);
  const [includeDirtyGit, setIncludeDirtyGit] = useState<boolean>(true);
  const [includeRules, setIncludeRules] = useState<boolean>(true);
  const [includeAntiStub, setIncludeAntiStub] = useState<boolean>(true);
  const [includeSecurityChecklist, setIncludeSecurityChecklist] = useState<boolean>(false);
  const [fileOverrides, setFileOverrides] = useState<Record<string, FileIncludeMode>>({});

  const [compiling, setCompiling] = useState(false);
  const [synthesizing, setSynthesizing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [compiled, setCompiled] = useState<PromptCompileResponse | null>(null);
  const [synthesized, setSynthesized] = useState<PromptSynthesizeResponse | null>(null);
  const [outputTab, setOutputTab] = useState<"prompt" | "zones">("prompt");
  const [copiedPrompt, setCopiedPrompt] = useState(false);

  // Optional 0-token security & quality verifier state
  const [verifying, setVerifying] = useState(false);
  const [runAutofix, setRunAutofix] = useState(false);
  const [verifyResult, setVerifyResult] = useState<PromptVerifyResponse | null>(null);
  const [copiedFixPrompt, setCopiedFixPrompt] = useState(false);

  const availableModels = useMemo(() => {
    const rawCatalog = catalog?.models ?? [];
    const filtered = filterVisibleModels(rawCatalog, showExtraProviders, geminiQuotaOnlyModels);
    const seen = new Set<string>();
    const list: { provider: string; id: string }[] = [];
    for (const m of filtered) {
      const key = `${m.provider}:${m.id}`;
      if (!seen.has(key)) {
        seen.add(key);
        list.push({ provider: m.provider, id: m.id });
      }
    }
    if (list.length === 0) {
      for (const seed of BUILTIN_ANTIGRAVITY_MODELS) {
        list.push({ provider: seed.provider, id: seed.id });
      }
    }
    return list;
  }, [catalog?.models, showExtraProviders, geminiQuotaOnlyModels]);

  const defaultModelValue = useMemo(() => {
    const t1 = globalModelTiers?.tier1_architect;
    if (t1 && availableModels.some((m) => m.provider === t1.provider && m.id === t1.model)) {
      return `${t1.provider}::${t1.model}`;
    }
    const first = availableModels[0];
    return first ? `${first.provider}::${first.id}` : "antigravity_cli::gemini-4-hydrogen-xhigh";
  }, [availableModels, globalModelTiers?.tier1_architect]);

  const [selectedModelKey, setSelectedModelKey] = useState<string>(defaultModelValue);
  const effectiveModelKey = availableModels.some(
    (m) => `${m.provider}::${m.id}` === selectedModelKey,
  )
    ? selectedModelKey
    : defaultModelValue;

  const buildRequestPayload = (overrides: Record<string, FileIncludeMode> = fileOverrides) => ({
    goal: goal.trim(),
    mode,
    token_budget: tokenBudget,
    include_dirty_git: includeDirtyGit,
    include_rules: includeRules,
    include_anti_stub: includeAntiStub,
    include_security_checklist: securityGatesEnabled && includeSecurityChecklist,
    file_overrides: overrides,
  });

  const handleCompile = async (
    nextOverrides: Record<string, FileIncludeMode> = fileOverrides,
  ): Promise<void> => {
    if (!goal.trim() || compiling) return;
    setCompiling(true);
    setError(null);
    setSynthesized(null);
    try {
      const res = await promptStudioApi.compile(projectId, buildRequestPayload(nextOverrides));
      setCompiled(res);
      setOutputTab("prompt");
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to compile prompt");
    } finally {
      setCompiling(false);
    }
  };

  const handleSynthesize = async (): Promise<void> => {
    if (!goal.trim() || synthesizing) return;
    setSynthesizing(true);
    setError(null);
    const [provider, model] = effectiveModelKey.split("::");
    try {
      const res = await promptStudioApi.synthesize(projectId, {
        ...buildRequestPayload(),
        provider: provider || undefined,
        model: model || undefined,
      });
      setSynthesized(res);
      setCompiled(res.compiled);
      setOutputTab("prompt");
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to synthesize Master Prompt");
    } finally {
      setSynthesizing(false);
    }
  };

  const handleFileOverride = (filePath: string, nextMode: FileIncludeMode): void => {
    const updated = { ...fileOverrides, [filePath]: nextMode };
    setFileOverrides(updated);
    if (goal.trim()) {
      void handleCompile(updated);
    }
  };

  const handleVerify = async (): Promise<void> => {
    if (verifying) return;
    setVerifying(true);
    setError(null);
    try {
      const res = await promptStudioApi.verify(projectId, {
        run_autofix: runAutofix,
        include_security_scan: true,
      });
      setVerifyResult(res);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Verification failed");
    } finally {
      setVerifying(false);
    }
  };

  const activePromptText = synthesized?.synthesized_prompt ?? compiled?.prompt_markdown ?? "";

  const handleCopyPrompt = async (): Promise<void> => {
    if (!activePromptText) return;
    const ok = await copyToClipboard(activePromptText);
    if (ok) {
      setCopiedPrompt(true);
      window.setTimeout(() => setCopiedPrompt(false), 1800);
    }
  };

  const handleCopyFixPrompt = async (): Promise<void> => {
    if (!verifyResult?.fix_prompt_markdown) return;
    const ok = await copyToClipboard(verifyResult.fix_prompt_markdown);
    if (ok) {
      setCopiedFixPrompt(true);
      window.setTimeout(() => setCopiedFixPrompt(false), 1800);
    }
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>): void => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      void handleCompile();
    }
  };

  return (
    <div
      data-testid="prompt-studio-workspace"
      className="flex h-full min-h-0 flex-col bg-background text-foreground"
    >
      {/* Top Optimization Controls Strip */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2.5 border-b border-border bg-card/70 px-4 py-2.5">
        {/* Prompt Mode Segmented Pills */}
        <div
          role="radiogroup"
          aria-label="Prompt mode"
          className="flex items-center gap-1 rounded-lg border border-border bg-background/70 p-0.5"
        >
          {MODE_OPTIONS.map((opt) => {
            const active = mode === opt.id;
            return (
              <button
                key={opt.id}
                type="button"
                role="radio"
                aria-checked={active}
                data-testid={`studio-mode-${opt.id}`}
                title={opt.hint}
                onClick={() => setMode(opt.id)}
                className={`cursor-pointer rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                  active
                    ? "bg-primary/20 text-foreground shadow-sm"
                    : "text-muted hover:text-foreground"
                }`}
              >
                {opt.label}
              </button>
            );
          })}
        </div>

        {/* Token Budget + Target Strongest Model */}
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-1 rounded-lg border border-border bg-background/70 p-0.5">
            <span className="px-1.5 text-[10px] font-semibold uppercase tracking-wider text-muted">
              Budget
            </span>
            {BUDGET_PRESETS.map((preset) => {
              const active = tokenBudget === preset.value;
              return (
                <button
                  key={preset.value}
                  type="button"
                  data-testid={`studio-budget-${preset.label}`}
                  aria-pressed={active}
                  onClick={() => setTokenBudget(preset.value)}
                  className={`cursor-pointer rounded px-2 py-0.5 font-mono text-[11px] transition-colors ${
                    active
                      ? "bg-primary/20 font-semibold text-foreground"
                      : "text-muted hover:text-foreground"
                  }`}
                >
                  {preset.label}
                </button>
              );
            })}
          </div>

          <select
            aria-label="Master Prompt synthesis model"
            data-testid="studio-model-select"
            value={effectiveModelKey}
            onChange={(e) => setSelectedModelKey(e.target.value)}
            className="max-w-[230px] rounded-lg border border-border bg-background px-2.5 py-1 font-mono text-[11px] text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
          >
            {availableModels.map((m) => (
              <option key={`${m.provider}::${m.id}`} value={`${m.provider}::${m.id}`}>
                {`${m.provider === "gemini" ? "Google API" : "Antigravity"} · ${m.id}`}
              </option>
            ))}
          </select>
        </div>
      </div>

      {/* Main Responsive Two-Pane Workspace */}
      <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 overflow-hidden p-4 lg:grid-cols-12">
        {/* LEFT PANE: Goal Input + Smart Context Matrix */}
        <div className="flex min-h-0 flex-col gap-3 overflow-y-auto pr-1 lg:col-span-5">
          {/* Goal Composer Card */}
          <div className="rounded-xl border border-border bg-card p-3.5 shadow-sm">
            <div className="mb-2 flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Sparkles size={14} className="text-primary" aria-hidden="true" />
                <span className="text-xs font-semibold text-foreground">
                  {activeProject ? `${activeProject.name} — Request` : "Project Request"}
                </span>
              </div>
              <span className="text-[10px] text-muted">Ctrl+Enter to compile (0 tokens)</span>
            </div>

            <textarea
              data-testid="prompt-studio-goal"
              aria-label="Prompt goal"
              rows={4}
              value={goal}
              onChange={(e) => setGoal(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder="Describe what you want in Turkish or English… Gladron compiles the optimal codebase context and outputs a copy-paste prompt (never dispatches to coding)."
              className="w-full resize-y rounded-lg border border-border bg-background/80 p-2.5 text-xs leading-relaxed text-foreground placeholder:text-muted/70 focus:border-primary/60 focus:outline-none"
            />

            {/* Quick Starters */}
            <div className="mt-2 flex flex-wrap gap-1.5">
              {QUICK_STARTERS.map((starter) => (
                <button
                  key={starter.label}
                  type="button"
                  onClick={() => {
                    setMode(starter.mode);
                    setGoal(starter.text);
                  }}
                  className="cursor-pointer rounded-full border border-border/80 bg-raised/70 px-2.5 py-0.5 text-[10px] text-muted transition-colors hover:border-primary/40 hover:text-foreground"
                >
                  {starter.label}
                </button>
              ))}
            </div>

            {/* Compact Option Chips */}
            <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-border/60 pt-2.5 text-[11px]">
              <label className="flex cursor-pointer items-center gap-1.5 text-muted hover:text-foreground">
                <input
                  type="checkbox"
                  checked={includeDirtyGit}
                  onChange={(e) => setIncludeDirtyGit(e.target.checked)}
                />
                <span>Git Diff</span>
              </label>
              <label className="flex cursor-pointer items-center gap-1.5 text-muted hover:text-foreground">
                <input
                  type="checkbox"
                  checked={includeRules}
                  onChange={(e) => setIncludeRules(e.target.checked)}
                />
                <span>Project Rules</span>
              </label>
              <label className="flex cursor-pointer items-center gap-1.5 text-muted hover:text-foreground">
                <input
                  type="checkbox"
                  checked={includeAntiStub}
                  onChange={(e) => setIncludeAntiStub(e.target.checked)}
                />
                <span>Anti-Stub</span>
              </label>
              {securityGatesEnabled && (
                <label className="flex cursor-pointer items-center gap-1.5 text-emerald-300">
                  <input
                    type="checkbox"
                    data-testid="studio-security-checklist-toggle"
                    checked={includeSecurityChecklist}
                    onChange={(e) => setIncludeSecurityChecklist(e.target.checked)}
                  />
                  <span>Security Rules</span>
                </label>
              )}
            </div>

            {/* Primary Actions */}
            <div className="mt-3 flex flex-wrap items-center gap-2">
              <Button
                variant="primary"
                size="sm"
                data-testid="prompt-studio-compile-btn"
                loading={compiling}
                disabled={!goal.trim() || compiling || synthesizing}
                onClick={() => void handleCompile()}
              >
                <Zap size={13} aria-hidden="true" className="mr-1" />
                Compile Prompt (0 Tokens)
              </Button>
              <Button
                variant="secondary"
                size="sm"
                data-testid="prompt-studio-synthesize-btn"
                loading={synthesizing}
                disabled={!goal.trim() || compiling || synthesizing}
                onClick={() => void handleSynthesize()}
              >
                <Wand2 size={13} aria-hidden="true" className="mr-1" />
                Generate Master Prompt (1 Call)
              </Button>
            </div>

            {error && (
              <div
                role="alert"
                data-testid="prompt-studio-error"
                className="mt-2.5 rounded-lg border border-rose-500/40 bg-rose-500/10 px-2.5 py-1.5 text-[11px] text-rose-300"
              >
                {error}
              </div>
            )}
          </div>

          {/* Token Economics Telemetry Card */}
          {compiled && (
            <div
              data-testid="prompt-studio-economics"
              className="rounded-xl border border-border bg-card p-3 shadow-sm space-y-2"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-xs font-semibold text-foreground">
                  <Layers size={13} className="text-primary" aria-hidden="true" />
                  <span>Optimization Report</span>
                </div>
                <div className="flex items-center gap-1.5">
                  <Badge tone="success">
                    {`${compiled.economics.compression_pct}% Saved`}
                  </Badge>
                  <Badge tone={compiled.economics.cache_lint_clean ? "info" : "warning"}>
                    {compiled.economics.cache_lint_clean ? "CacheLint: Clean" : "CacheLint: Warn"}
                  </Badge>
                </div>
              </div>

              <div className="grid grid-cols-3 gap-2 text-center font-mono text-[11px]">
                <div className="rounded-lg border border-border/70 bg-background/60 p-2">
                  <div className="text-[10px] text-muted">Raw Context</div>
                  <div className="font-semibold text-foreground">
                    {formatTokens(compiled.economics.raw_naive_tokens)} tok
                  </div>
                </div>
                <div className="rounded-lg border border-primary/30 bg-primary/10 p-2">
                  <div className="text-[10px] text-muted">Optimized</div>
                  <div className="font-semibold text-foreground">
                    {formatTokens(compiled.economics.compiled_tokens)} tok
                  </div>
                </div>
                <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 p-2">
                  <div className="text-[10px] text-muted">Saved</div>
                  <div className="font-semibold text-emerald-300">
                    -{formatTokens(compiled.economics.tokens_saved)} tok
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap gap-1 pt-0.5">
                {compiled.economics.engines_used.map((eng) => (
                  <span
                    key={eng}
                    className="rounded border border-border/70 bg-raised px-1.5 py-0.5 text-[10px] text-muted"
                  >
                    {eng}
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* Interactive Context File Matrix */}
          {compiled && compiled.files.length > 0 && (
            <div
              data-testid="prompt-studio-file-matrix"
              className="rounded-xl border border-border bg-card p-3 shadow-sm space-y-2"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                  <FileCode2 size={13} className="text-primary" aria-hidden="true" />
                  <span>{`Context Files (${compiled.files.length})`}</span>
                </div>
                <span className="text-[10px] text-muted">Choose Full / Skeleton / Exclude</span>
              </div>

              <ul className="max-h-64 space-y-1.5 overflow-y-auto pr-0.5">
                {compiled.files.map((item) => (
                  <li
                    key={item.path}
                    data-testid={`studio-file-row-${item.path}`}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/70 bg-background/60 px-2.5 py-1.5 text-[11px]"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-mono text-foreground" title={item.path}>
                        {item.path}
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-muted">
                        <span>{item.reason}</span>
                        <span>·</span>
                        <span className="font-mono">{`${item.included_tokens}/${item.raw_tokens} tok`}</span>
                        {item.is_blast_radius && <Badge tone="warning">Blast Radius</Badge>}
                        {item.is_dirty && <Badge tone="info">Dirty</Badge>}
                      </div>
                    </div>

                    <div className="flex shrink-0 items-center gap-0.5 rounded border border-border bg-card p-0.5">
                      {(
                        [
                          { id: "full", label: "Full" },
                          { id: "skeleton", label: "Skeleton" },
                          { id: "exclude", label: "Exclude" },
                        ] as const
                      ).map((opt) => {
                        const isActive =
                          (opt.id === "exclude" && item.mode === "excluded") ||
                          item.mode === opt.id;
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            data-testid={`studio-file-${item.path}-${opt.id}`}
                            aria-pressed={isActive}
                            onClick={() => handleFileOverride(item.path, opt.id)}
                            className={`cursor-pointer rounded px-1.5 py-0.5 text-[10px] font-medium transition-colors ${
                              isActive
                                ? "bg-primary/20 text-foreground"
                                : "text-muted hover:text-foreground"
                            }`}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>

        {/* RIGHT PANE: Compiled Output + Optional Security Verifier */}
        <div className="flex min-h-0 flex-col gap-3 overflow-hidden lg:col-span-7">
          <div className="flex min-h-0 flex-1 flex-col rounded-xl border border-border bg-card shadow-sm overflow-hidden">
            {/* Output Header */}
            <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-card/90 px-3.5 py-2">
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setOutputTab("prompt")}
                  className={`cursor-pointer rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                    outputTab === "prompt"
                      ? "bg-primary/15 text-foreground"
                      : "text-muted hover:text-foreground"
                  }`}
                >
                  {synthesized ? `Master Prompt (${synthesized.model})` : "Compiled Prompt"}
                </button>
                <button
                  type="button"
                  disabled={!compiled}
                  onClick={() => setOutputTab("zones")}
                  className={`cursor-pointer rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors disabled:opacity-40 ${
                    outputTab === "zones"
                      ? "bg-primary/15 text-foreground"
                      : "text-muted hover:text-foreground"
                  }`}
                >
                  Zone A / B / C
                </button>
              </div>

              <div className="flex items-center gap-1.5">
                {compiled && (
                  <span className="font-mono text-[10px] text-muted">
                    {`${compiled.economics.compiled_tokens} tok`}
                  </span>
                )}
                <Button
                  variant="primary"
                  size="sm"
                  data-testid="prompt-studio-copy-btn"
                  disabled={!activePromptText}
                  onClick={() => void handleCopyPrompt()}
                >
                  {copiedPrompt ? (
                    <Check size={12} aria-hidden="true" className="mr-1" />
                  ) : (
                    <Copy size={12} aria-hidden="true" className="mr-1" />
                  )}
                  {copiedPrompt ? "Copied" : "Copy"}
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="prompt-studio-download-btn"
                  disabled={!activePromptText}
                  onClick={() =>
                    downloadMarkdown(
                      `${activeProject?.name ?? "gladron"}-${mode}-prompt.md`,
                      activePromptText,
                    )
                  }
                >
                  <Download size={12} aria-hidden="true" className="mr-1" />
                  .md
                </Button>
              </div>
            </div>

            {/* Output Body */}
            <div className="min-h-0 flex-1 overflow-y-auto p-3.5">
              {!activePromptText ? (
                <div className="flex h-full min-h-[240px] flex-col items-center justify-center gap-2 text-center text-xs text-muted">
                  <Sparkles size={22} className="text-primary/70" aria-hidden="true" />
                  <p className="max-w-sm font-medium text-foreground/90">
                    Zero-Token Context &amp; Architecture Prompt Compiler
                  </p>
                  <p className="max-w-md text-[11px] leading-relaxed text-muted">
                    Write your request on the left (Turkish or English) and click{" "}
                    <strong>Compile Prompt (0 Tokens)</strong> or{" "}
                    <strong>Generate Master Prompt</strong>. Hybrid RRF, PageRank RepoMap,
                    AST/Tree-sitter Skeletonizer, Anti-Over-Pruning, and Blast Radius assemble a
                    copy-paste prompt without auto-dispatching to coding.
                  </p>
                </div>
              ) : outputTab === "prompt" ? (
                <pre
                  data-testid="prompt-studio-output"
                  className="whitespace-pre-wrap break-words font-mono text-[11px] leading-relaxed text-foreground/95"
                >
                  {activePromptText}
                </pre>
              ) : (
                compiled && (
                  <div className="space-y-3 text-xs" data-testid="prompt-studio-zones">
                    <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/5 p-3">
                      <div className="mb-1.5 flex items-center justify-between">
                        <span className="font-semibold text-emerald-300">
                          Zone A — Static Cache-Stable Prefix
                        </span>
                        <span className="font-mono text-[10px] text-muted">
                          {`${compiled.economics.zone_a_tokens} tok · sha:${compiled.economics.zone_a_sha256.slice(0, 10)}`}
                        </span>
                      </div>
                      <pre className="max-h-40 overflow-y-auto whitespace-pre-wrap font-mono text-[10px] text-muted">
                        {compiled.zone_a || "(empty)"}
                      </pre>
                    </div>
                    <div className="rounded-lg border border-border bg-background/60 p-3">
                      <div className="mb-1.5 flex items-center justify-between">
                        <span className="font-semibold text-foreground">
                          Zone B — Dynamic Context &amp; Skeletons
                        </span>
                        <span className="font-mono text-[10px] text-muted">
                          {`${compiled.economics.zone_b_tokens} tok`}
                        </span>
                      </div>
                      <pre className="max-h-48 overflow-y-auto whitespace-pre-wrap font-mono text-[10px] text-muted">
                        {compiled.zone_b || "(empty)"}
                      </pre>
                    </div>
                    <div className="rounded-lg border border-primary/30 bg-primary/5 p-3">
                      <div className="mb-1.5 flex items-center justify-between">
                        <span className="font-semibold text-foreground">
                          Zone C — Goal &amp; Quality Rules
                        </span>
                        <span className="font-mono text-[10px] text-muted">
                          {`${compiled.economics.zone_c_tokens} tok`}
                        </span>
                      </div>
                      <pre className="max-h-40 overflow-y-auto whitespace-pre-wrap font-mono text-[10px] text-muted">
                        {compiled.zone_c || "(empty)"}
                      </pre>
                    </div>
                  </div>
                )
              )}
            </div>
          </div>

          {/* Optional Security & Quality Verification Card (only when enabled in Settings) */}
          {securityGatesEnabled ? (
            <div
              data-testid="prompt-studio-verify-card"
              className="shrink-0 rounded-xl border border-border bg-card p-3 shadow-sm space-y-2"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-xs font-semibold text-foreground">
                  <ShieldCheck size={14} className="text-emerald-400" aria-hidden="true" />
                  <span>Optional Security &amp; Quality Verification (0 Tokens)</span>
                </div>
                <div className="flex items-center gap-2">
                  <label className="flex cursor-pointer items-center gap-1 text-[11px] text-muted">
                    <input
                      type="checkbox"
                      checked={runAutofix}
                      onChange={(e) => setRunAutofix(e.target.checked)}
                    />
                    <span>Tier-0 Auto-Fix</span>
                  </label>
                  <Button
                    variant="secondary"
                    size="sm"
                    data-testid="prompt-studio-verify-btn"
                    loading={verifying}
                    onClick={() => void handleVerify()}
                  >
                    <RefreshCw size={12} aria-hidden="true" className="mr-1" />
                    Verify Code
                  </Button>
                </div>
              </div>

              {verifyResult && (
                <div className="space-y-2 text-[11px]">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <Badge tone={verifyResult.passed ? "success" : "danger"}>
                      {verifyResult.passed
                        ? `Clean (${verifyResult.checked_files.length} files)`
                        : `${verifyResult.findings.length} findings detected`}
                    </Badge>
                    {verifyResult.fix_prompt_markdown && (
                      <Button
                        variant="primary"
                        size="sm"
                        data-testid="prompt-studio-copy-fix-btn"
                        onClick={() => void handleCopyFixPrompt()}
                      >
                        {copiedFixPrompt ? "Fix Prompt Copied" : "Copy Fix Prompt"}
                      </Button>
                    )}
                  </div>
                  {!verifyResult.passed && verifyResult.findings.length > 0 && (
                    <ul className="max-h-28 space-y-1 overflow-y-auto rounded border border-border/70 bg-background/60 p-2 font-mono text-[10px]">
                      {verifyResult.findings.slice(0, 8).map((f, idx) => (
                        <li key={`${f.file}-${f.rule_id}-${idx}`} className="text-rose-300">
                          {`[${f.gate}] ${f.file}:${f.line ?? 1} — ${f.message}`}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>
          ) : (
            <div className="flex shrink-0 items-center justify-between rounded-lg border border-border/60 bg-card/50 px-3 py-1.5 text-[11px] text-muted">
              <span>Security &amp; quality verification is currently OFF (optional).</span>
              {onOpenSettings && (
                <button
                  type="button"
                  onClick={() => onOpenSettings("general")}
                  className="cursor-pointer font-medium text-primary hover:underline"
                >
                  Enable in Settings
                </button>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
