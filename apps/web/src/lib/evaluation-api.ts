import { ApiError, readDashboardJson } from "./trace-api";

const maxCases = 50;
const maxValueBytes = 64 * 1024;
export const evaluationPageSize = 10;

export type EvaluationTarget = { projectId: string; datasetId: string; revisionId: string; runId: string };

const statuses = ["pass", "fail", "skipped", "error"] as const;
const states = ["queued", "running", "completed", "error", "cancelled"] as const;
const kinds = ["exact_match", "json_validity", "bounded_regex"] as const;
const reasons = ["incomplete", "evaluator_error", "regressed_cases", "below_threshold"] as const;
const skipCodes = ["tombstoned", "content_unavailable", "missing_candidate"] as const;
const errorCodes = [
  "invalid_settings", "unsupported_version", "invalid_input", "invalid_expected", "missing_expected",
  "input_limit_exceeded", "invalid_pattern", "pattern_limit_exceeded", "regex_budget_exhausted",
] as const;

export type CaseOutcome = (typeof statuses)[number];
type Evaluation = { kind: (typeof kinds)[number]; version: number; status: CaseOutcome; code: string | null };
type CaseResult = {
  position: number;
  outcome: CaseOutcome;
  baselineOutcome: CaseOutcome | null;
  regressed: boolean;
  evaluations: Evaluation[];
};
type Counts = Record<CaseOutcome | "regressed", number>;
export type EvaluationPage = {
  state: (typeof states)[number];
  outcome: "passed" | "regressed" | "infrastructure_error" | "cancelled" | null;
  baselineId: string | null;
  expectedCases: number;
  counts: Counts | null;
  minPassBp: number;
  maxRegressions: number;
  reasons: (typeof reasons)[number][];
  cases: CaseResult[];
  nextAfter: number | null;
};
export type DatasetCase = {
  position: number;
  availability: "synthetic" | "captured" | "withheld" | "tombstoned";
  values: { input: string; expected: string } | null;
};
export type DatasetRevision = { version: number; cases: DatasetCase[] };

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function oneOf<T extends string>(value: unknown, items: readonly T[]): value is T {
  return items.some((item) => value === item);
}

function integer(value: unknown, min: number, max: number): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= min && value <= max;
}

export function isEvaluationId(value: unknown): value is string {
  return typeof value === "string" && value.length === 36 && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/.test(value);
}

function invalid(): never {
  throw new ApiError(502);
}

function matchesRevision(body: Record<string, unknown>, target: EvaluationTarget) {
  return body.dataset_id === target.datasetId && body.revision_id === target.revisionId;
}

function query(target: EvaluationTarget) {
  if (![target.projectId, target.datasetId, target.revisionId, target.runId].every(isEvaluationId)) invalid();
  return new URLSearchParams({ project_id: target.projectId });
}

function jsonValue(value: unknown, depth = 0): boolean {
  if (value === null || typeof value === "string" || typeof value === "boolean") return true;
  if (typeof value === "number") return Number.isFinite(value);
  if (depth >= 8) return false;
  if (Array.isArray(value)) return value.every((item) => jsonValue(item, depth + 1));
  return record(value) && Object.values(value).every((item) => jsonValue(item, depth + 1));
}

function displayValue(value: unknown, synthetic: boolean) {
  if (!jsonValue(value)) invalid();
  const text = JSON.stringify(value);
  const bytes = new TextEncoder().encode(text).length;
  // JSON numbers can grow up to about 4x here, e.g. 1e+20 is written in full.
  if (bytes > maxValueBytes * (synthetic ? 4 : 1)) invalid();
  return { text: typeof value === "string" && value !== "" ? value : text, bytes };
}

export async function readDatasetRevision(target: EvaluationTarget, signal: AbortSignal): Promise<DatasetRevision> {
  const params = query(target);
  const body = await readDashboardJson(`/v1/datasets/${target.datasetId}/revisions/${target.revisionId}?${params}`, signal);
  if (!record(body) || !matchesRevision(body, target) || !integer(body.version, 1, 2_147_483_647)
    || !Array.isArray(body.cases) || !integer(body.cases.length, 1, maxCases)) invalid();
  let totalBytes = 0;
  const cases = body.cases.map((item, index): DatasetCase => {
    if (!record(item) || item.position !== index + 1) invalid();
    const position = index + 1;
    const hasInput = Object.hasOwn(item, "input");
    const hasExpected = Object.hasOwn(item, "expected_output");
    let availability: DatasetCase["availability"];
    if (item.provenance === "synthetic") {
      if (!hasInput || !hasExpected) invalid();
      availability = "synthetic";
    } else {
      if (item.provenance !== "capture" || !isEvaluationId(item.source_trace_id) || !isEvaluationId(item.source_span_id)
        || !oneOf(item.lineage_status, ["available", "tombstoned"]) || hasInput !== hasExpected) invalid();
      if (item.lineage_status === "tombstoned") return { position, availability: "tombstoned", values: null };
      if (!hasInput) return { position, availability: "withheld", values: null };
      if (typeof item.input !== "string" || typeof item.expected_output !== "string") invalid();
      availability = "captured";
    }
    const synthetic = availability === "synthetic";
    const input = displayValue(item.input, synthetic);
    const expected = displayValue(item.expected_output, synthetic);
    totalBytes += input.bytes + expected.bytes;
    if (totalBytes > 1024 * 1024) invalid();
    return { position, availability, values: { input: input.text, expected: expected.text } };
  });
  return { version: body.version, cases };
}

