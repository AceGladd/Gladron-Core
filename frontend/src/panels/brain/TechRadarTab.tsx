import { useState } from "react";
import type { ReactElement } from "react";

import type { PhaseAReport } from "../../api/brainApi";

interface TechRadarTabProps {
  report: PhaseAReport | null;
  onRefresh: () => void;
}

export function TechRadarTab({ report, onRefresh }: TechRadarTabProps): ReactElement {
  const [ecoFilter, setEcoFilter] = useState("all");

  if (!report) {
    return (
      <div className="rounded border border-dashed border-border p-4 text-xs text-muted">
        No Tech Radar scan loaded yet.
      </div>
    );
  }

  const ecosystems = ["all", ...Array.from(new Set(report.dependencies.map((d) => d.ecosystem)))];
  const deps = report.dependencies.filter(
    (d) => ecoFilter === "all" || d.ecosystem === ecoFilter,
  );

  return (
    <div data-testid="tech-radar-tab" className="space-y-4 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap gap-1.5">
          {report.languages.map((lang) => (
            <span key={lang} className="rounded bg-accent/15 px-2 py-0.5 text-[10px] font-medium">
              {lang}
            </span>
          ))}
        </div>
        <button
          type="button"
          data-testid="refresh-radar-btn"
          onClick={onRefresh}
          className="rounded border border-border px-2.5 py-1 text-xs hover:bg-muted/20"
        >
          Refresh Registries
        </button>
      </div>

      {report.hazards.length > 0 && (
        <div className="space-y-1.5">
          <div className="font-semibold uppercase tracking-wide text-muted">
            Environment Hazards ({report.hazards.length})
          </div>
          {report.hazards.map((h) => (
            <div
              key={h.id}
              data-testid={`hazard-${h.id}`}
              className="rounded border border-amber-500/40 bg-amber-500/10 px-3 py-2"
            >
              <div className="font-semibold">{h.title}</div>
              <div className="text-muted">{h.detail}</div>
            </div>
          ))}
        </div>
      )}

      <div>
        <div className="mb-1.5 flex items-center justify-between">
          <span className="font-semibold uppercase tracking-wide text-muted">
            Dependencies ({deps.length})
          </span>
          <div className="flex gap-1">
            {ecosystems.map((eco) => (
              <button
                key={eco}
                type="button"
                onClick={() => setEcoFilter(eco)}
                className={`rounded border px-2 py-0.5 text-[10px] ${
                  ecoFilter === eco ? "border-accent bg-accent/15" : "border-border text-muted"
                }`}
              >
                {eco}
              </button>
            ))}
          </div>
        </div>
        <div className="max-h-60 overflow-auto rounded border border-border">
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 bg-surface text-muted">
              <tr>
                <th className="px-2 py-1.5">Name</th>
                <th className="px-2 py-1.5">Ecosystem</th>
                <th className="px-2 py-1.5">Current</th>
                <th className="px-2 py-1.5">Latest</th>
                <th className="px-2 py-1.5">Status</th>
              </tr>
            </thead>
            <tbody>
              {deps.map((d) => (
                <tr key={`${d.manifest}:${d.name}`} className="border-t border-border">
                  <td className="px-2 py-1 font-mono">{d.name}</td>
                  <td className="px-2 py-1 text-muted">{d.ecosystem}</td>
                  <td className="px-2 py-1 font-mono">{d.current_version ?? "-"}</td>
                  <td className="px-2 py-1 font-mono">{d.latest_stable ?? "-"}</td>
                  <td className="px-2 py-1">{d.status}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
