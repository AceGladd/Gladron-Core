import { Check, ChevronDown } from "lucide-react";
import { useState, type ReactElement, type ReactNode } from "react";

interface ModelControlsProps {
  defaults: boolean;
  disabled: boolean;
  onDefaultsChange: (checked: boolean) => void;
  children: ReactNode;
}

export function ModelControls({
  defaults, disabled, onDefaultsChange, children,
}: ModelControlsProps): ReactElement {
  const [expanded, setExpanded] = useState(!defaults);

  return (
    <div data-testid="composer-dual-model-bar" className="flex flex-wrap items-center gap-1.5">
      <div className="inline-flex items-center rounded-lg border border-border bg-raised/40 text-[0.6875rem]">
        <label className="inline-flex h-6 cursor-pointer items-center gap-1.5 px-2 has-disabled:opacity-60">
          <input
            type="checkbox"
            className="peer sr-only"
            data-testid="composer-use-default-models"
            checked={defaults}
            disabled={disabled}
            onChange={(event) => onDefaultsChange(event.target.checked)}
          />
          <span className="grid size-3.5 place-items-center rounded border border-muted/60 text-transparent peer-checked:border-primary peer-checked:bg-primary peer-checked:text-white peer-focus-visible:ring-2 peer-focus-visible:ring-primary/60">
            <Check size={11} strokeWidth={3} aria-hidden="true" />
          </span>
          Defaults
        </label>
        <button
          type="button"
          aria-label={expanded ? "Hide model selectors" : "Show model selectors"}
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
          className="grid size-6 cursor-pointer place-items-center rounded-r-lg border-l border-border text-muted hover:bg-muted-bg hover:text-foreground"
        >
          <ChevronDown size={13} className={expanded ? "rotate-180" : ""} aria-hidden="true" />
        </button>
      </div>
      {expanded && children}
    </div>
  );
}
