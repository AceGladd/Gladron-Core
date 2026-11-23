/**
 * V8 Live Token Economics, Prefix Cache/ReFold/CacheLint & Honest Quota Telemetry Strip.
 */

import type { ReactElement } from "react";

import type { ProjectEconomicsSummary } from "../../api/types";

export interface QuotaTelemetrySnapshot {
  known: boolean;
  fiveHourUsedPct?: number | null | undefined;
  weeklyUsedPct?: number | null | undefined;
  resetMinutes?: number | null | undefined;
}

export interface TokenEconomicsBarProps {
  summary: ProjectEconomicsSummary;
  refoldCount?: number | undefined;
  cacheLintClean?: boolean | undefined;
  watchdogSaves?: number | undefined;
  quota?: QuotaTelemetrySnapshot | undefined;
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
  refoldCount = 0,
  cacheLintClean = true,
  watchdogSaves = 0,
  quota,
}: TokenEconomicsBarProps): ReactElement | null {
  if (summary.total_tasks <= 0) {
    return null;
  }

  const greenPct = Math.round(summary.green_rate * 100);
  const cachePct = Math.round(summary.overall_cache_hit_ratio * 100);
  const slicePct = Math.round(summary.log_compression_pct);
  const g1Pct = Math.round(summary.gear1_share * 100);
  const g2Pct = Math.round(summary.gear2_share * 100);

  const fiveHourPct =
    quota?.known && typeof quota.fiveHourUsedPct === "number" ? quota.fiveHourUsedPct : null;
  const weeklyPct =
    quota?.known && typeof quota.weeklyUsedPct === "number" ? quota.weeklyUsedPct : null;
  const resetMins =
    quota?.known && typeof quota.resetMinutes === "number" ? quota.resetMinutes : null;
  const lowReserve =
    (fiveHourPct !== null && fiveHourPct >= 95) ||
    (weeklyPct !== null && weeklyPct >= 95) ||
    (resetMins !== null && resetMins <= 30);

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
        <span data-testid="econ-refold-count">· ReFold: {refoldCount}</span>
        <span
          data-testid="econ-cachelint-badge"
          className={`rounded border px-1.5 py-0.5 font-mono text-[10px] ${
            cacheLintClean
              ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
              : "border-amber-500/40 bg-amber-500/10 text-amber-300"
          }`}
        >
          CacheLint: {cacheLintClean ? "Clean" : "Warning"}
        </span>
        <span data-testid="econ-log-slice">· Log Slice: {slicePct}%</span>
        {summary.tier0_zero_token_saves > 0 && (
          <span className="font-medium text-sky-400" data-testid="econ-tier0-saves">
            · Tier-0 Saves (0 tok): {summary.tier0_zero_token_saves}
          </span>
        )}
        {watchdogSaves > 0 && (
          <span className="font-medium text-amber-300" data-testid="econ-watchdog-saves">
            · Watchdog Saves: {watchdogSaves}
          </span>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px] text-muted">
        {quota !== undefined && (
          <span
            data-testid="econ-quota-pill"
            className={`rounded border px-1.5 py-0.5 ${
              !quota.known
                ? "border-border/70 bg-background/60 text-muted"
                : lowReserve
                  ? "border-rose-500/50 bg-rose-500/15 text-rose-200"
                  : "border-border/60 bg-background/60 text-foreground"
            }`}
          >
            {!quota.known || fiveHourPct === null
              ? "Quota: Unknown"
              : `Quota 5h: ${Math.round(fiveHourPct)}%${
                  weeklyPct !== null ? ` · 7d: ${Math.round(weeklyPct)}%` : ""
                }${resetMins !== null ? ` · ${resetMins}m` : ""}`}
          </span>
        )}
        {(g1Pct > 0 || g2Pct > 0) && (
          <>
            <span className="rounded border border-border/60 bg-background/60 px-1.5 py-0.5">
              G1: {g1Pct}%
            </span>
            <span className="rounded border border-border/60 bg-background/60 px-1.5 py-0.5">
              G2: {g2Pct}%
            </span>
          </>
        )}
      </div>
    </div>
  );
}
