import { useSyncExternalStore } from "react";

// Per-device viewer preferences (Settings › Preferences).
const MINIMAP_KEY = "imagen.viewer.minimap";
const listeners = new Set<() => void>();

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => void listeners.delete(listener);
};

// The position map shown in a corner of the viewer while zoomed. On by default.
const readMinimap = () => localStorage.getItem(MINIMAP_KEY) !== "0";

export function useViewerMinimap(): [boolean, (on: boolean) => void] {
  const on = useSyncExternalStore(subscribe, readMinimap);
  const set = (next: boolean) => {
    localStorage.setItem(MINIMAP_KEY, next ? "1" : "0");
    listeners.forEach((listener) => listener());
  };
  return [on, set];
}
