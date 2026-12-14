/** localStorage that never throws (private windows, blocked storage). */
export const LAST_WORKSPACE_KEY = "haltwatch.lastWorkspace";
export const THEME_KEY = "haltwatch.theme";

export function readStorage(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function writeStorage(key: string, value: string | null): void {
  try {
    if (value === null) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, value);
  } catch {
    // Storage is unavailable; the preference just isn't remembered.
  }
}
