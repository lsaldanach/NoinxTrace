export type TraceStatus = "success" | "error";

export type Trace = {
  id: string;
  operation: string;
  service: string;
  status: TraceStatus;
  durationMs: number;
  tokens: number;
  spans: number;
  startedAt: string;
  failure?: string;
};

const operations = [
  { operation: "chat.completion", service: "support-agent", spans: 5 },
  { operation: "knowledge.retrieve", service: "retrieval-pipeline", spans: 3 },
  { operation: "agent.run", service: "support-agent", spans: 8 },
  { operation: "document.summarize", service: "content-agent", spans: 4 },
  { operation: "tool.lookup_order", service: "support-agent", spans: 2 },
  { operation: "embedding.create", service: "retrieval-pipeline", spans: 2 },
];

export const activity = [5, 8, 6, 12, 9, 7, 16, 12, 18, 14, 19, 15].map(
  (total, hour) => ({ total, hour, errors: [0, 0, 1, 0, 1, 0, 2, 1, 1, 0, 2, 1][hour] }),
);

export const traces: Trace[] = activity.flatMap(({ total, hour, errors }) =>
  Array.from({ length: total }, (_, index): Trace => {
    const operation = operations[(hour * 2 + index) % operations.length];
    const minute = Math.floor(index * 59 / total);
    const serial = hour * 20 + index + 1;
    const failed = index < errors;

    return {
      ...operation,
      id: "tr_" + (2654435761n * BigInt(serial)).toString(16).padStart(12, "0"),
      status: failed ? "error" : "success",
      durationMs: failed ? 2800 + ((serial * 137) % 1200) : 75 + ((serial * 173) % 2150),
      tokens: failed ? 0 : 72 + ((serial * 67) % 1890),
      startedAt: `2026-12-17T${String(hour + 8).padStart(2, "0")}:${String(minute).padStart(2, "0")}:00Z`,
      failure: failed ? "The simulated provider exceeded its deadline." : undefined,
    };
  }),
).reverse();

const formatter = new Intl.NumberFormat("en-US");
const timeFormatter = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "UTC" });

export function formatCount(count: number) {
  return formatter.format(count);
}

export function formatDuration(ms: number) {
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;
}

export function formatTime(timestamp: string) {
  return timeFormatter.format(new Date(timestamp));
}
