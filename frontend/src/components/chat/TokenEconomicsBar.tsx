/**
 * V7 Live Token Economics & Inner-Loop Telemetry Strip.
 */

import type { ReactElement } from "react";

import type { ProjectEconomicsSummary } from "../../api/types";

export interface TokenEconomicsBarProps {
  summary: ProjectEconomicsSummary;
}

function formatCompactTokens(n: number): string {
  if (n >= 1_000_000) {
    return `${(n / 1_000_000).toFixed(1)}M`;
  }
  if (n >= 1_000) {
    return `${(n / 1_000).toFixed(1)}K`;
  }
  return String(Math.round(n));
}

export function TokenEconomicsBar({
  summary,
}: TokenEconomicsBarProps): ReactElement | null {
  if (summary.total_tasks <= 0) {
    return null;
  }

  const greenPct = Math.round(summary.green_rate * 100);
  const cachePct = Math.round(summary.overall_cache_hit_ratio * 100);
  const slicePct = Math.round(summary.log_compression_pct);
  const g1Pct = Math.round(summary.gear1_share * 100);
  const g2Pct = Math.round(summary.gear2_share * 100);

  return (
    <div
      data-testid="token-economics-bar"
      className="mb-2.5 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/70 bg-card/70 px-3 py-1.5 text-[11px] text-muted"
    >
      <div className="flex flex-wrap items-center gap-2.5">
        <span className="font-medium text-emerald-400" data-testid="econ-green-rate">
          Verified Green: {greenPct}% ({summary.verified_green_tasks}/{summary.total_tasks})
        </span>
        <span data-testid="econ-avg-tokens">
          · Avg / Green: {formatCompactTokens(summary.avg_tokens_per_green_task)} tok
        </span>
        <span data-testid="econ-cache-hit">· Cache Hit: {cachePct}%</span>
        <span data-testid="econ-log-slice">· Log Slice: {slicePct}%</span>
        {summary.tier0_zero_token_saves > 0 && (
          <span className="font-medium text-sky-400" data-testid="econ-tier0-saves">
            · Tier-0 Saves: {summary.tier0_zero_token_saves}
          </span>
        )}
      </div>

      {(g1Pct > 0 || g2Pct > 0) && (
        <div className="flex items-center gap-1.5 font-mono text-[10px] text-muted">
          <span className="rounded border border-border/60 bg-background/60 px-1.5 py-0.5">
            G1: {g1Pct}%
          </span>
          <span className="rounded border border-border/60 bg-background/60 px-1.5 py-0.5">
            G2: {g2Pct}%
          </span>
        </div>
      )}
    </div>
  );
}
