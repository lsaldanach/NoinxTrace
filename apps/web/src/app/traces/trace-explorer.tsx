"use client";

import { Activity, ArrowUpRight, X } from "lucide-react";
import { useCallback, useEffect, useEffectEvent, useId, useRef, useState } from "react";

import { SpanInspector } from "@/components/SpanInspector";
import { TraceCosts, type MetricsState } from "@/components/TraceCosts";
import { TraceGraph } from "@/components/TraceGraph";
import { TraceTimeline } from "@/components/TraceTimeline";
import { LoadingResults } from "@/components/result-states";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/fields";
import {
  ApiError, defaultFilters, getTraceMetrics, inspectTrace, isTraceStatus, listTraces, traceStatuses,
  type SearchHit, type TraceDetail, type TraceFilters,
} from "@/lib/trace-api";

import { SearchForm, SearchResults } from "./trace-search";

type Access = {
  projectId: string;
  scopeSignal: AbortSignal;
  onExpired: () => void;
  onRead: (startedAt: number) => boolean;
  onDenied: () => void;
};

type ExplorerProps = Omit<Access, "onDenied"> & {
  csrfToken: string;
  initialFilters: TraceFilters;
  onFilters: (filters: TraceFilters) => void;
  onReloadSession: () => void;
};

type Page<T> = { kind: "loading" | "failed" | "invalid" } | { kind: "ready"; data: T };

function useRead<T>(
  access: Access, revision: readonly (string | null)[] | number, load: (signal: AbortSignal) => Promise<T>,
  onLoaded?: (data: T) => void,
) {
  const [page, setPage] = useState<Page<T>>({ kind: "loading" });
  const request = useEffectEvent(load);
  // Callbacks may change identity on every render. Keep them out of the effect
  // dependencies so a parent re-render never aborts and repeats a read.
  const accepted = useEffectEvent(access.onRead);
  const loaded = useEffectEvent((data: T) => onLoaded?.(data));
  const expired = useEffectEvent(access.onExpired);
  const denied = useEffectEvent(access.onDenied);
  const { scopeSignal } = access;

  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([scopeSignal, controller.signal]);
    const startedAt = Date.now();
    async function read() {
      try {
        const data = await request(signal);
        if (!signal.aborted && accepted(startedAt)) {
          loaded(data);
          setPage({ kind: "ready", data });
        }
      } catch (error) {
        if (signal.aborted) return;
        const status = error instanceof ApiError ? error.status : 0;
        if (status === 401) expired();
        else if (status === 403 || status === 404) denied();
        else setPage({ kind: status === 400 ? "invalid" : "failed" });
      }
    }
    void read();
    return () => controller.abort();
  }, [revision, scopeSignal]);
  return [page, setPage] as const;
}

function usePage<T extends { next_cursor: string | null }>(
  access: Access, load: (cursor: string | null, signal: AbortSignal) => Promise<T>,
  onLoaded?: (data: T) => void,
) {
  const [cursors, setCursors] = useState<(string | null)[]>([null]);
  const [page, setPage] = useRead(access, cursors, (signal) => load(cursors.at(-1) ?? null, signal), onLoaded);

  function go(next: (string | null)[]) {
    setPage({ kind: "loading" });
    setCursors(next);
  }

  const next = page.kind === "ready" ? page.data.next_cursor : null;
  const pagination = (
    <div className="trace-pagination">
      <Button variant="outline" disabled={cursors.length === 1}
        onClick={() => go(cursors.slice(0, -1))}>Previous</Button>
      <span aria-live="polite">Page {cursors.length}</span>
      <Button variant="outline" disabled={!next} onClick={() => go([...cursors, next])}>Next</Button>
    </div>
  );
  const failure = (
    <div className="result-state">
      {page.kind === "invalid" ? (
        <>
          <p role="alert">This page is no longer available.</p>
          <Button onClick={() => go([null])}>Start over</Button>
        </>
      ) : (
        <>
          <p role="alert">Couldn't load this page.</p>
          <Button onClick={() => go([...cursors])}>Retry</Button>
        </>
      )}
    </div>
  );
  return { page, pagination, failure, refresh: () => go([...cursors]) };
}

