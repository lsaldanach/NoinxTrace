const legacyKey = "noinxtraceLogoutPending";
const prefix = `${legacyKey}:`;
type State = "active" | "unlocked" | "interrupted";
const memory = new Map<string, { state: State; stored: boolean }>();

function newKey() {
  return prefix + crypto.getRandomValues(new Uint32Array(4)).join("-");
}

function mark(key: string, state: State) {
  const marker = { state, stored: false };
  memory.set(key, marker);
  try {
    localStorage.setItem(key, state);
    marker.stored = true;
  } catch {
    // Keep the in-memory mark when storage is blocked.
  }
}

function remove(key: string) {
  try {
    localStorage.removeItem(key);
  } catch {
    // If a persisted key is readable but cannot be removed, it still blocks reads.
  }
  memory.delete(key);
}

export function pendingLogoutKeys() {
  try {
    if (sessionStorage.getItem(legacyKey) === "1") {
      sessionStorage.removeItem(legacyKey);
      mark(newKey(), "interrupted");
    }
  } catch {
    // The previous per-tab storage may also be unavailable.
  }
  try {
    const keys = new Set(Object.keys(localStorage).filter((key) => key.startsWith(prefix)));
    for (const [key, marker] of memory) {
      if (!marker.stored) keys.add(key);
      else if (!keys.has(key)) memory.delete(key);
    }
    return [...keys];
  } catch {
    return [...memory.keys()];
  }
}

export function pendingLogout() {
  return pendingLogoutKeys().length > 0;
}

export function isLogoutStorageEvent(event: StorageEvent) {
  return event.key === null || event.key.startsWith(prefix);
}

function markerState(key: string) {
  const marker = memory.get(key);
  try {
    return marker && !marker.stored ? marker.state : localStorage.getItem(key);
  } catch {
    return marker?.state;
  }
}

// Clear only the observed attempts. A held lock means a DELETE is still in flight.
export async function clearPendingLogouts(keys: readonly string[]) {
  for (const key of keys) {
    try {
      if (navigator.locks) {
        await navigator.locks.request(key, { ifAvailable: true }, (lock) => {
          if (lock && markerState(key) !== "unlocked") remove(key);
        });
        continue;
      }
    } catch {
      // Locks can be denied by browser storage settings.
    }
    if (markerState(key) === "interrupted") remove(key);
  }
}

export async function trackLogout(signOut: () => Promise<void>) {
  const earlier = pendingLogoutKeys();
  const key = newKey();
  let started = false;
  async function run(state: "active" | "unlocked") {
    started = true;
    mark(key, state);
    try {
      await signOut();
      remove(key);
    } catch (error) {
      mark(key, "interrupted");
      throw error;
    }
  }
  try {
    if (navigator.locks) await navigator.locks.request(key, () => run("active"));
    else await run("unlocked");
  } catch (error) {
    if (started) throw error;
    await run("unlocked");
  }
  await clearPendingLogouts(earlier);
}
