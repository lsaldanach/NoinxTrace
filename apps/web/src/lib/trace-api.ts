export const traceStatuses = ["success", "error", "cancelled"] as const;
export type TraceStatus = (typeof traceStatuses)[number];

export type ProjectMembership = {
  project_id: string;
  name: string;
  role: "viewer" | "operator" | "admin";
};

export type Session = {
  csrf_token: string;
  expires_at: string;
  idle_timeout_seconds: number;
  memberships: ProjectMembership[];
};

export type TraceFilters = {
  status: TraceStatus | "";
  days: 1 | 7 | 31;
};

export const defaultFilters: TraceFilters = { status: "", days: 31 };

export type TraceSummary = {
  trace_id: string;
  started_at: string;
  span_count: number;
  error_count: number;
  input_tokens: number;
  output_tokens: number;
};

export type CaptureState = "omitted" | "masked" | "captured" | "truncated";
type Capture = { state: CaptureState };
type SpanEvent = { name: string; offset_ns: number };
type SpanError = { class?: string; code?: string };

export type SpanSummary = {
  span_id: string;
  parent_span_id: string | null;
  parent_missing: boolean;
  name: string;
  kind: string;
  status: TraceStatus;
  started_at: string;
  duration_ns: number;
  provider: string | null;
  model: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  events: SpanEvent[] | null;
  input: Capture | null;
  output: Capture | null;
  error: SpanError | null;
  capture_policy_version: number;
};

type TracePage = { traces: TraceSummary[]; next_cursor: string | null };
type DetailSummary = TraceSummary & { partial: boolean; graph_checked: boolean };
export type TraceDetail = { trace: DetailSummary; spans: SpanSummary[]; next_cursor: string | null };

export const costReasons = ["missing_price", "missing_usage", "not_estimated"] as const;
type CostReason = (typeof costReasons)[number];
export type SpendBucket = {
  currency: string;
  price_version: string;
  provider: string;
  model: string;
  estimated_calls: number;
  amount: string;
};
export type TraceMetrics = {
  trace_count: number;
  elapsed_trace_ns_sum: number;
  span_duration_ns_sum: number;
  leaf_model_calls: number;
  known_input_tokens: number | null;
  known_output_tokens: number | null;
  missing_input_calls: number;
  missing_output_calls: number;
  unknown_cost_calls: number;
  unknown_cost_by_reason: Partial<Record<CostReason, number>>;
  estimated_spend: SpendBucket[];
};

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number) {
    super("Dashboard request failed");
    this.status = status;
  }
}

async function request(
  path: string, signal: AbortSignal, options?: RequestInit, timeoutMs = 10_000,
): Promise<Response> {
  const response = await fetch(path, {
    ...options,
    signal: AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)]),
    credentials: "same-origin",
    mode: "same-origin",
    cache: "no-store",
    redirect: "error",
  });
  if (!response.ok) throw new ApiError(response.status);
  return response;
}

async function json(response: Response): Promise<unknown> {
  if (response.headers.get("content-type")?.split(";")[0].trim() !== "application/json") {
    throw new ApiError(502);
  }
  return response.json();
}

