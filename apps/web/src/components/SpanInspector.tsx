import type { CaptureState, SpanSummary } from "@/lib/trace-api";

const captureLabels: Record<CaptureState, string> = {
  captured: "Captured",
  masked: "Masked",
  omitted: "Omitted",
  truncated: "Truncated",
};

function captureLabel(capture: SpanSummary["input"]) {
  return capture === null ? "Missing capture state" : captureLabels[capture.state];
}

export function SpanInspector({ id, span, parent, lateParent, replayHref }: {
  id: string;
  span: SpanSummary;
  parent: SpanSummary | undefined;
  lateParent: boolean;
  replayHref?: string;
}) {
  const tool = span.kind === "tool";

  return (
    <section className="span-inspector" id={id} aria-labelledby={`${id}-title`}>
      <h3 id={`${id}-title`}>Span inspector</h3>
      <p className="inspector-name"><bdi>{span.name}</bdi></p>
      <p className="waterfall-caption">Started at <time dateTime={span.started_at}>{span.started_at}</time></p>
      {span.parent_missing ? <p className="waterfall-note">Missing parent. The parent span may arrive late.</p>
        : span.parent_span_id && <p className="waterfall-caption">{lateParent ? "Parent arrived late" : "Parent"} · <bdi>{parent?.name ?? span.parent_span_id}</bdi></p>}
      <details>
        <summary>Status <span className={`status-badge ${span.status}`}>{span.status}</span></summary>
        <dl>
          <div><dt>Kind</dt><dd><bdi>{span.kind}</bdi></dd></div>
          {span.error?.class && <div><dt>Error class</dt><dd><bdi>{span.error.class}</bdi></dd></div>}
          {span.error?.code && <div><dt>Error code</dt><dd><bdi>{span.error.code}</bdi></dd></div>}
          {span.status === "error" && !span.error?.class && !span.error?.code && (
            <div><dt>Error details</dt><dd>Missing</dd></div>
          )}
        </dl>
      </details>
      <details>
        <summary>{tool ? "Tool arguments and result" : "Messages"}</summary>
        <dl>
          <div><dt>{tool ? "Arguments" : "Input"}</dt><dd>{captureLabel(span.input)}</dd></div>
          <div><dt>{tool ? "Result" : "Output"}</dt><dd>{captureLabel(span.output)}</dd></div>
          <div><dt>Capture policy version</dt><dd>{span.capture_policy_version}</dd></div>
        </dl>
        <p className="waterfall-caption">The trace API exposes capture states only. Projects with capture encryption have no text search or replay.</p>
      </details>
      <details>
        <summary>Usage</summary>
        <dl>
          <div><dt>Input tokens</dt><dd>{span.input_tokens?.toLocaleString("en-US") ?? "Missing"}</dd></div>
          <div><dt>Output tokens</dt><dd>{span.output_tokens?.toLocaleString("en-US") ?? "Missing"}</dd></div>
          {span.provider !== null && <div><dt>Provider</dt><dd><bdi>{span.provider}</bdi></dd></div>}
          {span.model !== null && <div><dt>Model</dt><dd><bdi>{span.model}</bdi></dd></div>}
        </dl>
      </details>
      {span.events?.length ? (
        <details>
          <summary>Events ({span.events.length})</summary>
          <ul className="inspector-events">
            {span.events.map((event, index) => (
              <li key={index}><bdi>{event.name}</bdi> <span>+{event.offset_ns.toLocaleString("en-US")} ns</span></li>
            ))}
          </ul>
        </details>
      ) : null}
      {replayHref && (
        <p className="replay-link">
          {/* A button, not a link: the inspector renders no anchors next to captured text. */}
          <button type="button" onClick={() => {
            // Navigate only to the replay page, whatever the caller passed.
            if (replayHref.startsWith("/traces/replay?")) window.location.assign(replayHref);
          }}>Replay with edits</button>
          <span className="waterfall-caption"> Opens a separate page. The source span is never changed.</span>
        </p>
      )}
    </section>
  );
}
