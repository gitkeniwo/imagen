import { useSyncExternalStore } from "react";

// Per-device viewer preferences (Settings › Preferences).
const MINIMAP_KEY = "imagen.viewer.minimap";
const DOUBLE_CLICK_KEY = "imagen.viewer.doubleClick";
const listeners = new Set<() => void>();

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => void listeners.delete(listener);
};

const write = (key: string, value: string) => {
  localStorage.setItem(key, value);
  listeners.forEach((listener) => listener());
};

// The position map shown in a corner of the viewer while zoomed. Off by default.
const readMinimap = () => localStorage.getItem(MINIMAP_KEY) === "1";

export function useViewerMinimap(): [boolean, (on: boolean) => void] {
  const on = useSyncExternalStore(subscribe, readMinimap);
  return [on, (next) => write(MINIMAP_KEY, next ? "1" : "0")];
}

// What a double-click (double-tap) on the image does. Full screen by default.
export type DoubleClickAction = "fullscreen" | "zoom";

const readDoubleClick = (): DoubleClickAction =>
  localStorage.getItem(DOUBLE_CLICK_KEY) === "zoom" ? "zoom" : "fullscreen";

export function useViewerDoubleClick(): [DoubleClickAction, (action: DoubleClickAction) => void] {
  const action = useSyncExternalStore(subscribe, readDoubleClick);
  return [action, (next) => write(DOUBLE_CLICK_KEY, next)];
}
