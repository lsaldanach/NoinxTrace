import { PromptDiff } from "@/components/PromptDiff";
import { VisibleBidi } from "@/components/VisibleBidi";
import { formatDuration, formatMinorUnits } from "@/lib/replay-view";
import type { ReplayPreview, ReplayStatus, SpanSummary } from "@/lib/trace-api";

const unavailable = (reason: string) => <span className="replay-missing">Not available. {reason}</span>;

function tokens(value: number | null) {
  return value === null ? "Missing" : value.toLocaleString("en-US");
}

/** Original and replay values side by side. The source span is read-only here. */
export function ReplayCompare({ id, span, preview, status, provider, model }: {
  id: string;
  span: SpanSummary;
  preview: ReplayPreview;
  status: ReplayStatus;
  provider: string;
  model: string;
}) {
  const { result } = status;
  if (!result) return null;

  return (
    <section className="replay-compare" aria-labelledby={`${id}-title`}>
      <h3 id={`${id}-title`}>Original and replay</h3>
      <PromptDiff id={`${id}-diff`} before={preview.diff.before} after={result.prompt} />
      <div className="replay-columns">
        <section aria-labelledby={`${id}-original`}>
          <h4 id={`${id}-original`}>Original (unchanged)</h4>
          <dl>
            <div><dt>Output</dt><dd>{unavailable("The trace API exposes capture states only.")}</dd></div>
            <div><dt>Provider and model</dt><dd><bdi><VisibleBidi text={span.provider ?? "Missing"} /></bdi> / <bdi><VisibleBidi text={span.model ?? "Missing"} /></bdi></dd></div>
            <div><dt>Latency</dt><dd>{formatDuration(span.duration_ns)}</dd></div>
            <div><dt>Usage</dt><dd>{tokens(span.input_tokens)} in · {tokens(span.output_tokens)} out</dd></div>
            <div><dt>Cost</dt><dd>{unavailable("The trace API reports no per-span cost.")}</dd></div>
          </dl>
        </section>
        <section aria-labelledby={`${id}-replay`}>
          <h4 id={`${id}-replay`}>Replay</h4>
          <dl>
            <div>
              <dt>Output</dt>
              <dd>
                {result.output === null ? unavailable("The server withheld the output.")
                  : <pre className="replay-output" dir="auto" tabIndex={0}><VisibleBidi text={result.output} /></pre>}
              </dd>
            </div>
            <div><dt>Provider and model</dt><dd><bdi><VisibleBidi text={provider} /></bdi> / <bdi><VisibleBidi text={model} /></bdi></dd></div>
            <div><dt>Latency</dt><dd>{unavailable("The replay API does not report latency.")}</dd></div>
            <div><dt>Usage</dt><dd>{tokens(result.input_tokens)} in · {tokens(result.output_tokens)} out</dd></div>
            <div>
              <dt>Cost</dt>
              <dd>
                {status.actual_minor_units === null ? unavailable("The settled cost was not reported.")
                  : `${formatMinorUnits(status.currency, status.actual_minor_units)} (ceiling ${formatMinorUnits(status.currency, status.ceiling_minor_units)})`}
              </dd>
            </div>
          </dl>
        </section>
      </div>
    </section>
  );
}
