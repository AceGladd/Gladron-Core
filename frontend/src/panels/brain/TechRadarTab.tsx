import { useState, type ReactElement } from "react";
import { ArrowRight, Check, Radar, RefreshCw, Search, TriangleAlert } from "lucide-react";
import { Button, EmptyState } from "../../components/ui/primitives";
import type { DependencyItem, PhaseAReport } from "../../api/brainApi";

interface TechRadarTabProps {
  report: PhaseAReport | null;
  onRefresh: () => void;
}

function dependencyBadge(item: DependencyItem): ReactElement {
  const status = item.status.toLowerCase();
  const [label, tone] = item.advisories.length || status.includes("security") ? ["Security", "danger"]
    : status === "up_to_date" ? ["Up to Date", "success"]
    : status.includes("major") ? ["Major", "warning"]
    : status.includes("eol") ? ["EOL", "warning"]
    : status.includes("minor") ? ["Minor", "neutral"]
    : status.includes("patch") ? ["Patch", "neutral"]
    : [item.status.replaceAll("_", " "), "neutral"];
  return <span className={`chip ${tone}`} title={item.advisories.join(", ")}>{label}</span>;
}

const palette = ["var(--crimson-bright)", "var(--ember)", "#d489a2", "var(--mint)", "#9696b0", "#ffd28e"];