export async function readDashboardJson(path: string, signal: AbortSignal): Promise<unknown> {
  return json(await request(path, signal));
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function uuid(value: unknown): value is string {
  return typeof value === "string" && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/.test(value);
}

function count(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

export function isTraceStatus(value: unknown): value is TraceStatus {
  return traceStatuses.some((status) => status === value);
}

function timestamp(value: unknown): value is string {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function membership(value: unknown): value is ProjectMembership {
  return record(value) && uuid(value.project_id) && typeof value.name === "string"
    && (value.role === "viewer" || value.role === "operator" || value.role === "admin");
}

async function readSession(response: Response): Promise<Session> {
  const body = await json(response);
  if (!record(body) || typeof body.csrf_token !== "string" || !body.csrf_token
    || !timestamp(body.expires_at) || !count(body.idle_timeout_seconds)
    || body.idle_timeout_seconds < 1 || body.idle_timeout_seconds > 86_400
    || !Array.isArray(body.memberships) || !body.memberships.every(membership)) {
    throw new ApiError(502);
  }
  return {
    csrf_token: body.csrf_token,
    expires_at: body.expires_at,
    idle_timeout_seconds: body.idle_timeout_seconds,
    memberships: body.memberships.map(({ project_id, name, role }) => ({ project_id, name, role })),
  };
}

export async function currentSession(signal: AbortSignal) {
  return readSession(await request("/v1/session", signal));
}

export async function signIn(username: string, password: string, signal: AbortSignal) {
  return readSession(await request("/v1/session", signal, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  }));
}

export async function signOut(csrfToken: string, signal: AbortSignal) {
  const response = await request("/v1/session", signal, {
    method: "DELETE",
    headers: { "X-CSRF-Token": csrfToken },
    keepalive: true,
  });
  if (response.status !== 204) throw new ApiError(502);
}

function traceSummary(value: unknown): value is TraceSummary {
  return record(value) && uuid(value.trace_id) && timestamp(value.started_at)
    && count(value.span_count) && count(value.error_count)
    && count(value.input_tokens) && count(value.output_tokens);
}

function detailSummary(value: unknown): value is DetailSummary {
  return record(value) && typeof value.partial === "boolean" && typeof value.graph_checked === "boolean"
    && traceSummary(value);
}

function capture(value: unknown): value is Capture | null {
  return value === null || (record(value) && (value.state === "omitted" || value.state === "masked"
    || value.state === "captured" || value.state === "truncated"));
}

function spanEvent(value: unknown, duration: number): value is SpanEvent {
  return record(value) && typeof value.name === "string" && count(value.offset_ns) && value.offset_ns <= duration;
}

function spanError(value: unknown): value is SpanError | null {
  return value === null || (record(value) && (value.class === undefined || typeof value.class === "string")
    && (value.code === undefined || typeof value.code === "string"));
}

function spanSummary(value: unknown): value is SpanSummary {
  if (!record(value) || !count(value.duration_ns)) return false;
  const duration = value.duration_ns;
  return uuid(value.span_id) && (value.parent_span_id === null || uuid(value.parent_span_id))
    && typeof value.parent_missing === "boolean" && typeof value.name === "string"
    && typeof value.kind === "string" && isTraceStatus(value.status) && timestamp(value.started_at)
    && (value.provider === null || typeof value.provider === "string")
    && (value.model === null || typeof value.model === "string")
    && (value.input_tokens === null || count(value.input_tokens))
    && (value.output_tokens === null || count(value.output_tokens))
    && (value.events === null || (Array.isArray(value.events) && value.events.length <= 32
      && value.events.every((event) => spanEvent(event, duration))))
    && capture(value.input) && capture(value.output) && spanError(value.error) && count(value.capture_policy_version);
}

function projectSpan(span: SpanSummary): SpanSummary {
  const { span_id, parent_span_id, parent_missing, name, kind, status, started_at, duration_ns,
    provider, model, input_tokens, output_tokens, events, input, output, error, capture_policy_version } = span;
  // Project nested metadata too. The summary API does not grant access to capture values.
  return {
    span_id, parent_span_id, parent_missing, name, kind, status, started_at, duration_ns,
    provider, model, input_tokens, output_tokens, capture_policy_version,
    events: events?.map(({ name, offset_ns }) => ({ name, offset_ns })) ?? null,
    input: input && { state: input.state },
    output: output && { state: output.state },
    error: error && { class: error.class, code: error.code },
  };
}

function pageBody(body: unknown): body is Record<string, unknown> & { next_cursor: string | null } {
  return record(body) && (body.next_cursor === null || typeof body.next_cursor === "string");
}

function readParams(projectId: string, cursor: string | null) {
  const params = new URLSearchParams({ project_id: projectId });
  if (cursor !== null) params.set("cursor", cursor);
  return params;
}

export async function listTraces(
  projectId: string, filters: TraceFilters, anchor: number, cursor: string | null, signal: AbortSignal,
): Promise<TracePage> {
  const params = readParams(projectId, cursor);
  if (filters.status) params.set("status", filters.status);
  if (filters.days !== defaultFilters.days) {
    params.set("started_from", new Date(anchor - filters.days * 86_400_000).toISOString());
    params.set("started_before", new Date(anchor).toISOString());
  }
  const body = await json(await request(`/v1/traces?${params}`, signal));
  if (!pageBody(body) || !Array.isArray(body.traces) || !body.traces.every(traceSummary)) {
    throw new ApiError(502);
  }
  return {
    traces: body.traces.map(({ trace_id, started_at, span_count, error_count, input_tokens, output_tokens }) => ({
      trace_id, started_at, span_count, error_count, input_tokens, output_tokens,
    })),
    next_cursor: body.next_cursor,
  };
}

export async function inspectTrace(
  projectId: string, traceId: string, cursor: string | null, signal: AbortSignal,
): Promise<TraceDetail> {
  if (!uuid(traceId)) throw new ApiError(502);
  const params = readParams(projectId, cursor);
  const body = await json(await request(`/v1/traces/${traceId}?${params}`, signal));
  if (!pageBody(body) || !detailSummary(body.trace) || body.trace.trace_id !== traceId
    || !Array.isArray(body.spans) || body.spans.length > 100 || !body.spans.every(spanSummary)
    || new Set(body.spans.map((span) => span.span_id)).size !== body.spans.length) {
    throw new ApiError(502);
  }
  const { trace_id, started_at, span_count, error_count, input_tokens, output_tokens, partial, graph_checked } = body.trace;
  return {
    trace: { trace_id, started_at, span_count, error_count, input_tokens, output_tokens, partial, graph_checked },
    spans: body.spans.map(projectSpan),
    next_cursor: body.next_cursor,
  };
}

export type SearchMatch = { field: "input" | "output"; snippet: string };
export type SearchHit = { trace_id: string; span_id: string; started_at: string; matches: SearchMatch[] };
type SearchPage = { hits: SearchHit[]; next_cursor: string | null };
/** Fixed for one search, so every page of it uses the same terms and window. */
export type SearchQuery = { terms: string[]; days: TraceFilters["days"]; anchor: number };

/** The server's rules for terms. The messages never repeat what was typed. */
export function searchTermsProblem(terms: string[]): string | null {
  if (!terms.length) return "Enter a search term.";
  if (terms.length > 8) return "Enter at most 8 terms.";
  for (const term of terms) {
    const characters = [...term].length;
    if (characters < 2 || characters > 64) return "Each term needs 2 to 64 characters.";
    // eslint-disable-next-line no-control-regex
    if (/[\u0000-\u001f\u007f\ufffd]/.test(term) || loneSurrogate.test(term)) return "A term contains an invalid character.";
    if (!/[\p{L}\p{N}]/u.test(term)) return "Each term needs a letter or a digit.";
  }
  return null;
}

function searchMatch(value: unknown): value is SearchMatch {
  // A snippet is at most 200 characters plus an ellipsis at each end.
  return record(value) && (value.field === "input" || value.field === "output")
    && typeof value.snippet === "string" && [...value.snippet].length <= 202;
}

function searchHit(value: unknown): value is SearchHit {
  return record(value) && uuid(value.trace_id) && uuid(value.span_id) && timestamp(value.started_at)
    && Array.isArray(value.matches) && value.matches.length <= 2 && value.matches.every(searchMatch)
    && new Set(value.matches.map((match) => match.field)).size === value.matches.length;
}

/** Terms travel only in the POST body. The query string carries the project alone. */
export async function searchTraces(
  projectId: string, csrfToken: string, query: SearchQuery, cursor: string | null, signal: AbortSignal,
): Promise<SearchPage> {
  const window = query.days === defaultFilters.days ? {} : {
    started_from: new Date(query.anchor - query.days * 86_400_000).toISOString(),
    started_before: new Date(query.anchor).toISOString(),
  };
  const response = await request(`/v1/traces/search?${new URLSearchParams({ project_id: projectId })}`, signal,
    writeOptions(csrfToken, { terms: query.terms, ...window, ...(cursor === null ? {} : { cursor }) }));
  if (response.status !== 200) throw new ApiError(502);
  const body = await json(response);
  if (!pageBody(body) || (body.next_cursor !== null && (!body.next_cursor || body.next_cursor.length > 256))
    || !Array.isArray(body.hits) || body.hits.length > 50 || !body.hits.every(searchHit)
    || new Set(body.hits.map((hit) => hit.span_id)).size !== body.hits.length) {
    throw new ApiError(502);
  }
  return {
    hits: body.hits.map(({ trace_id, span_id, started_at, matches }) => ({
      trace_id, span_id, started_at, matches: matches.map(({ field, snippet }) => ({ field, snippet })),
    })),
    next_cursor: body.next_cursor,
  };
}

function spendBucket(value: unknown): value is SpendBucket {
  return record(value) && typeof value.currency === "string" && /^[A-Z]{3}$/.test(value.currency)
    && typeof value.price_version === "string" && typeof value.provider === "string" && typeof value.model === "string"
    && count(value.estimated_calls) && typeof value.amount === "string"
    && /^\d{1,40}(?:\.\d{1,18})?$/.test(value.amount);
}

function isCostReason(value: string): value is CostReason {
  return costReasons.some((reason) => value === reason);
}

export async function getTraceMetrics(projectId: string, traceId: string, signal: AbortSignal): Promise<TraceMetrics> {
  if (!uuid(traceId)) throw new ApiError(502);
  const params = new URLSearchParams({ project_id: projectId, trace_id: traceId });
  const body = await json(await request(`/v1/metrics?${params}`, signal));
  if (!record(body)) throw new ApiError(502);
  const {
    trace_count, elapsed_trace_ns_sum, span_duration_ns_sum, leaf_model_calls,
    known_input_tokens, known_output_tokens, missing_input_calls, missing_output_calls,
    unknown_cost_calls, unknown_cost_by_reason, estimated_spend,
  } = body;
  if (trace_count !== 1 || !count(elapsed_trace_ns_sum) || !count(span_duration_ns_sum) || !count(leaf_model_calls)
    || !(known_input_tokens === null || count(known_input_tokens))
    || !(known_output_tokens === null || count(known_output_tokens))
    || !count(missing_input_calls) || !count(missing_output_calls) || !count(unknown_cost_calls)
    || !record(unknown_cost_by_reason)
    || !Array.isArray(estimated_spend) || estimated_spend.length > 1024 || !estimated_spend.every(spendBucket)) {
    throw new ApiError(502);
  }
  const reasons: TraceMetrics["unknown_cost_by_reason"] = {};
  for (const [reason, calls] of Object.entries(unknown_cost_by_reason)) {
    if (!isCostReason(reason) || !count(calls)) throw new ApiError(502);
    reasons[reason] = calls;
  }
  return {
    trace_count, elapsed_trace_ns_sum, span_duration_ns_sum, leaf_model_calls,
    known_input_tokens, known_output_tokens, missing_input_calls, missing_output_calls,
    unknown_cost_calls, unknown_cost_by_reason: reasons,
    estimated_spend: estimated_spend.map(({ currency, price_version, provider, model, estimated_calls, amount }) => ({
      currency, price_version, provider, model, estimated_calls, amount,
    })),
  };
}

// ---- Model replay API. Destination and provider secrets stay on the server. ----

export const replayPromptByteLimit = 4096;
export const replayStates = [
  "queued", "leased", "dispatching", "uncertain", "succeeded", "failed", "cancelled",
] as const;
export type ReplayState = (typeof replayStates)[number];

export type ReplayEdits = {
  trace_id: string;
  span_id: string;
  provider: string;
  model: string;
  prompt: string;
};

export type ReplayEstimate = {
  currency: string;
  amount: string;
  ceiling_minor_units: number;
  price_version: string;
  input_token_limit: number;
  output_token_limit: number;
};

export type ReplayPreview = {
  preview_token: string;
  idempotency_key: string;
  expires_at: number;
  destination: string;
  diff: { before: string; after: string };
  estimate: ReplayEstimate;
};

export type ReplayResultBody = {
  source_trace_id: string;
  created_at: string;
  prompt: string;
  output: string | null;
  input_tokens: number;
  output_tokens: number;
};

export type ReplayStatus = {
  replay_id: string;
  source_span_id: string;
  state: ReplayState;
  currency: string;
  ceiling_minor_units: number;
  actual_minor_units: number | null;
  result: ReplayResultBody | null;
};

/** The confirmation may have reached the server. Never resend it without an explicit user action. */
export class ReplayUnknown extends Error {
  constructor() {
    super("Replay outcome unknown");
  }
}

const modelLabel = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
const previewToken = /^([0-9a-f]{32})\.(\d{1,12})\.(\d{1,3})\.[0-9a-f]{64}\.[0-9a-f]{64}$/;
const loneSurrogate = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

export function replayPromptProblem(prompt: string): string | null {
  if (!prompt.trim()) return "Enter replacement text.";
  if (loneSurrogate.test(prompt)) return "The text contains an invalid character.";
  if (new TextEncoder().encode(prompt).length > replayPromptByteLimit) {
    return `The text is longer than ${replayPromptByteLimit} bytes.`;
  }
  return null;
}

export function replayModelProblem(provider: string, model: string): string | null {
  if (provider.length > 64 || !modelLabel.test(provider)) return "Enter a valid provider label.";
  if (!modelLabel.test(model)) return "Enter a valid model label.";
  return null;
}

function text(value: unknown, max: number): value is string {
  return typeof value === "string" && value.length <= max;
}

function label(value: unknown, max: number): value is string {
  // eslint-disable-next-line no-control-regex
  return text(value, max) && value.length > 0 && !/[\u0000-\u001f\u007f]/.test(value);
}

function minorUnits(value: unknown): value is number {
  return count(value) && Number.isSafeInteger(value);
}

function replayPath(projectId: string, suffix = "") {
  return `/v1/replay${suffix}?${new URLSearchParams({ project_id: projectId })}`;
}

function writeOptions(csrfToken: string, body: unknown, extra: Record<string, string> = {}): RequestInit {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken, ...extra },
    body: JSON.stringify(body),
  };
}

