"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { VisibleBidi } from "@/components/VisibleBidi";
import { readEvaluationRuns, type EvaluationRun } from "@/lib/evaluation-api";
import { ApiError } from "@/lib/trace-api";

import type { ReviewAccess } from "./evaluation-review";

const scopeError = "Recent runs are unavailable for this project.";
const loadError = "Couldn't read recent runs.";
const stateLabels: Record<Exclude<EvaluationRun["state"], "completed">, string> = {
  queued: "Queued", running: "Running", error: "Infrastructure error", cancelled: "Cancelled",
};
const createdFormat = new Intl.DateTimeFormat("en-GB", { dateStyle: "medium", timeStyle: "short" });

type Listing = {
  runs: EvaluationRun[];
  nextCursor: string | null;
  loading: boolean;
  failure: { message: string; cursor: string | null } | null;
};
const loading: Listing = { runs: [], nextCursor: null, loading: true, failure: null };

function verdict(run: EvaluationRun) {
  if (run.state !== "completed") return stateLabels[run.state];
  return run.outcome === "passed" ? "Passed" : "Regressed";
}

export function RecentRuns({ access, projectId, selected, onOpen }: {
  access: ReviewAccess;
  projectId: string;
  selected: string | null;
  onOpen: (run: EvaluationRun) => void;
}) {
  const [listing, setListing] = useState(loading);
  const current = useRef<AbortController | null>(null);
  const list = useRef<HTMLUListElement>(null);
  const focusIndex = useRef<number | null>(null);

  const load = useCallback((cursor: string | null) => {
    if (!access.active()) return;
    current.current?.abort();
    const owner = new AbortController();
    current.current = owner;
    const signal = AbortSignal.any([owner.signal, access.signal]);
    const startedAt = Date.now();
    // A first page replaces the list. Later pages keep what is already shown.
    setListing((shown) => cursor === null ? loading : { ...shown, loading: true, failure: null });
    readEvaluationRuns(projectId, cursor, signal).then((page) => {
      if (signal.aborted || !access.touch(startedAt)) return;
      setListing((shown) => {
        const kept = cursor === null ? [] : shown.runs;
        const seen = new Set(kept.map((run) => run.runId));
        return {
          runs: [...kept, ...page.runs.filter((run) => !seen.has(run.runId))],
          nextCursor: page.nextCursor, loading: false, failure: null,
        };
      });
    }, (error: unknown) => {
      if (signal.aborted) return;
      const status = error instanceof ApiError ? error.status : 0;
      if (status === 401) access.expire();
      else if (access.active()) {
        const message = status === 403 || status === 404 ? scopeError : loadError;
        setListing((shown) => ({ ...shown, loading: false, failure: { message, cursor } }));
      }
    });
  }, [access, projectId]);

  useEffect(() => {
    load(null);
    return () => current.current?.abort();
  }, [load]);

  // The last page removes the button that loaded it, so move on to the new rows.
  useEffect(() => {
    if (listing.loading || focusIndex.current === null) return;
    if (!listing.failure && listing.nextCursor === null) {
      list.current?.querySelectorAll("button")[focusIndex.current]?.focus();
    }
    focusIndex.current = null;
  }, [listing]);

  const { runs, nextCursor, failure } = listing;
  return (
    <section className="review-runs" aria-labelledby="recent-runs" aria-busy={listing.loading}>
      <div className="review-runs-heading">
        <h3 id="recent-runs">Recent runs</h3>
        <Button variant="outline" onClick={() => load(null)}>Refresh list</Button>
      </div>
      {runs.length > 0 && (
        <ul ref={list}>
          {runs.map((run) => (
            <li key={run.runId}>
              <button type="button" aria-current={run.runId === selected ? "true" : undefined} onClick={() => onOpen(run)}>
                <strong><bdi><VisibleBidi text={run.label} /></bdi></strong>
                <span>{verdict(run)}{run.counts && ` · ${run.counts.pass}/${run.expectedCases} passed`}</span>
                <span className="review-run-meta">
                  <time dateTime={run.createdAt}>{createdFormat.format(new Date(run.createdAt))}</time> · Run {run.runId.slice(0, 8)}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {listing.loading && <p role="status">Loading runs…</p>}
      {!listing.loading && !failure && runs.length === 0 && <p role="status">No evaluation runs in this project yet.</p>}
      {failure && (
        <>
          <p role="alert" className="replay-notice error">{failure.message}</p>
          <div><Button variant="outline" onClick={() => load(failure.cursor)}>Retry list</Button></div>
        </>
      )}
      {!failure && nextCursor !== null && (
        <div>
          <Button variant="outline" aria-disabled={listing.loading} onClick={() => {
            if (listing.loading) return;
            focusIndex.current = runs.length;
            load(nextCursor);
          }}>Load more runs</Button>
        </div>
      )}
    </section>
  );
}
