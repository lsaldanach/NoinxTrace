"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";

import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/fields";
import { isLogoutStorageEvent, pendingLogout } from "@/lib/pending-logout";
import {
  ApiError, currentSession, inspectTrace, type ProjectMembership, type Session, type SpanSummary,
} from "@/lib/trace-api";

import { ReplayPanel, type ReplayAccess } from "./replay-panel";

const uuidPattern = /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/;
const maxPages = 20;

type Target = { projectId: string; traceId: string; spanId: string };
type View =
  | { kind: "checking" | "unavailable" | "no-access" | "signed-out" | "expired" | "changed" | "locked" }
  | { kind: "ready"; access: ReplayAccess };

function idleDeadline(session: Session, startedAt: number, freshLogin: boolean) {
  // Reads can coalesce last-seen updates for 30 seconds, so hide conservatively.
  return startedAt + Math.max(1, session.idle_timeout_seconds - (freshLogin ? 0 : 30)) * 1000;
}

type Located =
  | { kind: "loading" }
  | { kind: "failed" }
  | { kind: "missing" }
  | { kind: "ready"; span: SpanSummary };

function SpanLoader({ access, spanId }: { access: ReplayAccess; spanId: string }) {
  const [attempt, setAttempt] = useState(0);
  const [located, setLocated] = useState<Located>({ kind: "loading" });
  const { projectId, traceId, scopeSignal, touch, expire } = access;

  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([scopeSignal, controller.signal]);
    async function find() {
      try {
        let cursor: string | null = null;
        // Bound the search: a trace page holds at most 100 spans.
        for (let page = 0; page < maxPages; page++) {
          const startedAt = Date.now();
          const detail = await inspectTrace(projectId, traceId, cursor, signal);
          if (signal.aborted || !touch(startedAt)) return;
          const span = detail.spans.find((item) => item.span_id === spanId);
          if (span) return setLocated({ kind: "ready", span });
          if (!detail.next_cursor) break;
          cursor = detail.next_cursor;
        }
        setLocated({ kind: "missing" });
      } catch (error) {
        if (signal.aborted) return;
        const status = error instanceof ApiError ? error.status : 0;
        if (status === 401) expire();
        else setLocated({ kind: status === 403 || status === 404 ? "missing" : "failed" });
      }
    }
    void find();
    return () => controller.abort();
  }, [projectId, traceId, spanId, scopeSignal, touch, expire, attempt]);

  if (located.kind === "loading") return <p role="status">Loading span…</p>;
  if (located.kind === "missing") {
    return (
      <Card className="session-card">
        <h2>Span unavailable</h2>
        <p role="alert">This span was not found in the trace, or you do not have access to it.</p>
      </Card>
    );
  }
  if (located.kind === "failed") {
    return (
      <Card className="session-card">
        <p role="alert">Couldn't load the span.</p>
        <Button onClick={() => { setLocated({ kind: "loading" }); setAttempt((value) => value + 1); }}>Retry</Button>
      </Card>
    );
  }
  return <ReplayPanel access={access} span={located.span} />;
}