function TraceSpans({ projectId, data, observedMissing, selectedId, wantedId, onSelect, metrics, onRetryMetrics }: {
  projectId: string;
  data: TraceDetail;
  observedMissing: ReadonlyMap<string, string>;
  selectedId: string | undefined;
  wantedId: string | undefined;
  onSelect: (spanId: string) => void;
  metrics: MetricsState;
  onRetryMetrics: () => void;
}) {
  const inspectorId = useId();
  const { trace, spans } = data;
  const selected = spans.find((span) => span.span_id === selectedId) ?? spans[0];
  const parent = spans.find((span) => span.span_id === selected?.parent_span_id);
  const lateParents = new Set(spans.filter((span) => !span.parent_missing
    && observedMissing.get(span.span_id) === span.parent_span_id).map((span) => span.span_id));

  return (
    <>
      {!trace.graph_checked ? <p className="waterfall-caption">Span relationships were not checked for this trace.</p>
        : trace.partial && <p className="waterfall-note">Some span relationships are incomplete.</p>}
      {selected && wantedId && selectedId === wantedId && selected.span_id !== wantedId
        && <p className="waterfall-note">The matching span is not on this page. Use Next or Previous to find it.</p>}
      {selected ? (
        <div className="trace-detail-grid">
          <TraceTimeline spans={spans} startedAt={trace.started_at} selectedId={selected.span_id}
            lateParents={lateParents} inspectorId={inspectorId} onSelect={onSelect} />
          <SpanInspector key={selected.span_id} id={inspectorId} span={selected} parent={parent}
            lateParent={lateParents.has(selected.span_id)}
            replayHref={`/traces/replay?${new URLSearchParams({ project: projectId, trace: trace.trace_id, span: selected.span_id })}`} />
        </div>
      ) : <p role="status">No spans on this page.</p>}
      <div className="trace-detail-grid">
        {selected && <TraceGraph spans={spans} selectedId={selected.span_id} onSelect={onSelect}
          headingId={`${inspectorId}-graph`} />}
        <TraceCosts id={`${inspectorId}-costs`} selected={selected} metrics={metrics} onRetry={onRetryMetrics} />
      </div>
    </>
  );
}

