// What setup and Settings > General ask of the desktop shell: a folder picker, start at login, the app's version.
// In a plain browser (`npm run dev`) each answers "not available", so the screens still render.
import { getVersion } from "@tauri-apps/api/app";
import { disable, enable, isEnabled } from "@tauri-apps/plugin-autostart";
import { open } from "@tauri-apps/plugin-dialog";
import { inApp, restartEngine } from "./engine";

/** The system's folder picker; null when cancelled or outside the app (the path field is typed into instead). */
export async function chooseFolder(title: string, start?: string | null): Promise<string | null> {
  if (!inApp) return null;
  const picked = await open({ directory: true, multiple: false, title, defaultPath: start || undefined });
  return typeof picked === "string" ? picked : null;
}

/** Whether the app starts at login; null where that cannot be known (a browser, or the system refused). */
export async function startsAtLogin(): Promise<boolean | null> {
  if (!inApp) return null;
  try {
    return await isEnabled();
  } catch {
    return null;
  }
}

/** Switch start at login; returns the state afterwards. The app then starts hidden in the tray (`--hidden`). */
export async function setStartAtLogin(on: boolean): Promise<boolean | null> {
  if (!inApp) return null;
  await (on ? enable() : disable());
  return startsAtLogin();
}

export async function appVersion(): Promise<string | null> {
  if (!inApp) return null;
  try {
    return await getVersion();
  } catch {
    return null;
  }
}

/** Restart the engine so a changed notes folder takes effect, then load the window again. */
export async function restartForVault(): Promise<void> {
  await restartEngine();
  location.reload();
}

export { inApp };
