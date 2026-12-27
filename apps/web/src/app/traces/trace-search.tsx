"use client";

import { Activity, ArrowUpRight } from "lucide-react";
import { useEffect, useEffectEvent, useId, useRef, useState, type FormEvent } from "react";

import { VisibleBidi } from "@/components/VisibleBidi";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/fields";
import {
  ApiError, searchTermsProblem, searchTraces,
  type SearchHit, type SearchQuery, type TraceFilters,
} from "@/lib/trace-api";

const fieldLabels = { input: "Prompt (input)", output: "Response (output)" } as const;

/** The terms stay in this field and in component state. Nothing else may hold them. */
export function SearchForm({ searching, onSearch, onClear }: {
  searching: boolean;
  onSearch: (terms: string[]) => void;
  onClear: () => void;
}) {
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const [problem, setProblem] = useState<string | null>(null);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const terms = (input.current?.value ?? "").split(",").map((term) => term.trim()).filter(Boolean);
    const next = searchTermsProblem(terms);
    setProblem(next);
    if (next) input.current?.focus();
    else onSearch(terms);
  }

  function clear() {
    if (input.current) input.current.value = "";
    input.current?.focus();
    setProblem(null);
    onClear();
  }

  return (
    <form method="post" role="search" className="search-form" onSubmit={submit}>
      <label htmlFor={id}>Search prompts and responses</label>
      <div className="search-controls">
        <Input ref={input} id={id} type="search" autoComplete="off" autoCapitalize="off" spellCheck={false}
          aria-invalid={problem !== null} aria-describedby={`${id}-help${problem ? ` ${id}-problem` : ""}`} />
        <Button type="submit">Search</Button>
        {searching && <Button type="button" variant="outline" onClick={clear}>Clear search</Button>}
      </div>
      <p id={`${id}-help`} className="waterfall-caption">
        Separate terms with commas. All must match. The time range applies; the span status filter does not.
      </p>
      {problem && <p id={`${id}-problem`} className="search-problem" role="alert">{problem}</p>}
    </form>
  );
}

type Results = { hits: SearchHit[]; next: string | null };
type Problem = "unavailable" | "busy" | "rejected" | "failed";

export function SearchResults({ projectId, csrfToken, terms, days, scopeSignal, onRead, onExpired, onDenied, onOpen }: {
  projectId: string;
  csrfToken: string;
  terms: string[];
  days: TraceFilters["days"];
  scopeSignal: AbortSignal;
  onRead: (startedAt: number) => boolean;
  onExpired: () => void;
  onDenied: () => void;
  onOpen: (hit: SearchHit) => void;
}) {
  const [query] = useState<SearchQuery>(() => ({ terms, days, anchor: Date.now() }));
  const [wanted, setWanted] = useState<{ cursor: string | null }>({ cursor: null });
  const [results, setResults] = useState<Results>();
  const [state, setState] = useState<"loading" | "ready" | Problem>("loading");

  const list = useRef<HTMLUListElement>(null);
  // Index of the first hit that "Load more" will add. Focus moves to it.
  const appended = useRef<number>(undefined);

  const read = useEffectEvent(async (cursor: string | null, signal: AbortSignal) => {
    const startedAt = Date.now();
    try {
      const page = await searchTraces(projectId, csrfToken, query, cursor, signal);
      if (signal.aborted || !onRead(startedAt)) return;
      // A span indexed again between two pages must not appear twice.
      setResults((previous) => {
        const earlier = cursor === null ? [] : previous?.hits ?? [];
        const seen = new Set(earlier.map((hit) => hit.span_id));
        return { hits: [...earlier, ...page.hits.filter((hit) => !seen.has(hit.span_id))], next: page.next_cursor };
      });
      setState("ready");
    } catch (error) {
      if (signal.aborted) return;
      const status = error instanceof ApiError ? error.status : 0;
      if (status === 401) onExpired();
      else if (status === 403) onDenied();
      else if (status === 404) {
        // Search may have been turned off, which also removes the searchable text.
        setResults(undefined);
        setState("unavailable");
      } else setState(status === 429 ? "busy" : status === 400 ? "rejected" : "failed");
    }
  });

  useEffect(() => {
    const controller = new AbortController();
    void read(wanted.cursor, AbortSignal.any([scopeSignal, controller.signal]));
    return () => controller.abort();
  }, [wanted, scopeSignal]);

  useEffect(() => {
    if (appended.current === undefined) return;
    list.current?.querySelectorAll("button")[appended.current]?.focus();
    appended.current = undefined;
  }, [results]);

  function loadMore(cursor: string) {
    if (state === "loading") return;
    appended.current = results?.hits.length;
    setState("loading");
    setWanted({ cursor });
  }

  const count = results?.hits.length ?? 0;
  const problem = state === "loading" || state === "ready" ? null : state;
  const announcement = state === "loading" ? "Searching…" : problem ? ""
    : count === 0 ? "No results" : `${count} matching ${count === 1 ? "span" : "spans"} shown`;

  return (
    <>
      <p className="search-status" role="status">{announcement}</p>
      {state === "ready" && count === 0 && (
        <p className="search-note">Only text captured after search was enabled for the project can be found.</p>
      )}
      {count > 0 && (
        <ul ref={list} className="search-hits">
          {results?.hits.map((hit) => (
            <li key={hit.span_id}>
              <button className="trace-open search-hit-title" type="button" onClick={() => onOpen(hit)}>
                <span className="trace-operation-icon"><Activity size={16} aria-hidden="true" /></span>
                <span>
                  <strong className="font-mono">{hit.trace_id}</strong>
                  <small><time dateTime={hit.started_at}>{hit.started_at.slice(0, 19).replace("T", " ")}</time> UTC · span {hit.span_id}</small>
                </span>
                <ArrowUpRight size={14} className="trace-arrow" aria-hidden="true" />
              </button>
              {hit.matches.map(({ field, snippet }) => (
                <div key={field}>
                  <p className="search-field">{fieldLabels[field]}</p>
                  <p className="search-snippet" dir="auto"><VisibleBidi text={snippet} /></p>
                </div>
              ))}
            </li>
          ))}
        </ul>
      )}
      {results?.next && !problem && (
        <div className="trace-pagination">
          <Button variant="outline" aria-disabled={state === "loading"}
            onClick={() => loadMore(results.next!)}>Load more</Button>
        </div>
      )}
      {problem && (
        <div className="result-state">
          {problem === "unavailable" ? (
            <>
              <p role="alert">Search is not available here. It needs an operator or administrator role and a project where an
                administrator has enabled search, on the API host, with this command:</p>
              <code className="search-command">python -m app.cli set-search --project-id {projectId} --enable</code>
            </>
          ) : (
            <p role="alert">{problem === "busy" ? "Search is busy for this project. Try again shortly."
              : problem === "failed" ? "Couldn't search."
              : wanted.cursor === null ? "The search was not accepted. Use words made of letters or digits."
              : "This page is no longer available. Search again."}</p>
          )}
          {(problem === "busy" || problem === "failed") && (
            <Button onClick={() => { setState("loading"); setWanted({ ...wanted }); }}>Retry</Button>
          )}
        </div>
      )}
    </>
  );
}