function readPreview(body: unknown): ReplayPreview {
  if (!record(body) || typeof body.preview_token !== "string" || body.preview_token.length > 180) throw new ApiError(502);
  const token = previewToken.exec(body.preview_token);
  const { idempotency_key, expires_at, destination, diff, estimate } = body;
  if (!token || idempotency_key !== token[1] || !count(expires_at) || String(expires_at) !== token[2]
    || !label(destination, 512) || !record(diff) || !text(diff.before, 16_384) || !text(diff.after, 16_384)
    || !record(estimate) || typeof estimate.currency !== "string" || !/^[A-Z]{3}$/.test(estimate.currency)
    || typeof estimate.amount !== "string" || !/^\d{1,40}(?:\.\d{1,40})?$/.test(estimate.amount)
    || !minorUnits(estimate.ceiling_minor_units) || String(estimate.ceiling_minor_units) !== token[3]
    || !label(estimate.price_version, 64) || !count(estimate.input_token_limit) || !count(estimate.output_token_limit)) {
    throw new ApiError(502);
  }
  return {
    preview_token: body.preview_token, idempotency_key, expires_at, destination,
    diff: { before: diff.before, after: diff.after },
    estimate: {
      currency: estimate.currency, amount: estimate.amount, ceiling_minor_units: estimate.ceiling_minor_units,
      price_version: estimate.price_version, input_token_limit: estimate.input_token_limit,
      output_token_limit: estimate.output_token_limit,
    },
  };
}