export function TechRadarTab({ report, onRefresh }: TechRadarTabProps): ReactElement {
  const [ecoFilter, setEcoFilter] = useState("all");
  const [query, setQuery] = useState("");
  const refresh = (
    <Button variant="secondary" size="sm" icon={<RefreshCw size={13} />} data-testid="refresh-radar-btn" onClick={onRefresh}>
      Refresh Registries
    </Button>
  );
  if (!report) {
    return <EmptyState title="No Tech Radar scan loaded yet." icon={<Radar size={22} />} action={refresh} />;
  }

  const languages = new Map<string, number>();
  for (const language of report.languages) languages.set(language, (languages.get(language) ?? 0) + 1);
  const segments = Array.from(languages, ([name, count], i) => ({ name, count, color: palette[i % palette.length] }));
  const ecosystems = ["all", ...new Set(report.dependencies.map((d) => d.ecosystem))];
  const deps = report.dependencies.filter(
    (d) => (ecoFilter === "all" || d.ecosystem === ecoFilter)
      && d.name.toLowerCase().includes(query.trim().toLowerCase()),
  );

  return (
    <section data-testid="tech-radar-tab" className="space-y-3 text-xs" aria-label="Tech Radar">
      <div className="grid gap-3 lg:grid-cols-2">
        <div className="tile">
          <h2 className="micro">Reported languages</h2>
          {segments.length ? (
            <>
              <div className="my-3 flex h-2 gap-0.5 overflow-hidden rounded-full" title="Share of language entries in this scan">
                {segments.map(({ name, count, color }) => (
                  <span key={name} style={{ flex: count, background: color }} />
                ))}
              </div>
              <ul className="flex flex-wrap gap-x-4 gap-y-1">
                {segments.map(({ name, color }) => (
                  <li key={name} className="flex items-center gap-2">
                    <span className="size-2 rounded-full" style={{ background: color }} />{name}
                  </li>
                ))}
              </ul>
            </>
          ) : <p className="mt-2 text-muted">No languages reported.</p>}
        </div>
        <div className="tile">
          <h2 className="micro">Installed toolchains &amp; LSP</h2>
          <ul className="mt-3 flex flex-wrap gap-2">
            {report.toolchains.map((t) => (
              <li key={t.name} className="chip">
                {t.name}
                {t.installed ? <><code>{t.version}</code><Check size={14} aria-label="Installed" className="text-success" /></>
                  : <span className="font-normal text-muted">Missing</span>}
              </li>
            ))}
          </ul>
          {!report.toolchains.length && <p className="text-muted">No toolchain probes reported.</p>}
        </div>
      </div>
      {report.code_intel && (
        <section className="tile space-y-2.5" data-testid="code-intel-summary">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="micro">Code Intelligence &amp; Verify Suites</h2>
            <div className="flex flex-wrap gap-1.5 font-mono">
              <span className="chip">{report.code_intel.codemap_provider}</span>
              <span className="chip">{report.code_intel.symbols_count} symbols</span>
              <span className="chip">{report.code_intel.edges_count} edges</span>
              <span className="chip">RepoMap {report.code_intel.repomap_tokens} tok</span>
              <span className="chip">Co-change {report.code_intel.co_change_edges}</span>
            </div>
          </div>
          {report.code_intel.verify_suites.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {report.code_intel.verify_suites.map((suite) => (
                <span key={`${suite.subproject_root}:${suite.language}`} className="chip font-mono">
                  {suite.subproject_root} ({suite.language}): {[...suite.lint_cmds, ...suite.type_cmds, ...suite.test_cmds, ...suite.build_cmds].slice(0, 2).join(" · ") || "detected"}
                </span>
              ))}
            </div>
          )}
          {report.code_intel.tool_checks.filter((c) => c.status !== "not_installed").length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {report.code_intel.tool_checks
                .filter((c) => c.status !== "not_installed")
                .map((chk) => (
                  <span
                    key={chk.tool_id}
                    className={`chip font-mono ${chk.status === "passed" ? "success" : chk.status === "warnings" ? "warning" : "neutral"}`}
                    title={chk.summary}
                  >
                    {chk.tool_id}: {chk.status}
                  </span>
                ))}
            </div>
          )}
        </section>
      )}
      {report.sarif_summary && report.sarif_summary.tools.length > 0 && (
        <section className="tile space-y-2" data-testid="sarif-scanner-summary">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="micro">SARIF &amp; Structural Security Scanners</h2>
            <span className="chip font-mono">
              {report.sarif_summary.tools.length} scanners · {report.sarif_summary.findings.length} signals
            </span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {report.sarif_summary.tools.map((tool) => (
              <span
                key={tool.tool}
                className={`chip font-mono ${
                  tool.status === "complete" && tool.findings_count === 0
                    ? "success"
                    : tool.findings_count > 0
                      ? "warning"
                      : "neutral"
                }`}
                title={tool.detail || `${tool.status} (${tool.duration_ms}ms)`}
              >
                {tool.tool}: {tool.findings_count} ({tool.status})
              </span>
            ))}
          </div>
        </section>
      )}
      {report.hazards.length > 0 && (
        <section className="space-y-2">
          <h2 className="micro">Environment Hazards ({report.hazards.length})</h2>
          {report.hazards.map((h) => (
            <article key={h.id} data-testid={`hazard-${h.id}`} className="hazard">
              <TriangleAlert size={16} className="shrink-0 text-warning" />
              <div><strong>{h.title}</strong><p className="text-muted">{h.detail}</p>{h.fix_hint && <p>{h.fix_hint}</p>}</div>
            </article>
          ))}
        </section>
      )}
      <div className="surface">
        <div className="flex flex-wrap items-center gap-3 p-4">
          <h2 className="mr-auto text-base">Dependencies ({deps.length})</h2>
          <label className="relative">
            <Search size={14} className="pointer-events-none absolute top-2.5 left-3 text-muted" />
            <input type="search" aria-label="Search dependencies" placeholder="Search dependencies"
              className="field pl-9!" value={query} onChange={(e) => setQuery(e.target.value)} />
          </label>
          {refresh}
          <div className="flex w-full flex-wrap gap-1.5">
            {ecosystems.map((eco) => (
              <button key={eco} type="button" onClick={() => setEcoFilter(eco)}
                className="filter" aria-pressed={ecoFilter === eco}>{eco}</button>
            ))}
          </div>
        </div>
        <div className="max-h-96 overflow-auto rounded-b-[14px]">
          <table className="studio-table" aria-label="Dependencies">
            <thead><tr><th>Name</th><th>Ecosystem</th><th>Current → Latest</th><th>Status</th></tr></thead>
            <tbody>
              {deps.map((d) => (
                <tr key={`${d.manifest}:${d.name}`}>
                  <td className="font-mono">{d.name}</td><td className="text-muted">{d.ecosystem}</td>
                  <td>
                    <span className="inline-flex items-center gap-2 font-mono">
                      <span className="chip">{d.current_version ?? "—"}</span><ArrowRight size={13} />
                      <span className="chip">{d.latest_stable ?? "—"}</span>
                    </span>
                  </td>
                  <td>{dependencyBadge(d)}</td>
                </tr>
              ))}
              {!deps.length && <tr><td colSpan={4}>No dependencies match this view.</td></tr>}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}
