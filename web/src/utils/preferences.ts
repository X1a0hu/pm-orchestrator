// Storage may be disabled in embedded browsers or full in a private session.
// The workbench can still use the current in-memory preferences.
export function readPreference(key: string) {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function savePreference(key: string, value: string) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Persistence is optional.
  }
}
