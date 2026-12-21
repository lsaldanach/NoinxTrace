import type { ProjectMembership, SpanSummary } from "./trace-api";

/** Explain why a span cannot be replayed. The server remains the authority; this only informs. */
export function replayUnavailableReason(span: SpanSummary, role: ProjectMembership["role"]): string | null {
  if (role === "viewer") return "Replay needs an operator or admin role in this project.";
  if (span.kind !== "model") {
    return `Replay supports model spans only. This is a ${span.kind} span.`;
  }
  if (span.input === null) return "The producer did not report whether this span's input was captured, so there is no content to replay.";
  if (span.input.state === "omitted") return "This span's input was omitted by the capture policy, so there is no content to replay.";
  if (span.input.state === "masked") return "This span's input is masked, so there is no content to replay.";
  return null;
}

export function formatMinorUnits(currency: string, units: number): string {
  // The replay route prices in USD cents. Show any other currency without guessing its exponent.
  return currency === "USD" ? `USD ${(units / 100).toFixed(2)}` : `${units} minor units (${currency})`;
}

export function formatDuration(ns: number): string {
  if (ns >= 1_000_000_000) return `${(ns / 1_000_000_000).toLocaleString("en-US", { maximumFractionDigits: 3 })} s`;
  if (ns >= 1_000_000) return `${(ns / 1_000_000).toLocaleString("en-US", { maximumFractionDigits: 3 })} ms`;
  return `${ns.toLocaleString("en-US")} ns`;
}
