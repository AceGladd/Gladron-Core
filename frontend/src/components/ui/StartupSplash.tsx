import { useEffect, useState, type ReactElement } from "react";

interface StartupSplashProps {
  ready: boolean;
  onDismiss: () => void;
}

export function StartupSplash({ ready, onDismiss }: StartupSplashProps): ReactElement {
  const [introComplete, setIntroComplete] = useState(
    () => window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches ?? false,
  );

  useEffect(() => {
    if (introComplete) return;
    const timer = window.setTimeout(() => setIntroComplete(true), 1150);
    return () => window.clearTimeout(timer);
  }, [introComplete]);

  const leaving = ready && introComplete;
  useEffect(() => {
    if (!leaving) return;
    const timer = window.setTimeout(onDismiss, 180);
    return () => window.clearTimeout(timer);
  }, [leaving, onDismiss]);

  return (
    <div className="core-splash" data-leaving={leaving}>
      <div className="core-splash-mark" aria-hidden="true">
        <img src="/gladron_core_logo.png" alt="" width="112" height="81" />
      </div>
      <span className="core-splash-name" aria-hidden="true">
        Gladron <span>Core</span>
      </span>
      <div role="status" aria-label={ready ? "Session ready" : "Loading session"} className="core-splash-status">
        <span aria-hidden="true" className="core-splash-signal" />
        {ready ? "Core connected" : "Connecting to Gladron Core..."}
      </div>
      {ready && (
        <button
          type="button"
          data-testid="startup-splash-overlay"
          aria-label="Skip Gladron Core startup splash"
          onClick={onDismiss}
          className="absolute inset-0 cursor-pointer border-0 bg-transparent"
        />
      )}
    </div>
  );
}
