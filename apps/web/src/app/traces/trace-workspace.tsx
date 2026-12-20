"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";

import { Button } from "@/components/ui/button";
import { Card, Input } from "@/components/ui/fields";
import {
  ApiError, currentSession, defaultFilters, isTraceStatus, signIn, signOut,
  type Session, type TraceFilters,
} from "@/lib/trace-api";

import { TraceExplorer } from "./trace-explorer";

const filterKey = "noinxtraceTraceFilters";
const logoutKey = "noinxtraceLogoutPending";

function restoreFilters(): TraceFilters {
  const value = window.history.state?.[filterKey];
  return {
    status: isTraceStatus(value?.status) ? value.status : defaultFilters.status,
    days: value?.days === 1 || value?.days === 7 ? value.days : defaultFilters.days,
  };
}

function saveFilters(filters: TraceFilters = defaultFilters) {
  // Preserve Next.js routing state. Store only the two fixed filter choices.
  const { status, days } = filters;
  window.history.replaceState({ ...window.history.state, [filterKey]: { status, days } }, "");
}

function pendingLogout(value?: boolean) {
  try {
    if (value === true) window.sessionStorage.setItem(logoutKey, "1");
    if (value === false) window.sessionStorage.removeItem(logoutKey);
    return window.sessionStorage.getItem(logoutKey) === "1";
  } catch {
    return false;
  }
}

type Scope = {
  session: Session;
  projectId: string;
  controller: AbortController;
  filters: TraceFilters;
  deadline: number;
};

type View =
  | { kind: "checking" | "unavailable" | "signing-out" | "logout-failed" | "locked" }
  | { kind: "sign-in"; message?: string; pending?: boolean }
  | { kind: "ready"; scope: Scope };

function SignInForm({ message, pending, submit }: {
  message?: string;
  pending?: boolean;
  submit: (username: string, password: string) => void;
}) {
  const username = useRef<HTMLInputElement>(null);
  const password = useRef<HTMLInputElement>(null);

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || !username.current || !password.current) return;
    const value = password.current.value;
    password.current.value = "";
    submit(username.current.value, value);
  }

  return (
    <Card className="session-card" aria-labelledby="sign-in-title">
      <h2 id="sign-in-title">Sign in</h2>
      <form method="post" className="session-form" onSubmit={handleSubmit}>
        <label>Username<Input ref={username} autoComplete="username" required maxLength={256} /></label>
        <label>Password<Input ref={password} type="password" autoComplete="current-password" required maxLength={1024} /></label>
        {message && <p role="alert">{message}</p>}
        <Button type="submit" disabled={pending}>{pending ? "Signing in…" : "Sign in"}</Button>
      </form>
    </Card>
  );
}

function loginMessage(error: unknown): string {
  if (error instanceof ApiError && error.status === 401) return "Username or password was incorrect.";
  if (error instanceof ApiError && error.status === 429) return "Too many sign-in attempts. Try again later.";
  return "Couldn't sign in. Try again.";
}

function idleDeadline(session: Session, startedAt: number, freshLogin = false) {
  // NT-06 may coalesce last-seen updates for 30 seconds. Use the earliest
  // possible idle deadline for a read so an idle page hides conservatively.
  return startedAt + Math.max(1, session.idle_timeout_seconds - (freshLogin ? 0 : 30)) * 1000;
}