function TraceDialog({ access, traceId, spanId, close }: {
  access: Access; traceId: string; spanId?: string; close: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const [selectedId, setSelectedId] = useState(spanId);
  const [observedMissing, setObservedMissing] = useState<ReadonlyMap<string, string>>(() => new Map());
  const { page, pagination, failure, refresh } = usePage(access, (cursor, signal) =>
    inspectTrace(access.projectId, traceId, cursor, signal), rememberMissing);
  const [metricsRevision, setMetricsRevision] = useState(0);
  const [metrics, setMetrics] = useRead(access, metricsRevision, (signal) =>
    getTraceMetrics(access.projectId, traceId, signal));

  function refreshMetrics() {
    setMetrics({ kind: "loading" });
    setMetricsRevision((revision) => revision + 1);
  }

  function rememberMissing({ spans }: TraceDetail) {
    const missing = new Map<string, string>();
    for (const span of spans) {
      if (span.parent_missing && span.parent_span_id !== null) missing.set(span.span_id, span.parent_span_id);
    }
    if (missing.size) setObservedMissing((previous) => {
      const recent = new Map(previous);
      for (const [spanId, parentId] of missing) {
        recent.delete(spanId);
        recent.set(spanId, parentId);
      }
      // Keep a bounded history within this dialog, even while paging through long traces.
      return new Map(Array.from(recent).slice(-100));
    });
  }

  useEffect(() => {
    dialog.current?.showModal();
  }, []);

  useEffect(() => {
    if (page.kind !== "loading" && (document.activeElement === document.body || document.activeElement === dialog.current)) {
      heading.current?.focus();
    }
  }, [page.kind]);

  return (
    <dialog ref={dialog} className="trace-dialog waterfall-dialog" aria-labelledby="detail-title" onClose={close}>
      <div className="dialog-body">
        <div className="dialog-header">
          <h2 id="detail-title" ref={heading} tabIndex={-1}>Trace details</h2>
          <Button variant="ghost" aria-label="Close" onClick={() => dialog.current?.close()}>
            <X aria-hidden="true" />
          </Button>
        </div>
        <p className="break-all font-mono text-xs">{traceId}</p>
        {page.kind === "loading" ? <p role="status">Loading spans…</p> : page.kind === "ready" ? (
          <>
            <div className="waterfall-toolbar">
              <p>{page.data.trace.span_count} spans · {page.data.trace.error_count} errors</p>
              <Button variant="outline" onClick={() => { refresh(); refreshMetrics(); }}>Refresh spans</Button>
            </div>
            <TraceSpans projectId={access.projectId} data={page.data} observedMissing={observedMissing} selectedId={selectedId} wantedId={spanId} onSelect={setSelectedId}
              metrics={metrics.kind === "ready" ? metrics : { kind: metrics.kind === "loading" ? "loading" : "failed" }}
              onRetryMetrics={refreshMetrics} />
            {pagination}
          </>
        ) : failure}
      </div>
    </dialog>
  );
}

function TraceList({ access, filters, reset }: { access: Access; filters: TraceFilters; reset: () => void }) {
  const [anchor] = useState(Date.now);
  const [selected, setSelected] = useState<string>();
  const { page, pagination, failure } = usePage(access, (cursor, signal) =>
    listTraces(access.projectId, filters, anchor, cursor, signal));
  if (page.kind === "loading") return <LoadingResults />;
  if (page.kind !== "ready") return failure;
  const filtered = filters.status || filters.days !== defaultFilters.days;

  return (
    <>
      {page.data.traces.length ? (
        <table className="trace-table">
          <thead>
            <tr>
              <th scope="col" aria-sort="descending">Trace · Started (UTC)</th>
              <th scope="col">Spans</th>
              <th scope="col">Errors</th>
              <th scope="col" className="wide-cell">Known input tokens</th>
              <th scope="col" className="wide-cell">Known output tokens</th>
            </tr>
          </thead>
          <tbody>
            {page.data.traces.map((trace) => (
              <tr key={trace.trace_id}>
                <td>
                  <button className="trace-open" type="button" onClick={() => setSelected(trace.trace_id)}>
                    <span className="trace-operation-icon"><Activity size={16} aria-hidden="true" /></span>
                    <span>
                      <strong className="font-mono">{trace.trace_id}</strong>
                      <small><time dateTime={trace.started_at}>{trace.started_at.slice(0, 19).replace("T", " ")}</time></small>
                    </span>
                    <ArrowUpRight size={14} className="trace-arrow" aria-hidden="true" />
                  </button>
                </td>
                <td>{trace.span_count}</td>
                <td>{trace.error_count}</td>
                <td className="wide-cell">{trace.input_tokens}</td>
                <td className="wide-cell">{trace.output_tokens}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <div className="result-state">
          <h3 role="status">{filtered ? "No matching traces" : "No traces in this time range"}</h3>
          {filtered && <Button variant="outline" onClick={reset}>Reset filters</Button>}
        </div>
      )}
      {pagination}
      {selected && <TraceDialog access={access} traceId={selected} close={() => setSelected(undefined)} />}
    </>
  );
}

export function TraceExplorer({ csrfToken, initialFilters, onFilters, onReloadSession, ...scope }: ExplorerProps) {
  const [filters, setFilters] = useState(initialFilters);
  const [denied, setDenied] = useState(false);
  const denyAccess = useCallback(() => setDenied(true), []);
  // Private terms live only here, in memory, until cleared or this scope unmounts.
  const [search, setSearch] = useState<{ terms: string[]; submission: number }>();
  const [hit, setHit] = useState<SearchHit>();

  function apply(next: TraceFilters) {
    onFilters(next);
    setFilters(next);
  }

  if (denied) return (
    <Card className="session-card">
      <p role="alert">Project or trace unavailable. Check your project access.</p>
      <Button onClick={onReloadSession}>Refresh access</Button>
    </Card>
  );

  return (
    <Card className="trace-card" aria-labelledby="results-title">
      <div className="trace-card-heading">
        <h2 id="results-title">{search ? "Search results" : "Recent traces"}</h2>
        <div className="table-filters">
          <select className="state-select" aria-label="Filter by span status" value={filters.status}
            onChange={(event) => {
              const status = event.currentTarget.value;
              if (status === "" || isTraceStatus(status)) apply({ ...filters, status });
            }}>
            <option value="">All span statuses</option>
            {traceStatuses.map((status) => <option key={status} value={status}>{status}</option>)}
          </select>
          <select className="state-select" aria-label="Time range" value={filters.days}
            onChange={(event) => {
              const days = Number(event.currentTarget.value);
              if (days === 1 || days === 7 || days === 31) apply({ ...filters, days });
            }}>
            <option value="1">Last 24 hours</option>
            <option value="7">Last 7 days</option>
            <option value="31">Last 31 days</option>
          </select>
        </div>
      </div>
      <SearchForm searching={Boolean(search)} onClear={() => setSearch(undefined)}
        onSearch={(terms) => setSearch((previous) => ({ terms, submission: (previous?.submission ?? 0) + 1 }))} />
      {search ? (
        <SearchResults key={`${search.submission}-${filters.days}`} {...scope} csrfToken={csrfToken}
          terms={search.terms} days={filters.days} onDenied={denyAccess} onOpen={setHit} />
      ) : (
        <TraceList key={`${filters.status}-${filters.days}`} access={{ ...scope, onDenied: denyAccess }}
          filters={filters} reset={() => apply(defaultFilters)} />
      )}
      {search && hit && <TraceDialog access={{ ...scope, onDenied: denyAccess }} traceId={hit.trace_id}
        spanId={hit.span_id} close={() => setHit(undefined)} />}
    </Card>
  );
}