function isReplayState(value: unknown): value is ReplayState {
  return replayStates.some((state) => state === value);
}

function readReplayStatus(body: unknown, expected: { spanId: string; traceId: string; replayId?: string }): ReplayStatus {
  if (!record(body) || !uuid(body.replay_id) || (expected.replayId !== undefined && body.replay_id !== expected.replayId)
    || body.source_span_id !== expected.spanId || !isReplayState(body.state)
    || typeof body.currency !== "string" || !/^[A-Z]{3}$/.test(body.currency)
    || !minorUnits(body.ceiling_minor_units) || body.ceiling_minor_units > 100
    || !(body.actual_minor_units === null || (minorUnits(body.actual_minor_units)
      && body.actual_minor_units <= body.ceiling_minor_units))) {
    throw new ApiError(502);
  }
  const { result } = body;
  let projected: ReplayResultBody | null = null;
  if (result !== null) {
    // A result exists only for a settled success. Anything else is a malformed response.
    if (body.state !== "succeeded" || !record(result) || result.source_trace_id !== expected.traceId
      || !uuid(result.actor_id) || typeof result.preview_hash !== "string" || !/^[\da-f]{64}$/.test(result.preview_hash)
      || !uuid(result.price_id) || !timestamp(result.created_at) || !text(result.prompt, 16_384)
      || !(result.output === null || text(result.output, 65_536))
      || !count(result.input_tokens) || !count(result.output_tokens)) {
      throw new ApiError(502);
    }
    projected = {
      source_trace_id: result.source_trace_id, created_at: result.created_at, prompt: result.prompt,
      output: result.output, input_tokens: result.input_tokens, output_tokens: result.output_tokens,
    };
  }
  return {
    replay_id: body.replay_id, source_span_id: body.source_span_id, state: body.state, currency: body.currency,
    ceiling_minor_units: body.ceiling_minor_units, actual_minor_units: body.actual_minor_units, result: projected,
  };
}

