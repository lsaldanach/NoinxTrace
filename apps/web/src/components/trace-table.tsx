"use client";

import { Activity, ArrowDown, ArrowUpRight, ChevronLeft, ChevronRight, Search, X } from "lucide-react";
import { useRef, useState } from "react";

import { EmptyResults } from "@/components/result-states";
import { Button } from "@/components/ui/button";
import { Card, Input } from "@/components/ui/fields";
import { formatCount, formatDuration, formatTime, type Trace, type TraceStatus } from "@/lib/traces";

const PAGE_SIZE = 7;

function StatusBadge({ status }: { status: TraceStatus }) {
  return <span className={`status-badge ${status}`}>{status === "success" ? "Success" : "Error"}</span>;
}

export function TraceTable({ traces }: { traces: Trace[] }) {
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState<TraceStatus | "all">("all");
  const [page, setPage] = useState(0);
  const [selected, setSelected] = useState<Trace>();
  const dialog = useRef<HTMLDialogElement>(null);
  const searchField = useRef<HTMLInputElement>(null);
  const query = search.trim().toLowerCase();
  const matching = traces.filter((trace) => (
    (status === "all" || trace.status === status)
    && [trace.operation, trace.service, trace.id].some((field) => field.toLowerCase().includes(query))
  ));
  const first = page * PAGE_SIZE;
  const visible = matching.slice(first, first + PAGE_SIZE);

  function resetFilters() {
    setSearch("");
    setStatus("all");
    setPage(0);
  }

  return (
    <Card className="trace-card" aria-labelledby="results-title">
      <div className="trace-card-heading">
        <div><h2 id="results-title">Recent traces</h2><p>Search and inspect the sample requests.</p></div>
        <div className="table-filters">
          <div className="trace-search">
            <Search size={16} aria-hidden="true" />
            <Input ref={searchField} type="search" aria-label="Search traces" placeholder="Search traces…" value={search} onChange={(event) => {
              setSearch(event.target.value);
              setPage(0);
            }} />
          </div>
          <select className="state-select" aria-label="Filter by status" value={status} onChange={(event) => {
            const value = event.currentTarget.value;
            if (value === "all" || value === "success" || value === "error") {
              setStatus(value);
              setPage(0);
            }
          }}>
            <option value="all">All statuses</option>
            <option value="success">Success</option>
            <option value="error">Error</option>
          </select>
        </div>
      </div>

      {visible.length ? (
        <table className="trace-table">
          <thead><tr><th scope="col">Operation</th><th scope="col">Status</th><th scope="col">Duration</th><th scope="col" className="wide-cell">Tokens</th><th scope="col" className="wide-cell" aria-sort="descending"><span>Started <ArrowDown size={12} aria-hidden="true" /></span></th></tr></thead>
          <tbody>
            {visible.map((trace) => (
              <tr key={trace.id}>
                <td>
                  <button type="button" className="trace-open" onClick={() => {
                    setSelected(trace);
                    dialog.current?.showModal();
                  }}>
                    <span className="trace-operation-icon"><Activity size={16} aria-hidden="true" /></span>
                    <span className="sr-only">Inspect </span>
                    <span><strong><bdi>{trace.operation}</bdi></strong><small><bdi>{trace.service}</bdi></small></span>
                    <span className="sr-only">{trace.id}</span>
                    <ArrowUpRight size={13} className="trace-arrow" aria-hidden="true" />
                  </button>
                </td>
                <td><StatusBadge status={trace.status} /></td>
                <td>{formatDuration(trace.durationMs)}</td>
                <td className="wide-cell">{formatCount(trace.tokens)}</td>
                <td className="wide-cell"><time dateTime={trace.startedAt}>{formatTime(trace.startedAt)} UTC</time></td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <EmptyResults filtered={traces.length > 0} action={traces.length ? <Button variant="outline" onClick={() => {
          resetFilters();
          searchField.current?.focus();
        }}>Reset filters</Button> : undefined} />
      )}

      <div className="trace-pagination">
        <p role="status">
          {matching.length ? `Showing ${formatCount(first + 1)}–${formatCount(first + visible.length)} of ${formatCount(matching.length)} traces` : "0 traces"}
        </p>
        <div className="pagination-controls" role="group" aria-label="Trace pages">
          <Button variant="outline" className="square-button" aria-label="Previous page" disabled={page === 0} onClick={() => setPage(page - 1)}><ChevronLeft aria-hidden="true" /></Button>
          <Button variant="outline" className="square-button" aria-label="Next page" disabled={first + PAGE_SIZE >= matching.length} onClick={() => setPage(page + 1)}><ChevronRight aria-hidden="true" /></Button>
        </div>
      </div>

      <dialog className="trace-dialog" ref={dialog} aria-labelledby="trace-dialog-title">
        <div className="dialog-body">
          <div className="dialog-header">
            <div>
              <p>Trace details</p>
              <h2 id="trace-dialog-title"><bdi>{selected?.operation}</bdi></h2>
            </div>
            <form method="dialog">
              <Button type="submit" variant="ghost" className="square-button" aria-label="Close trace details" autoFocus><X aria-hidden="true" /></Button>
            </form>
          </div>
          {selected && (
            <>
              <dl className="trace-description">
                <div><dt>Trace ID</dt><dd><code>{selected.id}</code></dd></div>
                <div><dt>Status</dt><dd><StatusBadge status={selected.status} /></dd></div>
                <div><dt>Service</dt><dd><bdi>{selected.service}</bdi></dd></div>
                <div><dt>Duration</dt><dd>{formatDuration(selected.durationMs)}</dd></div>
                <div><dt>Started</dt><dd>{formatTime(selected.startedAt)} UTC</dd></div>
                <div><dt>Spans</dt><dd>{selected.spans}</dd></div>
                <div><dt>Tokens</dt><dd>{formatCount(selected.tokens)}</dd></div>
              </dl>
              {selected.failure && <p className="dialog-error" dir="auto">{selected.failure}</p>}
            </>
          )}
        </div>
      </dialog>
    </Card>
  );
}
