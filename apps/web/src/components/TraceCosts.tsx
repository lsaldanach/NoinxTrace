import { costReasons, type SpanSummary, type SpendBucket, type TraceMetrics } from "@/lib/trace-api";

export type MetricsState = { kind: "loading" | "failed" } | { kind: "ready"; data: TraceMetrics };

const reasonLabels = {
  missing_price: "Missing pricing",
  missing_usage: "Missing usage",
  not_estimated: "No estimate recorded",
};

function formatCount(value: number | null) {
  if (value === null) return "Missing";
  const display = value.toLocaleString("en-US");
  return Number.isSafeInteger(value) ? display : `≈ ${display}`;
}

function currencyTotals(buckets: SpendBucket[]) {
  // Amounts carry 18 fractional digits. Add exact units and keep each currency separate.
  const totals = new Map<string, bigint>();
  for (const { currency, amount } of buckets) {
    const [whole, fractional = ""] = amount.split(".");
    const units = BigInt(whole + fractional.padEnd(18, "0"));
    totals.set(currency, (totals.get(currency) ?? 0n) + units);
  }
  return Array.from(totals, ([currency, units]) => {
    const digits = units.toString().padStart(19, "0");
    const amount = `${digits.slice(0, -18)}.${digits.slice(-18)}`.replace(/\.?0+$/, "");
    return { currency, amount };
  });
}

function TraceTotals({ metrics }: { metrics: TraceMetrics }) {
  const totals = currencyTotals(metrics.estimated_spend);
  return (
    <>
      <p className="waterfall-caption">Costs and token totals cover leaf model calls across the whole trace.</p>
      <dl>
        {totals.map(({ currency, amount }) => (
          <div key={currency}><dt>Estimated spend ({currency})</dt><dd>{amount}</dd></div>
        ))}
        {!totals.length && <div><dt>Estimated spend</dt><dd>No estimates</dd></div>}
        <div><dt>Leaf model calls</dt><dd>{formatCount(metrics.leaf_model_calls)}</dd></div>
        <div><dt>Known input tokens</dt><dd>{formatCount(metrics.known_input_tokens)}</dd></div>
        <div><dt>Known output tokens</dt><dd>{formatCount(metrics.known_output_tokens)}</dd></div>
        <div><dt>Calls missing input tokens</dt><dd>{formatCount(metrics.missing_input_calls)}</dd></div>
        <div><dt>Calls missing output tokens</dt><dd>{formatCount(metrics.missing_output_calls)}</dd></div>
        <div><dt>Calls with unknown cost</dt><dd>{formatCount(metrics.unknown_cost_calls)}</dd></div>
        {costReasons.map((reason) => (
          <div key={reason}><dt>{reasonLabels[reason]}</dt><dd>{formatCount(metrics.unknown_cost_by_reason[reason] ?? 0)}</dd></div>
        ))}
        <div><dt>Trace elapsed (ns)</dt><dd>{formatCount(metrics.elapsed_trace_ns_sum)}</dd></div>
        <div><dt>Summed span duration (ns)</dt><dd>{formatCount(metrics.span_duration_ns_sum)}</dd></div>
      </dl>
      {totals.length > 0 && (
        <details>
          <summary>Estimates by price version</summary>
          <ul className="trace-cost-buckets">
            {metrics.estimated_spend.map(({ currency, price_version, provider, model, amount, estimated_calls }, index) => (
              <li key={index}>
                <bdi>{provider}</bdi> / <bdi>{model}</bdi> · <bdi>{price_version}</bdi>
                <br />{currency} {amount} · {formatCount(estimated_calls)} {estimated_calls === 1 ? "call" : "calls"}
              </li>
            ))}
          </ul>
        </details>
      )}
    </>
  );
}

export function TraceCosts({ id, selected, metrics, onRetry }: {
  id: string;
  selected: SpanSummary | undefined;
  metrics: MetricsState;
  onRetry: () => void;
}) {
  return (
    <section className="trace-costs" aria-labelledby={id}>
      <h3 id={id}>Cost breakdown</h3>
      <h4>Selected span</h4>
      {selected ? (
        <>
          <p className="trace-cost-span"><bdi>{selected.name}</bdi></p>
          <dl>
            <div><dt>Provider</dt><dd><bdi>{selected.provider ?? "Missing"}</bdi></dd></div>
            <div><dt>Model</dt><dd><bdi>{selected.model ?? "Missing"}</bdi></dd></div>
            <div><dt>Input tokens</dt><dd>{formatCount(selected.input_tokens)}</dd></div>
            <div><dt>Output tokens</dt><dd>{formatCount(selected.output_tokens)}</dd></div>
            {selected.kind === "model" && (
              <>
                <div><dt>Estimated cost</dt><dd>Missing from API</dd></div>
                <div><dt>Currency</dt><dd>Missing from API</dd></div>
                <div><dt>Pricing status</dt><dd>Missing from API</dd></div>
              </>
            )}
          </dl>
        </>
      ) : <p className="waterfall-caption">No span selected.</p>}
      <h4>Trace totals</h4>
      {metrics.kind === "ready" ? <TraceTotals metrics={metrics.data} />
        : metrics.kind === "loading" ? <p role="status">Loading trace metrics…</p>
          : <p role="status">Trace metrics unavailable. <button type="button" onClick={onRetry}>Retry metrics</button></p>}
    </section>
  );
}
