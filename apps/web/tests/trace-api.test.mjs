import assert from "node:assert/strict";
import { test } from "node:test";

import {
  currentSession, inspectTrace, listTraces, signIn, signOut,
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
