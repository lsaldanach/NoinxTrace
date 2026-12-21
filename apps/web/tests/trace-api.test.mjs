import assert from "node:assert/strict";
import { test } from "node:test";

import {
  currentSession, getTraceMetrics, inspectTrace, listTraces, signIn, signOut,
} from "../src/lib/trace-api.ts";

const project = "11111111-1111-1111-1111-111111111111";
const trace = "22222222-2222-2222-2222-222222222222";
const session = {
  csrf_token: "fixture-proof", expires_at: "2030-01-01T12:00:00Z", idle_timeout_seconds: 1800,
  memberships: [{ project_id: project, name: "A", role: "viewer" }],
};
const signal = new AbortController().signal;

test("same-origin session exchange, CSRF and no credential in the URL", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    calls.push(options);
    assert.equal(path, "/v1/session");
    assert.equal(options.mode, "same-origin");
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.cache, "no-store");
    assert.equal(options.redirect, "error");
    return options.method === "DELETE" ? new Response(null, { status: 204 }) : Response.json(session);
  });
  assert.deepEqual(await currentSession(signal), session);
  await signIn("synthetic", "fixture-password", signal);
  await signOut(session.csrf_token, signal);
  assert.equal(calls[0].body, undefined);
  assert.equal(calls[1].method, "POST");
  assert.deepEqual(JSON.parse(calls[1].body), { username: "synthetic", password: "fixture-password" });
  assert.deepEqual(calls[2].headers, { "X-CSRF-Token": session.csrf_token });
});

test("trace pages bind the same project, time window and status to an opaque cursor", async (t) => {
  const queries = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    assert.equal(options.cache, "no-store");
    assert.equal(options.credentials, "same-origin");
    const url = new URL(path, "http://127.0.0.1");
    assert.equal(url.pathname, "/v1/traces");
    queries.push(Object.fromEntries(url.searchParams));
    return Response.json({ traces: [], next_cursor: null });
  });
  for (const cursor of [null, "opaque+/="]) {
    await listTraces(project, { days: 7, status: "cancelled" }, Date.parse("2026-12-20T00:00Z"), cursor, signal);
  }
  assert.deepEqual(queries[0], {
    project_id: project, status: "cancelled", started_from: "2026-12-13T00:00:00.000Z",
    started_before: "2026-12-20T00:00:00.000Z",
  });
  assert.deepEqual(queries[1], { ...queries[0], cursor: "opaque+/=" });
});

test("malformed responses, mismatched trace IDs and server errors fail closed", async (t) => {
  const summary = { trace_id: project, started_at: "2026-12-20T00:00Z", span_count: 1,
    error_count: 0, input_tokens: 0, output_tokens: 0 };
  const responses = [
    Response.json({ ...session, memberships: [{ project_id: "../", name: "A", role: "admin" }] }),
    Response.json({ trace: summary, spans: [], next_cursor: null }),
    Response.json({ message: "private marker" }, { status: 503 }),
  ];
  t.mock.method(globalThis, "fetch", async () => responses.shift());
  await assert.rejects(currentSession(signal), { status: 502 });
  await assert.rejects(inspectTrace(project, trace, null, signal), { status: 502 });
  await assert.rejects(currentSession(signal), { status: 503, message: "Dashboard request failed" });
});

test("trace detail preserves presentation metadata and drops unexpected captured values", async (t) => {
  const summary = { trace_id: trace, started_at: "2026-12-20T00:00:00.123456Z", span_count: 1,
    error_count: 1, input_tokens: 0, output_tokens: 0, partial: true, graph_checked: true };
  const span = {
    span_id: trace, parent_span_id: project, parent_missing: true, name: "Synthetic", kind: "tool",
    status: "error", started_at: summary.started_at, duration_ns: 0, provider: null, model: null,
    input_tokens: 0, output_tokens: null, capture_policy_version: 1,
    input: { state: "masked", value: "unexpected-body" }, output: { state: "omitted" },
    events: [{ name: "<event>", offset_ns: 0, attributes: { name: "unexpected-body" } }],
    error: { code: "TEST_FAILURE", message: "unexpected-body" }, messages: ["unexpected-body"],
  };
  let body = { trace: { ...summary, unexpected: "unexpected-body" }, spans: [span], next_cursor: "fixture" };
  t.mock.method(globalThis, "fetch", async (path) => {
    assert.equal(path, `/v1/traces/${trace}?project_id=${project}&cursor=opaque`);
    return Response.json(body);
  });
  const detail = await inspectTrace(project, trace, "opaque", signal);
  assert.deepEqual(detail.trace, summary);
  assert.equal(detail.next_cursor, "fixture");
  assert.equal(detail.spans[0].parent_missing, true);
  assert.equal(detail.spans[0].started_at, summary.started_at);
  assert.equal(detail.spans[0].input_tokens, 0);
  assert.equal(detail.spans[0].output_tokens, null);
  assert.deepEqual(detail.spans[0].input, { state: "masked" });
  assert.deepEqual(detail.spans[0].events, [{ name: "<event>", offset_ns: 0 }]);
  assert.doesNotMatch(JSON.stringify(detail), /unexpected-body/);

  for (const spans of [[{ ...span, events: [{ name: "out of range", offset_ns: 1 }] }], [span, span], Array(101).fill(span)]) {
    body = { ...body, spans };
    await assert.rejects(inspectTrace(project, trace, "opaque", signal), { status: 502 });
  }
});

test("trace metrics use project and trace scope and preserve decimal amounts and unknown states", async (t) => {
  const bucket = {
    currency: "USD", price_version: "v1", provider: "fixture", model: "fixture", estimated_calls: 1,
    amount: "0.000000000000000001",
  };
  const metrics = {
    trace_count: 1, elapsed_trace_ns_sum: 10, span_duration_ns_sum: 20, leaf_model_calls: 2,
    known_input_tokens: 0, known_output_tokens: null, missing_input_calls: 0, missing_output_calls: 2,
    unknown_cost_calls: 1, unknown_cost_by_reason: { missing_price: 1 }, estimated_spend: [bucket],
  };
  let body = { ...metrics, estimated_spend: [{ ...bucket, ignored: "excluded" }], ignored: "excluded" };
  t.mock.method(globalThis, "fetch", async (path, options) => {
    assert.equal(path, `/v1/metrics?project_id=${project}&trace_id=${trace}`);
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.mode, "same-origin");
    assert.equal(options.cache, "no-store");
    assert.equal(options.redirect, "error");
    assert.equal(options.method, undefined);
    return Response.json(body);
  });
  assert.deepEqual(await getTraceMetrics(project, trace, signal), metrics);
  for (const invalid of [
    { trace_count: 0 }, { known_output_tokens: -1 }, { unknown_cost_by_reason: { invalid: 1 } },
    { estimated_spend: [{ ...bucket, amount: 0.005 }] }, { estimated_spend: [{ ...bucket, currency: "US$" }] },
    { estimated_spend: Array(1025).fill(bucket) },
  ]) {
    body = { ...metrics, ...invalid };
    await assert.rejects(getTraceMetrics(project, trace, signal), { status: 502 });
  }
});
