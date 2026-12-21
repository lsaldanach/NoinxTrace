"use client";

import { useRef, useState, type KeyboardEvent } from "react";

import type { SpanSummary } from "@/lib/trace-api";

const milliseconds = new Intl.NumberFormat("en-US", { maximumFractionDigits: 6 });

function elapsed(ns: number) {
  return `${milliseconds.format(ns / 1_000_000)} ms`;
}

function timestampNs(timestamp: string) {
  // Date.parse keeps only milliseconds. The read API emits UTC microseconds.
  const fraction = /\.(\d{4,6})Z$/.exec(timestamp)?.[1];
  const microseconds = fraction?.slice(3).padEnd(3, "0") ?? "0";
  return BigInt(Date.parse(timestamp)) * 1_000_000n + BigInt(microseconds) * 1_000n;
}

export function TraceTimeline({ spans, startedAt, selectedId, lateParents, inspectorId, onSelect }: {
  spans: SpanSummary[];
  startedAt: string;
  selectedId: string;
  lateParents: ReadonlySet<string>;
  inspectorId: string;
  onSelect: (spanId: string) => void;
}) {
  const buttons = useRef<(HTMLButtonElement | null)[]>([]);
  const [focusIndex, setFocusIndex] = useState(() => Math.max(0, spans.findIndex((span) => span.span_id === selectedId)));
  const origin = timestampNs(startedAt);
  const rows = spans.map((span) => ({ span, offset: Number(timestampNs(span.started_at) - origin) }));
  const end = rows.reduce((max, { span, offset }) => Math.max(max, offset + span.duration_ns), 0);
  const scale = end || 1;

  function navigate(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    let target: number;
    switch (event.key) {
      case "ArrowUp": target = Math.max(0, index - 1); break;
      case "ArrowDown": target = Math.min(rows.length - 1, index + 1); break;
      case "Home": target = 0; break;
      case "End": target = rows.length - 1; break;
      default: return;
    }
    event.preventDefault();
    buttons.current[target]?.focus();
  }

  return (
    <section className="waterfall" aria-labelledby={`${inspectorId}-timeline`}>
      <h3 id={`${inspectorId}-timeline`}>Span waterfall</h3>
      <p className="waterfall-caption">Time from trace start · Scale for this page</p>
      <p className="sr-only" id={`${inspectorId}-keys`}>
        Use Up and Down, Home or End to move between spans. Press Enter or Space to inspect a span.
      </p>
      <div className="waterfall-scroll">
        <div className="waterfall-axis" aria-hidden="true">
          <span>Span</span>
          <span className="waterfall-ticks"><span>0 ms</span>{end > 0 && <span>{elapsed(end)}</span>}</span>
        </div>
        <ol aria-label="Spans" aria-describedby={`${inspectorId}-keys`}>
          {rows.map(({ span, offset }, index) => {
            const truncated = span.input?.state === "truncated" || span.output?.state === "truncated";
            const instant = span.duration_ns === 0;
            return (
              <li key={span.span_id}>
                <button type="button" className="waterfall-row" tabIndex={focusIndex === index ? 0 : -1}
                  ref={(button) => { buttons.current[index] = button; }}
                  aria-current={selectedId === span.span_id ? "true" : undefined}
                  aria-controls={inspectorId} onFocus={() => setFocusIndex(index)}
                  onKeyDown={(event) => navigate(event, index)} onClick={() => onSelect(span.span_id)}>
                  <span className="waterfall-label">
                    <strong><bdi>{span.name}</bdi></strong>
                    <span className="waterfall-meta"><bdi>{span.kind}</bdi> · {span.status}</span>
                    {span.parent_missing && <span className="waterfall-note">Missing parent</span>}
                    {lateParents.has(span.span_id) && <span className="waterfall-note">Parent arrived late</span>}
                    {truncated && <span className="waterfall-note">Truncated capture</span>}
                  </span>
                  <span className="waterfall-timing">
                    <span className="waterfall-track" aria-hidden="true">
                      <span className={instant ? "waterfall-instant" : "waterfall-bar"} data-status={span.status}
                        style={{ left: `${100 * (offset / scale)}%`, width: instant ? undefined : `${100 * (span.duration_ns / scale)}%` }} />
                    </span>
                    <span className="waterfall-meta"><span>+{elapsed(offset)}</span><span>{elapsed(span.duration_ns)}</span></span>
                  </span>
                </button>
              </li>
            );
          })}
        </ol>
      </div>
    </section>
  );
}
