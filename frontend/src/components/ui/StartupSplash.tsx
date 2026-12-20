import { useEffect } from "react";
import type { ReactElement } from "react";
import { ArrowUpRight, BrainCircuit, Layers3 } from "lucide-react";

import { WindowTitleBar } from "../shell/WindowTitleBar";

interface StartupSplashProps {
  ready: boolean;
  rememberChoice?: boolean;
  onToggleRemember?: (remember: boolean) => void;
  onSelectPanel?: (panel: "brain" | "core") => void;
  onDismiss?: () => void;
}

const modes = [
  {
    id: "brain", name: "Gladron Brain", icon: BrainCircuit, label: "Recommended",
    tagline: "Scan your stack, wire up your IDEs and verify every integration.",
    features: ["6-IDE Sync", "Tech Radar", "Verify-Until-GREEN"],
  },
  {
    id: "core", name: "Gladron Core", icon: Layers3, label: "Classic inspector",
    tagline: "Inspect project memory, trace hook decisions and explore MCP tools.",
    features: ["Memory", "MCP", "Logs"],
  },
] as const;

function SignalField(): ReactElement {
  return (
    <svg className="signal-field" viewBox="0 0 1440 560" preserveAspectRatio="none" aria-hidden="true">
      <defs>
        <linearGradient id="signal">
          <stop stopColor="#F97316" />
          <stop offset=".24" stopColor="#FF2E5B" />
          <stop offset=".5" stopColor="#E11D48" stopOpacity="0" />
          <stop offset=".78" stopColor="#FF2E5B" />
          <stop offset="1" stopColor="#F97316" />
        </linearGradient>
      </defs>
      <g fill="none" stroke="url(#signal)" strokeWidth=".8">
        {Array.from({ length: 32 }, (_, i) => (
          <path key={i} opacity={0.38 - i * 0.01}
            d={`M-30 ${168+i*7} C240 ${528-i*11} 344 ${40+i*5} 720 220 S1190 ${-60+i*19} 1470 ${294-i*6}`} />
        ))}
      </g>
    </svg>
  );
}

export function StartupSplash({
  ready, rememberChoice = false, onToggleRemember, onSelectPanel, onDismiss,
}: StartupSplashProps): ReactElement {
  const choose = (panel: "brain" | "core"): void => {
    if (onSelectPanel) onSelectPanel(panel);
    else onDismiss?.();
  };

  useEffect(() => {
    const onKey = (ev: KeyboardEvent): void => {
      if (ev.key === "1") choose("brain");
      else if (ev.key === "2") choose("core");
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  return (
    <div className="launcher flex h-screen flex-col" data-testid="startup-splash">
      <WindowTitleBar title="Gladron Core" version="v2.0" />
      <main className="relative isolate flex min-h-0 flex-1 overflow-y-auto">
        <SignalField />
        <div className="launch-content m-auto flex w-full flex-col items-center px-5 py-10">
          <img className="brand-halo" src="/gladron_core_logo.png" alt="Gladron logo" width={102} height={73} />
          <h1 className="mt-3 flex items-center gap-3 text-[40px] leading-tight">
            Gladron <span className="version">v2</span>
          </h1>
          <div role="status" aria-label={ready ? "Session ready" : "Loading session"}
            className="edge-status mt-3" data-testid="splash-status">
            <span className={ready ? "dot success pulse" : "dot warning pulse"} />
            gladron-edge · {ready ? "Ready" : "Connecting…"}
          </div>
          <div className="mt-10 grid w-full max-w-[760px] grid-cols-1 gap-5 md:grid-cols-2">
            {modes.map(({ id, name, icon: Icon, tagline, features, label }, i) => (
              <button key={id} type="button" data-testid={id === "brain" ? "launch-brain-card" : "launch-core-card"}
                onClick={() => choose(id)} className={`mode-card ${id}`}>
                <span className="flex w-full items-center gap-3">
                  <span className="mode-symbol"><Icon size={24} /></span>
                  <span className="micro">{label}</span>
                  <kbd className="ml-auto">{i + 1}</kbd>
                </span>
                <span className="mt-6 flex w-full items-center justify-between text-[23px] font-semibold tracking-tight">
                  {name}<ArrowUpRight size={20} />
                </span>
                <span className="mt-1 text-sm leading-relaxed text-muted">{tagline}</span>
                <span className="mt-auto flex flex-wrap gap-1.5 pt-6">
                  {features.map((feature) => <span key={feature} className="chip">{feature}</span>)}
                </span>
              </button>
            ))}
          </div>
          <label className="mt-8 flex cursor-pointer items-center gap-2.5 text-muted">
            <input type="checkbox" className="switch" data-testid="remember-choice-checkbox"
              checked={rememberChoice} onChange={(e) => onToggleRemember?.(e.target.checked)} />
            Remember my default panel
          </label>
        </div>
      </main>
    </div>
  );
}