export function ReplayWorkspace({ project, trace, span }: { project?: string; trace?: string; span?: string }) {
  const target: Target | null = project && trace && span && [project, trace, span].every((value) => uuidPattern.test(value))
    ? { projectId: project, traceId: trace, spanId: span } : null;
  const [view, setView] = useState<View>({ kind: "checking" });
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  useEffect(() => {
    if (!target) return;
    const { projectId, traceId } = target;
    let controller: AbortController | null = null;
    let deadline = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let current: Session | null = null;

    function clear() {
      controller?.abort();
      controller = null;
      current = null;
      clearTimeout(timer);
    }
    function leave(kind: "expired" | "changed" | "signed-out" | "locked") {
      clear();
      setView({ kind });
    }
    function arm(owner: AbortController) {
      clearTimeout(timer);
      timer = setTimeout(() => { if (controller === owner) leave("expired"); }, Math.max(0, deadline - Date.now()));
    }
    function accept(owner: AbortController, session: Session, startedAt: number) {
      if (controller !== owner || current !== session) return false;
      if (pendingLogout()) {
        leave("locked");
        return false;
      }
      if (Date.now() >= deadline) {
        leave("expired");
        return false;
      }
      deadline = Math.min(Date.parse(session.expires_at), Math.max(deadline, idleDeadline(session, startedAt, false)));
      arm(owner);
      return true;
    }

    async function authorize() {
      clear();
      // An interrupted sign-out blocks every view until the explorer settles it.
      if (pendingLogout()) {
        setView({ kind: "locked" });
        return;
      }
      const owner = new AbortController();
      controller = owner;
      setView({ kind: "checking" });
      const startedAt = Date.now();
      try {
        const session = await currentSession(owner.signal);
        if (owner.signal.aborted) return;
        if (pendingLogout()) return leave("locked");
        const membership: ProjectMembership | undefined = session.memberships.find((item) => item.project_id === projectId);
        if (!membership) {
          clear();
          setView({ kind: "no-access" });
          return;
        }
        current = session;
        deadline = Math.min(Date.parse(session.expires_at), idleDeadline(session, startedAt, false));
        if (Date.now() >= deadline) return leave("expired");
        arm(owner);
        setView({
          kind: "ready",
          access: {
            projectId, traceId, role: membership.role, csrfToken: session.csrf_token, scopeSignal: owner.signal,
            touch: (readAt) => accept(owner, session, readAt),
            expire: () => { if (controller === owner) leave("expired"); },
          },
        });
      } catch (error) {
        if (owner.signal.aborted) return;
        clear();
        setView({ kind: error instanceof ApiError && error.status === 401 ? "signed-out" : "unavailable" });
      }
    }

    const channel = new BroadcastChannel("noinxtrace-session");
    channel.onmessage = (event) => {
      if (event.data === "changed" || event.data === "logout") {
        leave(pendingLogout() ? "locked" : event.data === "changed" ? "changed" : "signed-out");
      }
    };
    function storageChanged(event: StorageEvent) {
      if (isLogoutStorageEvent(event)) leave(pendingLogout() ? "locked" : "signed-out");
    }
    function hidePage() {
      // Remove private state before the browser can keep a back/forward snapshot.
      clear();
      flushSync(() => setView({ kind: "checking" }));
    }
    function restorePage(event: PageTransitionEvent) {
      if (event.persisted) void authorize();
    }
    function checkExpiry() {
      if (controller && pendingLogout()) leave("locked");
      else if (current && Date.now() >= deadline) leave("expired");
    }
    void authorize();
    window.addEventListener("storage", storageChanged);
    window.addEventListener("pagehide", hidePage);
    window.addEventListener("pageshow", restorePage);
    document.addEventListener("visibilitychange", checkExpiry);
    return () => {
      channel.close();
      clear();
      window.removeEventListener("storage", storageChanged);
      window.removeEventListener("pagehide", hidePage);
      window.removeEventListener("pageshow", restorePage);
      document.removeEventListener("visibilitychange", checkExpiry);
    };
    // The identifiers are the only inputs; retry re-runs the session check.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [project, trace, span, attempt]);

  return (
    <>
      <div className="page-heading">
        <div><h1>Replay a model span</h1></div>
        <a className="replay-back" href="/traces">Back to traces</a>
      </div>
      {!target && (
        <Card className="session-card">
          <p role="alert">This replay link is not valid. Open the span from the trace explorer.</p>
        </Card>
      )}
      {target && view.kind === "checking" && <p role="status">Checking session…</p>}
      {target && view.kind === "unavailable" && (
        <Card className="session-card">
          <p role="alert">Couldn't check your session.</p>
          <Button onClick={retry}>Retry</Button>
        </Card>
      )}
      {target && (view.kind === "signed-out" || view.kind === "expired" || view.kind === "changed") && (
        <Card className="session-card">
          <p role="alert">
            {view.kind === "expired" ? "Your session expired. Sign in again."
              : view.kind === "changed" ? "Session changed in another tab. Sign in again." : "Sign in to continue."}
          </p>
          <a className="replay-back" href="/traces">Go to sign in</a>
        </Card>
      )}
      {target && view.kind === "locked" && (
        <Card className="session-card">
          <p role="alert">Sign-out was interrupted. Check the current session in the trace explorer before replaying.</p>
          <a className="replay-back" href="/traces">Open trace explorer</a>
        </Card>
      )}
      {target && view.kind === "no-access" && (
        <Card className="session-card">
          <p role="alert">Project unavailable. Check your project access.</p>
          <Button onClick={retry}>Refresh access</Button>
        </Card>
      )}
      {target && view.kind === "ready" && <SpanLoader key={`${view.access.projectId}/${target.spanId}`} access={view.access} spanId={target.spanId} />}
    </>
  );
}
