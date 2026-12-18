/**
 * StackChallenge component rendering a comprehensive technology audit table
 * with multi-axis ratings, evidence disclosures, external links, and recommendations.
 */

import { useState, type ReactElement } from "react";

import { Badge } from "../ui/primitives";

export type RatingLevel = "LOW" | "MEDIUM" | "HIGH" | "UNKNOWN";

export interface AxisEvidence {
  kind?: string;
  detail: string;
  source_url?: string | null;
}

export interface AxisAssessment {
  rating: RatingLevel;
  rationale: string;
  evidence?: AxisEvidence[];
}

export interface AlternativeItem {
  name: string;
  verified: boolean;
}

export type TechRecommendation = "keep" | "consider_alternative" | "replace";

export interface StackTechnologyAssessment {
  name: string;
  kind?: string;
  ops_overhead: AxisAssessment;
  windows_compat: AxisAssessment;
  attack_surface: AxisAssessment;
  footprint: AxisAssessment;
  recommendation: TechRecommendation;
  alternatives?: (string | AlternativeItem)[];
  profile_id?: string | null;
}

export interface StackChallengeProps {
  assessments: StackTechnologyAssessment[];
  className?: string;
}

const RATING_CONFIGS: Record<
  RatingLevel,
  { label: string; icon: string; tone: "success" | "warning" | "danger" | "neutral" }
> = {
  LOW: { label: "LOW", icon: "✔", tone: "success" },
  MEDIUM: { label: "MEDIUM", icon: "⚠", tone: "warning" },
  HIGH: { label: "HIGH", icon: "✖", tone: "danger" },
  UNKNOWN: { label: "UNKNOWN", icon: "?", tone: "neutral" },
};

function AxisCell({ axis, axisName }: { axis: AxisAssessment; axisName: string }): ReactElement {
  const [open, setOpen] = useState(false);
  const cfg = RATING_CONFIGS[axis.rating] ?? RATING_CONFIGS.UNKNOWN;

  return (
    <div className="space-y-1">
      <button
        type="button"
        onClick={() => setOpen((prev) => !prev)}
        aria-expanded={open}
        aria-label={`Toggle ${axisName} details, rating ${cfg.label}`}
        className="inline-flex items-center cursor-pointer rounded focus:outline-none focus:ring-1 focus:ring-primary"
      >
        <Badge tone={cfg.tone}>
          <span aria-hidden="true" className="mr-1">
            {cfg.icon}
          </span>
          <span>{cfg.label}</span>
        </Badge>
      </button>

      {open && (
        <div className="rounded border border-border bg-muted-bg p-2 text-xs space-y-1.5 mt-1 max-w-xs shadow-sm">
          <p className="text-foreground">
            {axis.rating === "UNKNOWN" && (!axis.rationale || axis.rationale.trim() === "")
              ? "no evidence collected"
              : axis.rationale}
          </p>

          {axis.evidence && axis.evidence.length > 0 && (
            <ul className="space-y-1 pl-2 border-l border-border text-[0.6875rem] text-muted">
              {axis.evidence.map((ev, i) => (
                <li key={i} className="space-y-0.5">
                  <div className="text-foreground/90">{ev.detail}</div>
                  {ev.source_url && (
                    <a
                      href={ev.source_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-primary hover:underline font-mono break-all inline-block"
                    >
                      {ev.source_url}
                    </a>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

function RecommendationCell({
  rec,
  alternatives,
}: {
  rec: TechRecommendation;
  alternatives?: (string | AlternativeItem)[] | undefined;
}): ReactElement {
  const renderBadge = (): ReactElement => {
    if (rec === "keep") {
      return <Badge tone="success">Keep</Badge>;
    }
    if (rec === "consider_alternative") {
      return <Badge tone="warning">Consider alternative</Badge>;
    }
    return <Badge tone="danger">Replace</Badge>;
  };

  return (
    <div className="space-y-1.5">
      <div>{renderBadge()}</div>

      {alternatives && alternatives.length > 0 && (
        <div className="text-[0.6875rem] space-y-1 pt-1 border-t border-border">
          <span className="font-semibold text-muted block">Alternatives:</span>
          <ul className="space-y-1 pl-1">
            {alternatives.map((alt, idx) => {
              const name = typeof alt === "string" ? alt : alt.name;
              const isVerified = typeof alt === "string" ? false : Boolean(alt.verified);
              return (
                <li key={idx} className="flex flex-col">
                  <span className="font-medium text-foreground">{name}</span>
                  <span className="text-[0.625rem] text-muted">
                    {isVerified
                      ? "Verified against the same checks"
                      : "Not verified"}
                  </span>
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </div>
  );
}

export function StackChallenge({ assessments, className }: StackChallengeProps): ReactElement {
  if (assessments.length === 0) {
    return (
      <div className="rounded border border-dashed border-border p-6 text-center text-xs text-muted">
        No technology stack assessments available.
      </div>
    );
  }

  return (
    <div
      className={`overflow-x-auto rounded-lg border border-border bg-card shadow-sm ${
        className ?? ""
      }`.trim()}
    >
      <table className="w-full border-collapse text-left text-xs">
        <thead className="border-b border-border bg-muted-bg/50 font-semibold text-muted">
          <tr>
            <th scope="col" className="p-3">
              Name
            </th>
            <th scope="col" className="p-3">
              Ops overhead
            </th>
            <th scope="col" className="p-3">
              Windows 11 compat
            </th>
            <th scope="col" className="p-3">
              Attack surface
            </th>
            <th scope="col" className="p-3">
              Footprint
            </th>
            <th scope="col" className="p-3">
              Recommendation
            </th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {assessments.map((tech) => (
            <tr key={tech.name} className="hover:bg-muted-bg/30 transition-colors align-top">
              <td className="p-3 font-semibold text-foreground whitespace-nowrap">
                <div>{tech.name}</div>
                {tech.kind && (
                  <span className="text-[0.625rem] font-normal text-muted capitalize">
                    {tech.kind}
                  </span>
                )}
              </td>
              <td className="p-3">
                <AxisCell axis={tech.ops_overhead} axisName="Ops overhead" />
              </td>
              <td className="p-3">
                <AxisCell axis={tech.windows_compat} axisName="Windows 11 compat" />
              </td>
              <td className="p-3">
                <AxisCell axis={tech.attack_surface} axisName="Attack surface" />
              </td>
              <td className="p-3">
                <AxisCell axis={tech.footprint} axisName="Footprint" />
              </td>
              <td className="p-3">
                <RecommendationCell
                  rec={tech.recommendation}
                  alternatives={tech.alternatives}
                />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
