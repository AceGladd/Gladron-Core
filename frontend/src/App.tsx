import { flushSync } from "react-dom";
import { Skeleton } from "./components/ui/primitives";
/**
 * Gladron v2 dual-panel application shell (<150 lines).
 * Routes between StartupSplash, Panel 1 (Gladron Brain Studio), and lazy Panel 2 (Gladron Core).
 */

import { Suspense, lazy, useEffect } from "react";
import type { ReactElement } from "react";

import { MiniWidget, SettingsModal } from "./components/settings/SettingsModal";
import { StartupSplash } from "./components/ui/StartupSplash";
import { BrainStudioApp } from "./panels/brain/BrainStudioApp";
import { useSessionStore } from "./store/session";
import { useSettingsStore } from "./store/settings";
import { useShellStore } from "./store/useShellStore";

const LazyClassicCoreApp = lazy(async () => {
  const mod = await import("./panels/core/ClassicCoreApp");
  return { default: mod.ClassicCoreApp };
});

function CoreFallback(): ReactElement {
  return (
    <div
      className="flex h-screen items-center justify-center bg-background text-xs text-muted"
      data-testid="core-panel-loading"
    >
      <Skeleton label="Loading Gladron Core inspector…" />
    </div>
  );
}

export function App(): ReactElement {
  const sessionStatus = useSessionStore((s) => s.status);
  const bootstrap = useSessionStore((s) => s.bootstrap);
  const connectStream = useSessionStore((s) => s.connectStream);
  const theme = useSettingsStore((s) => s.theme);

  const activePanel = useShellStore((s) => s.activePanel);
  const rememberChoice = useShellStore((s) => s.rememberChoice);
  const settingsOpen = useShellStore((s) => s.settingsOpen);
  const setActivePanel = useShellStore((s) => s.setActivePanel);
  const setDefaultPanel = useShellStore((s) => s.setDefaultPanel);
  const setRememberChoice = useShellStore((s) => s.setRememberChoice);
  const openSettings = useShellStore((s) => s.openSettings);
  const closeSettings = useShellStore((s) => s.closeSettings);

  const isMiniRoute =
    typeof window !== "undefined" && window.location.pathname === "/mini";

  useEffect(() => {
    document.documentElement.dataset["theme"] = theme;
  }, [theme]);

  useEffect(() => {
    if (isMiniRoute) return;
    void bootstrap().catch(() => undefined);
  }, [isMiniRoute, bootstrap]);

  useEffect(() => {
    if (isMiniRoute || sessionStatus !== "ready") return;
    void connectStream().catch(() => undefined);
  }, [isMiniRoute, sessionStatus, connectStream]);

  if (isMiniRoute) {
    return <MiniWidget projectId="default" />;
  }

  const ready = sessionStatus === "ready";

  const navigate = (panel: "splash" | "brain" | "core"): void => {
    if (document.startViewTransition && window.matchMedia("(prefers-reduced-motion: no-preference)").matches) {
      document.startViewTransition(() => flushSync(() => setActivePanel(panel)));
    } else {
      setActivePanel(panel);
    }
  };

  const handleSelectPanel = (panel: "brain" | "core"): void => {
    setDefaultPanel(panel);
    navigate(panel);
  };

  return (
    <>
      {activePanel === "splash" ? (
        <StartupSplash
          ready={ready}
          rememberChoice={rememberChoice}
          onToggleRemember={setRememberChoice}
          onSelectPanel={handleSelectPanel}
        />
      ) : activePanel === "brain" ? (
        <BrainStudioApp
          onGoHome={() => navigate("splash")}
          onSwitchToCore={() => navigate("core")}
          onOpenSettings={openSettings}
        />
      ) : (
        <Suspense fallback={<CoreFallback />}>
          <LazyClassicCoreApp
            onGoHome={() => navigate("splash")}
            onSwitchToBrain={() => navigate("brain")}
            onOpenSettings={openSettings}
          />
        </Suspense>
      )}

      {settingsOpen && (
        <SettingsModal
          open={settingsOpen}
          onClose={closeSettings}
          studioMode="v2"
        />
      )}
    </>
  );
}