/** Preview spends nothing and may be repeated. */
export async function previewReplay(
  projectId: string, csrfToken: string, edits: ReplayEdits, signal: AbortSignal,
): Promise<ReplayPreview> {
  if (!uuid(edits.trace_id) || !uuid(edits.span_id)) throw new ApiError(502);
  const response = await request(replayPath(projectId, "/preview"), signal, writeOptions(csrfToken, edits));
  if (response.status !== 200) throw new ApiError(502);
  return readPreview(await json(response));
}

/** Statuses the server returns only before any dispatch: auth, stale grant or budget, and busy. */
const rejectedBeforeSend = [401, 409, 429];

/**
 * Send the previewed edits once. The 202 carries a handle, never content. Only a status the server
 * documents as a rejection before dispatch keeps its code. Everything else, including 400 and
 * 404, may follow a send, so it is an unknown outcome and callers must ask for status explicitly.
 * This never retries.
 */
export async function confirmReplay(
  projectId: string, csrfToken: string, edits: ReplayEdits, preview: ReplayPreview, signal: AbortSignal,
): Promise<ReplayStatus> {
  if (!uuid(edits.trace_id) || !uuid(edits.span_id)) throw new ApiError(502);
  const options = writeOptions(csrfToken, { ...edits, preview_token: preview.preview_token },
    { "Idempotency-Key": preview.idempotency_key });
  try {
    const response = await request(replayPath(projectId), signal, options, 30_000);
    if (response.status !== 202) throw new ReplayUnknown();
    return readReplayStatus(await json(response), { spanId: edits.span_id, traceId: edits.trace_id });
  } catch (error) {
    if (signal.aborted) throw error;
    if (error instanceof ApiError && rejectedBeforeSend.includes(error.status)) throw error;
    throw new ReplayUnknown();
  }
}

export async function getReplayStatus(
  projectId: string, replayId: string, expected: { spanId: string; traceId: string }, signal: AbortSignal,
): Promise<ReplayStatus> {
  if (!uuid(replayId)) throw new ApiError(502);
  const response = await request(replayPath(projectId, `/${replayId}`), signal);
  if (response.status !== 200) throw new ApiError(502);
  return readReplayStatus(await json(response), { ...expected, replayId });
}