function parseEvaluator(value: unknown) {
  if (!record(value) || !oneOf(value.kind, kinds) || value.version !== 1) invalid();
  return { kind: value.kind, version: value.version };
}

function parseEvaluation(value: unknown, index: number, evaluator: ReturnType<typeof parseEvaluator>): Evaluation {
  if (!record(value) || value.evaluator_index !== index || value.kind !== evaluator.kind
    || value.version !== evaluator.version || !oneOf(value.status, statuses)) invalid();
  const { status, code } = value;
  const valid = status === "skipped" ? oneOf(code, skipCodes)
    : status === "error" ? oneOf(code, errorCodes)
    : code === null || (status === "fail" && evaluator.kind === "json_validity" && code === "invalid_json");
  if (!valid || (code !== null && typeof code !== "string")) invalid();
  return { ...evaluator, status, code };
}

function parseCounts(value: unknown, expected: number, hasBaseline: boolean): Counts {
  if (!record(value)) invalid();
  const { pass, fail, skipped, error, regressed } = value;
  if (!integer(pass, 0, expected) || !integer(fail, 0, expected) || !integer(skipped, 0, expected)
    || !integer(error, 0, expected) || pass + fail + skipped + error !== expected
    || !integer(regressed, 0, hasBaseline ? expected - pass : 0)) invalid();
  return { pass, fail, skipped, error, regressed };
}

export async function readEvaluationPage(
  target: EvaluationTarget, runId: string, after: number, signal: AbortSignal,
): Promise<EvaluationPage> {
  const params = query(target);
  if (!isEvaluationId(runId) || !integer(after, 0, maxCases - 1)) invalid();
  params.set("after", String(after));
  params.set("limit", String(evaluationPageSize));
  const body = await readDashboardJson(`/v1/eval-runs/${runId}?${params}`, signal);
  if (!record(body) || body.eval_run_id !== runId || !matchesRevision(body, target) || !oneOf(body.state, states)
    || !integer(body.expected_cases, 1, maxCases) || after >= body.expected_cases
    || (body.baseline_run_id !== null && (!isEvaluationId(body.baseline_run_id) || body.baseline_run_id === runId))
    || !record(body.thresholds) || !integer(body.thresholds.min_pass_bp, 0, 10_000)
    || !integer(body.thresholds.max_regressions, 0, maxCases)
    || !Array.isArray(body.evaluators) || !integer(body.evaluators.length, 1, 3)
    || !Array.isArray(body.cases) || !Array.isArray(body.reasons) || body.reasons.length > reasons.length
    || !body.reasons.every((reason) => oneOf(reason, reasons))) invalid();
  const { state, outcome, expected_cases: expectedCases, baseline_run_id: baselineId } = body;
  const thresholds = { minPassBp: body.thresholds.min_pass_bp, maxRegressions: body.thresholds.max_regressions };
  const evaluators = body.evaluators.map(parseEvaluator);
  if (state !== "completed") {
    const expectedOutcome = state === "error" ? "infrastructure_error" : state === "cancelled" ? "cancelled" : null;
    if (outcome !== expectedOutcome || body.cases.length || body.counts !== null || body.next_after !== null
      || body.reasons.length) invalid();
    return { state, outcome: expectedOutcome, baselineId, expectedCases, counts: null, ...thresholds, reasons: [], cases: [], nextAfter: null };
  }

  const high = Math.min(after + evaluationPageSize, expectedCases);
  const nextAfter = high === expectedCases ? null : high;
  if (!oneOf(outcome, ["passed", "regressed"]) || body.cases.length !== high - after
    || body.next_after !== nextAfter) invalid();
  const counts = parseCounts(body.counts, expectedCases, baselineId !== null);
  const reported = body.reasons as EvaluationPage["reasons"];
  const expectedReasons = [
    ...(counts.skipped ? ["incomplete"] : []),
    ...(counts.error ? ["evaluator_error"] : []),
    ...(counts.regressed > thresholds.maxRegressions ? ["regressed_cases"] : []),
    ...(counts.pass * 10_000 < thresholds.minPassBp * expectedCases ? ["below_threshold"] : []),
  ];
  if (outcome !== (expectedReasons.length ? "regressed" : "passed")
    || reported.length !== expectedReasons.length || !expectedReasons.every((reason) => reported.some((item) => item === reason))) invalid();
  const cases = body.cases.map((item, index): CaseResult => {
    if (!record(item) || item.position !== after + index + 1 || !oneOf(item.outcome, statuses)
      || (baselineId === null ? item.baseline_outcome !== null : !oneOf(item.baseline_outcome, statuses))
      || !Array.isArray(item.evaluations) || item.evaluations.length !== evaluators.length) invalid();
    const rows = item.evaluations;
    const evaluations = evaluators.map((evaluator, n) => parseEvaluation(rows[n], n, evaluator));
    const scored = (["skipped", "error", "fail"] as const).find((status) => evaluations.some((row) => row.status === status)) ?? "pass";
    const regressed = item.baseline_outcome === "pass" && scored !== "pass";
    if (item.outcome !== scored || item.regressed !== regressed) invalid();
    return { position: after + index + 1, outcome: scored, baselineOutcome: item.baseline_outcome as CaseOutcome | null, regressed, evaluations };
  });
  const pageCounts = { pass: 0, fail: 0, skipped: 0, error: 0, regressed: 0 };
  for (const item of cases) {
    pageCounts[item.outcome]++;
    if (item.regressed) pageCounts.regressed++;
  }
  if ((Object.keys(pageCounts) as (keyof Counts)[]).some((key) => pageCounts[key] > counts[key])) invalid();
  return { state, outcome, baselineId, expectedCases, counts, ...thresholds, reasons: reported, cases, nextAfter };
}

