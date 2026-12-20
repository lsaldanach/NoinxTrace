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

type SpanSummary = {
  span_id: string;
  name: string;
  kind: string;
  status: TraceStatus;
  duration_ns: number;
};

type TracePage = { traces: TraceSummary[]; next_cursor: string | null };
type TraceDetail = { trace: TraceSummary; spans: SpanSummary[]; next_cursor: string | null };

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number) {
    super("Dashboard request failed");
    this.status = status;
  }
}

async function request(path: string, signal: AbortSignal, options?: RequestInit): Promise<Response> {
  const response = await fetch(path, {
    ...options,
    signal: AbortSignal.any([signal, AbortSignal.timeout(10_000)]),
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

function spanSummary(value: unknown): value is SpanSummary {
  return record(value) && uuid(value.span_id) && typeof value.name === "string"
    && typeof value.kind === "string" && isTraceStatus(value.status) && count(value.duration_ns);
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
  if (!pageBody(body) || !traceSummary(body.trace) || body.trace.trace_id !== traceId
    || !Array.isArray(body.spans) || !body.spans.every(spanSummary)) {
    throw new ApiError(502);
  }
  const { trace_id, started_at, span_count, error_count, input_tokens, output_tokens } = body.trace;
  return {
    trace: { trace_id, started_at, span_count, error_count, input_tokens, output_tokens },
    spans: body.spans.map(({ span_id, name, kind, status, duration_ns }) => ({
      span_id, name, kind, status, duration_ns,
    })),
    next_cursor: body.next_cursor,
  };
}
