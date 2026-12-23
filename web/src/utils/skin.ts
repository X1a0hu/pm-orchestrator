import { readPreference, savePreference } from "./preferences";

const storageKey = "pm-orch-skin";
export const skinNames = {
  midnight: "深色",
  daylight: "浅色",
  classic: "经典蓝",
  system: "跟随系统",
} as const;
export type Skin = keyof typeof skinNames;

export function readSkin(): Skin {
  const saved = readPreference(storageKey);
  return saved && Object.hasOwn(skinNames, saved) ? saved as Skin : "midnight";
}

export function applySkin(skin: Skin) {
  // Preserve the preference even when the OS changes the effective palette.
  savePreference(storageKey, skin);
  const root = document.documentElement;
  if (skin !== "system") {
    root.dataset.skin = skin;
    return;
  }
  const light = window.matchMedia("(prefers-color-scheme: light)");
  const update = () => { root.dataset.skin = light.matches ? "daylight" : "midnight"; };
  update();
  light.addEventListener("change", update);
  return () => light.removeEventListener("change", update);
}