export const runListPageSize = 20;

export type EvaluationRun = {
  runId: string;
  datasetId: string;
  revisionId: string;
  label: string;
  createdAt: string;
  state: EvaluationPage["state"];
  outcome: EvaluationPage["outcome"];
  expectedCases: number;
  counts: Counts | null;
};
export type EvaluationRunList = { runs: EvaluationRun[]; nextCursor: string | null };

function timestamp(value: unknown): value is string {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$/.test(value)
    && !Number.isNaN(Date.parse(value));
}

function cursorToken(value: unknown): value is string {
  return typeof value === "string" && /^[\w-]{1,256}$/.test(value);
}

function parseRun(value: unknown): EvaluationRun {
  if (!record(value) || !isEvaluationId(value.eval_run_id) || !isEvaluationId(value.dataset_id)
    || !isEvaluationId(value.revision_id) || typeof value.label !== "string" || !integer(value.label.length, 1, 128)
    || !timestamp(value.created_at) || !oneOf(value.state, states) || !integer(value.expected_cases, 1, maxCases)
    || (value.baseline_run_id !== null && (!isEvaluationId(value.baseline_run_id) || value.baseline_run_id === value.eval_run_id))) invalid();
  const { state, outcome, expected_cases: expectedCases } = value;
  const run = {
    runId: value.eval_run_id, datasetId: value.dataset_id, revisionId: value.revision_id,
    label: value.label, createdAt: value.created_at, state, expectedCases,
  };
  if (state === "completed") {
    if (!oneOf(outcome, ["passed", "regressed"])) invalid();
    return { ...run, outcome, counts: parseCounts(value.counts, expectedCases, value.baseline_run_id !== null) };
  }
  const expected = state === "error" ? "infrastructure_error" : state === "cancelled" ? "cancelled" : null;
  if (outcome !== expected || value.counts !== null) invalid();
  return { ...run, outcome: expected, counts: null };
}

export async function readEvaluationRuns(
  projectId: string, cursor: string | null, signal: AbortSignal,
): Promise<EvaluationRunList> {
  if (!isEvaluationId(projectId) || (cursor !== null && !cursorToken(cursor))) invalid();
  const params = new URLSearchParams({ project_id: projectId, limit: String(runListPageSize) });
  if (cursor !== null) params.set("cursor", cursor);
  const body = await readDashboardJson(`/v1/eval-runs?${params}`, signal);
  if (!record(body) || !Array.isArray(body.runs) || body.runs.length > runListPageSize
    || (body.next_cursor !== null && (!cursorToken(body.next_cursor) || body.next_cursor === cursor || !body.runs.length))) invalid();
  const runs = body.runs.map(parseRun);
  if (new Set(runs.map((run) => run.runId)).size !== runs.length) invalid();
  return { runs, nextCursor: body.next_cursor };
}
