const logoutKey = "noinxtraceLogoutPending";

/**
 * Shared marker for an interrupted sign-out. While it is set, no view may rely on the cookie
 * session. Read it with no argument, set it with `true` and clear it with `false`.
 */
export function pendingLogout(value?: boolean): boolean {
  try {
    if (value === true) window.sessionStorage.setItem(logoutKey, "1");
    if (value === false) window.sessionStorage.removeItem(logoutKey);
    return window.sessionStorage.getItem(logoutKey) === "1";
  } catch {
    return false;
  }
}