export function TraceWorkspace() {
  const [view, setView] = useState<View>({ kind: "checking" });
  const scopeRef = useRef<Scope | null>(null);
  const sessionRequest = useRef<AbortController | null>(null);
  const expiryTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const logoutInProgress = useRef(false);
  const logoutProof = useRef<string | null>(null);
  const sessionChanges = useRef<BroadcastChannel | null>(null);

  const clearScope = useCallback(() => {
    scopeRef.current?.controller.abort();
    scopeRef.current = null;
    clearTimeout(expiryTimer.current);
  }, []);

  const expire = useCallback((scope: Scope) => {
    if (scopeRef.current !== scope) return;
    clearScope();
    saveFilters();
    setView({ kind: "sign-in", message: "Your session expired. Sign in again." });
  }, [clearScope]);

  const armExpiry = useCallback((scope: Scope) => {
    clearTimeout(expiryTimer.current);
    expiryTimer.current = setTimeout(() => expire(scope), Math.max(0, scope.deadline - Date.now()));
  }, [expire]);

  const acceptRead = useCallback((scope: Scope, startedAt: number) => {
    if (scopeRef.current !== scope) return false;
    if (Date.now() >= scope.deadline) {
      expire(scope);
      return false;
    }
    scope.deadline = Math.min(Date.parse(scope.session.expires_at),
      Math.max(scope.deadline, idleDeadline(scope.session, startedAt)));
    armExpiry(scope);
    return true;
  }, [armExpiry, expire]);

  const activate = useCallback((session: Session, startedAt: number, freshLogin: boolean) => {
    clearScope();
    const scope: Scope = {
      session,
      projectId: session.memberships[0]?.project_id ?? "",
      controller: new AbortController(),
      filters: restoreFilters(),
      deadline: Math.min(Date.parse(session.expires_at), idleDeadline(session, startedAt, freshLogin)),
    };
    scopeRef.current = scope;
    if (Date.now() >= scope.deadline) {
      expire(scope);
      return;
    }
    armExpiry(scope);
    setView({ kind: "ready", scope });
  }, [armExpiry, clearScope, expire]);

  const authorize = useCallback(async (credentials?: { username: string; password: string }) => {
    sessionRequest.current?.abort();
    const controller = new AbortController();
    sessionRequest.current = controller;
    setView(credentials ? { kind: "sign-in", pending: true } : { kind: "checking" });
    const startedAt = Date.now();
    try {
      const session = credentials
        ? await signIn(credentials.username, credentials.password, controller.signal)
        : await currentSession(controller.signal);
      if (controller.signal.aborted) return;
      if (credentials) sessionChanges.current?.postMessage("changed");
      activate(session, startedAt, Boolean(credentials));
    } catch (error) {
      if (controller.signal.aborted) return;
      if (credentials) {
        setView({ kind: "sign-in", message: loginMessage(error) });
      } else if (error instanceof ApiError && error.status === 401) {
        saveFilters();
        setView({ kind: "sign-in" });
      } else {
        setView({ kind: "unavailable" });
      }
    } finally {
      if (sessionRequest.current === controller) sessionRequest.current = null;
    }
  }, [activate]);

  useEffect(() => {
    const channel = new BroadcastChannel("noinxtrace-session");
    sessionChanges.current = channel;
    channel.onmessage = () => {
      sessionRequest.current?.abort();
      clearScope();
      saveFilters();
      logoutProof.current = null;
      if (!logoutInProgress.current) {
        pendingLogout(false);
        setView({ kind: "sign-in", message: "Session changed in another tab. Sign in again." });
      }
    };

    function checkSession() {
      if (logoutInProgress.current || pendingLogout()) {
        if (!logoutInProgress.current) setView({ kind: "locked" });
      } else {
        void authorize();
      }
    }

    function hidePage() {
      // Remove the private DOM before a browser can keep a back/forward snapshot.
      sessionRequest.current?.abort();
      clearScope();
      logoutProof.current = null;
      if (!logoutInProgress.current && !pendingLogout()) {
        flushSync(() => setView({ kind: "checking" }));
      }
    }

    function restorePage(event: PageTransitionEvent) {
      if (event.persisted) checkSession();
    }

    function checkExpiry() {
      const scope = scopeRef.current;
      if (scope && Date.now() >= scope.deadline) expire(scope);
    }

    checkSession();
    window.addEventListener("pagehide", hidePage);
    window.addEventListener("pageshow", restorePage);
    document.addEventListener("visibilitychange", checkExpiry);
    return () => {
      channel.close();
      sessionChanges.current = null;
      sessionRequest.current?.abort();
      clearScope();
      window.removeEventListener("pagehide", hidePage);
      window.removeEventListener("pageshow", restorePage);
      document.removeEventListener("visibilitychange", checkExpiry);
    };
  }, [authorize, clearScope, expire]);

  function selectProject(projectId: string) {
    const scope = scopeRef.current;
    if (!scope || scope.projectId === projectId
      || !scope.session.memberships.some((project) => project.project_id === projectId)) return;
    if (Date.now() >= scope.deadline) {
      expire(scope);
      return;
    }
    clearScope();
    saveFilters();
    const next = { ...scope, projectId, controller: new AbortController(), filters: defaultFilters };
    scopeRef.current = next;
    armExpiry(next);
    setView({ kind: "ready", scope: next });
  }

  async function logout() {
    if (logoutInProgress.current) return;
    const csrfToken = scopeRef.current?.session.csrf_token ?? logoutProof.current;
    if (!csrfToken) return;
    logoutProof.current = csrfToken;
    clearScope();
    saveFilters();
    pendingLogout(true);
    sessionChanges.current?.postMessage("changed");
    logoutInProgress.current = true;
    setView({ kind: "signing-out" });
    const { signal } = new AbortController();
    try {
      await signOut(csrfToken, signal);
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) {
        if (error instanceof ApiError && error.status === 403) logoutProof.current = null;
        setView({ kind: logoutProof.current ? "logout-failed" : "locked" });
        return;
      }
    } finally {
      logoutInProgress.current = false;
    }
    pendingLogout(false);
    logoutProof.current = null;
    setView({ kind: "sign-in" });
  }

  const scope = view.kind === "ready" ? view.scope : null;

  return (
    <>
      <div className="page-heading">
        <div><h1>Trace explorer</h1></div>
        {scope && <Button variant="outline" onClick={() => void logout()}>Sign out</Button>}
      </div>
      {view.kind === "checking" && <p role="status">Checking session…</p>}
      {view.kind === "signing-out" && <p role="status">Signing out…</p>}
      {view.kind === "sign-in" && (
        <SignInForm message={view.message} pending={view.pending}
          submit={(username, password) => void authorize({ username, password })} />
      )}
      {view.kind === "unavailable" && (
        <Card className="session-card">
          <p role="alert">Couldn't check your session.</p>
          <Button onClick={() => void authorize()}>Retry</Button>
        </Card>
      )}
      {view.kind === "logout-failed" && (
        <Card className="session-card">
          <p role="alert">Couldn't confirm sign-out. Retry to end your server session.</p>
          <Button onClick={() => void logout()}>Retry sign-out</Button>
        </Card>
      )}
      {view.kind === "locked" && (
        <Card className="session-card">
          <p role="alert">Sign-out was interrupted. Check the current session before signing out again.</p>
          <Button onClick={() => { pendingLogout(false); void authorize(); }}>Check current session</Button>
        </Card>
      )}
      {scope && (scope.projectId ? (
        <>
          <label className="project-field">
            Project
            <select className="state-select" value={scope.projectId}
              onChange={(event) => selectProject(event.currentTarget.value)}>
              {scope.session.memberships.map(({ project_id, name }) => (
                <option key={project_id} value={project_id}>{name}</option>
              ))}
            </select>
          </label>
          <TraceExplorer key={scope.projectId} projectId={scope.projectId}
            initialFilters={scope.filters} onFilters={saveFilters}
            scopeSignal={scope.controller.signal} onExpired={() => expire(scope)}
            onRead={(startedAt) => acceptRead(scope, startedAt)}
            onReloadSession={() => { clearScope(); void authorize(); }} />
        </>
      ) : (
        <Card className="session-card">
          <h2>No project access</h2>
          <p>Ask a project administrator to add you to a project.</p>
        </Card>
      ))}
    </>
  );
}
