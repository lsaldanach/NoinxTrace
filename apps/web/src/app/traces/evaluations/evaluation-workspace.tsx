"use client";

import { useEffect, useState } from "react";
import { flushSync } from "react-dom";

import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/fields";
import { isLogoutStorageEvent, pendingLogout } from "@/lib/pending-logout";
import { ApiError, currentSession, type ProjectMembership } from "@/lib/trace-api";

import { EvaluationReview, type ReviewAccess } from "./evaluation-review";

const messages = {
  unavailable: "Couldn't check your session.",
  "signed-out": "Sign in from the trace explorer to review evaluations.",
  expired: "Your session expired. Sign in again.",
  changed: "Session changed in another tab. Check your session again.",
  locked: "Sign-out is pending. Return to traces to finish signing out.",
};

type SessionView =
  | { kind: "checking" | keyof typeof messages }
  | { kind: "ready"; projects: ProjectMembership[]; access: ReviewAccess };

export function EvaluationWorkspace() {
  const [view, setView] = useState<SessionView>({ kind: "checking" });
  const [attempt, setAttempt] = useState(0);
  const [projectId, setProjectId] = useState("");

  useEffect(() => {
    let owner: AbortController | null = null;
    let expiry: ReturnType<typeof setTimeout>;
    let deadline = 0;

    function leave(kind: keyof typeof messages | "checking") {
      owner?.abort();
      owner = null;
      clearTimeout(expiry);
      setProjectId("");
      setView({ kind });
    }

    async function authorize() {
      if (pendingLogout()) return leave("locked");
      leave("checking");
      const controller = new AbortController();
      owner = controller;
      const startedAt = Date.now();
      try {
        const session = await currentSession(controller.signal);
        if (controller.signal.aborted) return;
        if (pendingLogout()) return leave("locked");
        const absolute = Date.parse(session.expires_at);
        // Successful reads can coalesce last-seen updates for up to 30 seconds.
        const idleMs = Math.max(1, session.idle_timeout_seconds - 30) * 1000;
        const arm = () => {
          clearTimeout(expiry);
          expiry = setTimeout(() => leave("expired"), Math.max(0, deadline - Date.now()));
        };
        const active = () => {
          if (controller.signal.aborted) return false;
          if (pendingLogout()) { leave("locked"); return false; }
          if (Date.now() >= deadline) { leave("expired"); return false; }
          return true;
        };
        deadline = Math.min(absolute, startedAt + idleMs);
        if (!active()) return;
        arm();
        setProjectId(session.memberships[0]?.project_id ?? "");
        setView({
          kind: "ready",
          projects: session.memberships,
          access: {
            signal: controller.signal,
            active,
            touch(readAt) {
              if (!active()) return false;
              deadline = Math.min(absolute, Math.max(deadline, readAt + idleMs));
              arm();
              return true;
            },
            expire() { if (!controller.signal.aborted) leave("expired"); },
          },
        });
      } catch (error) {
        if (!controller.signal.aborted) leave(error instanceof ApiError && error.status === 401 ? "signed-out" : "unavailable");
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
    function hide() { flushSync(() => leave("checking")); }
    function restore(event: PageTransitionEvent) { if (event.persisted) void authorize(); }
    function checkExpiry() {
      if (owner && pendingLogout()) leave("locked");
      else if (owner && deadline && Date.now() >= deadline) leave("expired");
    }
    void authorize();
    window.addEventListener("storage", storageChanged);
    window.addEventListener("pagehide", hide);
    window.addEventListener("pageshow", restore);
    document.addEventListener("visibilitychange", checkExpiry);
    return () => {
      owner?.abort();
      clearTimeout(expiry);
      channel.close();
      window.removeEventListener("storage", storageChanged);
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("pageshow", restore);
      document.removeEventListener("visibilitychange", checkExpiry);
    };
  }, [attempt]);

  return (
    <>
      <div className="page-heading"><h1>Evaluation review</h1></div>
      {view.kind === "checking" && <p role="status">Checking session…</p>}
      {view.kind !== "checking" && view.kind !== "ready" && (
        <Card className="session-card">
          <p role="alert">{messages[view.kind]}</p>
          {(view.kind === "unavailable" || view.kind === "changed") && (
            <Button onClick={() => setAttempt((value) => value + 1)}>Check session</Button>
          )}
          <a className="replay-back" href="/traces">Back to traces</a>
        </Card>
      )}
      {view.kind === "ready" && (projectId ? (
        <EvaluationReview access={view.access} projectId={projectId} projects={view.projects} selectProject={setProjectId} />
      ) : <p role="status">This session has no projects available for review.</p>)}
    </>
  );
}
