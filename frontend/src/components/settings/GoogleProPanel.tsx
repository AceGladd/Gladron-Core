/**
 * Google API (Free Tier) integrations panel for SettingsModal.
 *
 * Manages:
 * - Quota-backed Gemini model filter (hides 0-quota & legacy models)
 * - Automatic Free-Quota Rotation on 429 rate limits
 * - Gemini Embedding 2 Semantic Code Search (SQLite-cached) + live tester
 */

import { useEffect, useState, type ReactElement } from "react";

import { googlePro as googleProApi } from "../../api/endpoints";
import type {
  GoogleProSemanticSearchResponse,
  GoogleProStatusResponse,
} from "../../api/types";
import { useSettingsStore } from "../../store/settings";
import { Badge, Button, Card } from "../ui/primitives";

export interface GoogleProPanelProps {
  projectId?: string | undefined;
  onOpenApiKeys: () => void;
}

export function GoogleProPanel({
  projectId,
  onOpenApiKeys,
}: GoogleProPanelProps): ReactElement {
  const geminiQuotaOnlyModels = useSettingsStore((s) => s.geminiQuotaOnlyModels);
  const geminiAutoRotateQuota = useSettingsStore((s) => s.geminiAutoRotateQuota);
  const geminiEmbeddingsEnabled = useSettingsStore((s) => s.geminiEmbeddingsEnabled);
  const setGeminiQuotaOnlyModels = useSettingsStore((s) => s.setGeminiQuotaOnlyModels);
  const setGeminiAutoRotateQuota = useSettingsStore((s) => s.setGeminiAutoRotateQuota);
  const setGeminiEmbeddingsEnabled = useSettingsStore((s) => s.setGeminiEmbeddingsEnabled);

  const [status, setStatus] = useState<GoogleProStatusResponse | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);

  const [semanticQuery, setSemanticQuery] = useState("");
  const [semanticBusy, setSemanticBusy] = useState(false);
  const [semanticResult, setSemanticResult] =
    useState<GoogleProSemanticSearchResponse | null>(null);
  const [semanticError, setSemanticError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    if (typeof googleProApi?.status !== "function") {
      return () => {
        active = false;
      };
    }
    void googleProApi
      .status()
      .then((res) => {
        if (active) {
          setStatus(res);
          setStatusError(null);
        }
      })
      .catch((err: unknown) => {
        if (active) {
          setStatusError(err instanceof Error ? err.message : "Failed to load status");
        }
      });
    return () => {
      active = false;
    };
  }, []);

  const handleRunSemantic = async (): Promise<void> => {
    const q = semanticQuery.trim();
    if (!q || !projectId || semanticBusy) return;
    setSemanticBusy(true);
    setSemanticError(null);
    try {
      const res = await googleProApi.semanticSearch(projectId, { query: q, top_k: 6 });
      setSemanticResult(res);
    } catch (err: unknown) {
      setSemanticError(err instanceof Error ? err.message : "Semantic search failed");
    } finally {
      setSemanticBusy(false);
    }
  };

  const keyConfigured = status?.gemini_key_set ?? false;

  return (
    <div className="space-y-4 text-xs" data-testid="tab-google-pro">
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold text-foreground">
              Google API (Free Tier)
            </h3>
            <p className="mt-0.5 text-[11px] text-muted">
              Connect your free Google AI Studio API key to use quota-backed Gemini/Gemma
              models, automatic 429 quota rotation, and Gemini Embedding semantic code
              search.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Badge tone={keyConfigured ? "success" : "warning"}>
              {keyConfigured ? "API Key Connected" : "API Key Not Set"}
            </Badge>
            <Button size="sm" variant="secondary" onClick={onOpenApiKeys}>
              Configure API Key
            </Button>
          </div>
        </div>
        {statusError && (
          <p className="mt-2 text-[11px] text-danger">{statusError}</p>
        )}
        <div className="mt-3 rounded-md border border-border/70 bg-background/40 p-2.5 text-[11px] text-muted">
          <div className="font-medium text-foreground">Quick Setup</div>
          <p className="mt-1">
            Create a free API key at{" "}
            <span className="font-mono text-foreground">aistudio.google.com/apikey</span>{" "}
            and paste it in{" "}
            <span className="font-medium text-foreground">Settings → API Keys → Gemini</span>.
          </p>
        </div>
      </Card>

      <Card>
        <h4 className="mb-2.5 text-xs font-semibold text-foreground">
          Quota &amp; Automation Controls
        </h4>
        <div className="space-y-2.5">
          <div className="flex items-start justify-between gap-3 rounded border border-border/70 bg-background/30 p-2.5">
            <label htmlFor="toggle-gemini-quota-only" className="cursor-pointer">
              <span className="block font-medium text-foreground">
                Show only quota-backed Gemini models
              </span>
              <span className="block text-[11px] text-muted">
                Hides 0-quota, legacy (Gemini 1.x/2.0, Gemma 2/3), batch, and media-only
                entries from all model dropdowns.
              </span>
            </label>
            <input
              id="toggle-gemini-quota-only"
              type="checkbox"
              data-testid="toggle-gemini-quota-only"
              checked={geminiQuotaOnlyModels}
              onChange={(e) => setGeminiQuotaOnlyModels(e.target.checked)}
              className="mt-0.5 h-4 w-4 cursor-pointer accent-primary"
            />
          </div>

          <div className="flex items-start justify-between gap-3 rounded border border-border/70 bg-background/30 p-2.5">
            <label htmlFor="toggle-gemini-auto-rotate" className="cursor-pointer">
              <span className="block font-medium text-foreground">
                Auto-rotate free Gemini models on 429 rate limit
              </span>
              <span className="block text-[11px] text-muted">
                Automatically falls through active free-quota models (Hydrogen → 3.8 Flash
                → 3.6 Flash → 3.5 Flash Lite → 3.1 Flash Lite → Gemma 4) when a daily or
                per-minute limit is hit.
              </span>
            </label>
            <input
              id="toggle-gemini-auto-rotate"
              type="checkbox"
              data-testid="toggle-gemini-auto-rotate"
              checked={geminiAutoRotateQuota}
              onChange={(e) => setGeminiAutoRotateQuota(e.target.checked)}
              className="mt-0.5 h-4 w-4 cursor-pointer accent-primary"
            />
          </div>

          <div className="flex items-start justify-between gap-3 rounded border border-border/70 bg-background/30 p-2.5">
            <label htmlFor="toggle-gemini-embeddings" className="cursor-pointer">
              <span className="block font-medium text-foreground">
                Gemini Embedding semantic file discovery
              </span>
              <span className="block text-[11px] text-muted">
                Uses free Gemini embeddings (1,000 RPD, SQLite-cached) to match Turkish or
                English prompts to relevant project files before coding.
              </span>
            </label>
            <input
              id="toggle-gemini-embeddings"
              type="checkbox"
              data-testid="toggle-gemini-embeddings"
              checked={geminiEmbeddingsEnabled}
              onChange={(e) => setGeminiEmbeddingsEnabled(e.target.checked)}
              className="mt-0.5 h-4 w-4 cursor-pointer accent-primary"
            />
          </div>
        </div>
      </Card>

      {status && status.quota_models.length > 0 && (
        <Card>
          <h4 className="mb-2 text-xs font-semibold text-foreground">
            Active Free-Quota Models ({status.quota_models.length})
          </h4>
          <div className="grid gap-1.5 sm:grid-cols-2">
            {status.quota_models.map((m) => (
              <div
                key={m.id}
                className="flex items-center justify-between rounded border border-border/60 bg-background/30 px-2 py-1 text-[11px]"
              >
                <span className="truncate font-mono text-foreground">{m.id}</span>
                <span className="shrink-0 pl-2 text-muted">
                  {m.rpm} RPM · {m.rpd} RPD
                </span>
              </div>
            ))}
          </div>
        </Card>
      )}

      {projectId && (
        <Card>
          <h4 className="mb-2 text-xs font-semibold text-foreground">
            Semantic Code Search (Active Project)
          </h4>
          <div className="flex gap-2">
            <input
              type="text"
              data-testid="google-pro-semantic-input"
              value={semanticQuery}
              onChange={(e) => setSemanticQuery(e.target.value)}
              placeholder="Describe a feature in Turkish or English…"
              className="flex-1 rounded border border-border bg-surface px-2 py-1.5 text-xs text-foreground focus:border-primary focus:outline-none"
            />
            <Button
              size="sm"
              variant="secondary"
              disabled={semanticBusy || !semanticQuery.trim()}
              onClick={() => void handleRunSemantic()}
            >
              {semanticBusy ? "Indexing…" : "Find"}
            </Button>
          </div>
          {semanticError && (
            <p className="mt-2 text-[11px] text-danger">{semanticError}</p>
          )}
          {semanticResult && (
            <div className="mt-2 space-y-1 text-[11px]">
              <div className="text-muted">
                Indexed files: {semanticResult.indexed_files}
              </div>
              {semanticResult.hits.map((h) => (
                <div
                  key={h.path}
                  className="flex items-center justify-between rounded bg-background/40 px-2 py-1 font-mono"
                >
                  <span className="truncate text-foreground">{h.path}</span>
                  <span className="text-muted">{h.score.toFixed(3)}</span>
                </div>
              ))}
            </div>
          )}
        </Card>
      )}
    </div>
  );
}
