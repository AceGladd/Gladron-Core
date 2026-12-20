import { create } from "zustand";

export type PanelId = "splash" | "brain" | "core";

interface ShellState {
  activePanel: PanelId;
  defaultPanel: "brain" | "core";
  rememberChoice: boolean;
  settingsOpen: boolean;
  setActivePanel: (panel: PanelId) => void;
  setDefaultPanel: (panel: "brain" | "core") => void;
  setRememberChoice: (remember: boolean) => void;
  openSettings: () => void;
  closeSettings: () => void;
}

export const useShellStore = create<ShellState>((set) => ({
  activePanel: "splash",
  defaultPanel: "brain",
  rememberChoice: false,
  settingsOpen: false,
  setActivePanel: (panel) => set({ activePanel: panel }),
  setDefaultPanel: (panel) => set({ defaultPanel: panel }),
  setRememberChoice: (remember) => set({ rememberChoice: remember }),
  openSettings: () => set({ settingsOpen: true }),
  closeSettings: () => set({ settingsOpen: false }),
}));
