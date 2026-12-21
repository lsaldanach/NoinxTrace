import assert from "node:assert/strict";
import { test } from "node:test";

import { diffText } from "../src/lib/prompt-diff.ts";
import { formatMinorUnits, replayUnavailableReason } from "../src/lib/replay-view.ts";
import {
  ApiError, confirmReplay, getReplayStatus, previewReplay, replayModelProblem, replayPromptProblem, ReplayUnknown,
} from "../src/lib/trace-api.ts";

const project = "11111111-1111-1111-1111-111111111111";
const trace = "22222222-2222-2222-2222-222222222222";
const span = "33333333-3333-3333-3333-333333333333";
const replayId = "44444444-4444-4444-4444-444444444444";
const key = "a".repeat(32);
const token = `${key}.1900000000.2.${"b".repeat(64)}.${"c".repeat(64)}`;
const signal = new AbortController().signal;
const edits = { trace_id: trace, span_id: span, provider: "fixture", model: "fixture-model", prompt: "Say <b>hi</b>" };
const preview = {
  preview_token: token, idempotency_key: key, expires_at: 1_900_000_000, destination: "https://fixture.invalid/model",
  diff: { before: "Say hello", after: "Say <b>hi</b>" },
  estimate: { currency: "USD", amount: "0.0123", ceiling_minor_units: 2, price_version: "v1", input_token_limit: 270, output_token_limit: 512 },
};
const status = {
  replay_id: replayId, source_span_id: span, state: "succeeded", currency: "USD", ceiling_minor_units: 2, actual_minor_units: 1,
  result: {
    source_trace_id: trace, actor_id: project, preview_hash: "d".repeat(64), price_id: project, created_at: "2026-12-20T00:00:00.000000Z",
    prompt: "Say <b>hi</b>", output: "[link](https://fixture.invalid/x)", input_tokens: 5, output_tokens: 7,
  },
};
const spanSummary = (fields = {}) => ({
  span_id: span, kind: "model", input: { state: "captured" }, ...fields,
});

test("replay requests are same-origin, CSRF-protected and carry the issued key only on confirmation", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    calls.push({ path, options });
    return path.includes("/preview") ? Response.json(preview) : Response.json(status, { status: 202 });
  });
  assert.deepEqual(await previewReplay(project, "csrf", edits, signal), preview);
  const result = await confirmReplay(project, "csrf", edits, preview, signal);
  assert.equal(result.result.output, "[link](https://fixture.invalid/x)");
  for (const { options } of calls) {
    assert.equal(options.method, "POST");
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    assert.equal(options.headers["X-CSRF-Token"], "csrf");
  }
  assert.equal(calls[0].path, `/v1/replay/preview?project_id=${project}`);
  assert.equal(calls[0].options.headers["Idempotency-Key"], undefined);
  assert.equal(calls[1].path, `/v1/replay?project_id=${project}`);
  assert.equal(calls[1].options.headers["Idempotency-Key"], key);
  assert.deepEqual(JSON.parse(calls[1].options.body), { ...edits, preview_token: token });
  assert.doesNotMatch(JSON.stringify(calls.map(({ path }) => path)), /Say|csrf|fixture-model/);
});

test("malformed previews and statuses fail closed and extra fields are dropped", async (t) => {
  let body = { ...preview, extra: "secret-marker", diff: { ...preview.diff, extra: "secret-marker" } };
  t.mock.method(globalThis, "fetch", async () => Response.json(body));
  assert.doesNotMatch(JSON.stringify(await previewReplay(project, "csrf", edits, signal)), /secret-marker/);
  for (const invalid of [
    { idempotency_key: "d".repeat(32) }, { preview_token: "nope" }, { expires_at: 1 },
    { destination: "" }, { destination: "bad\u0000" }, { diff: { before: 1, after: "x" } },
    { estimate: { ...preview.estimate, currency: "usd" } }, { estimate: { ...preview.estimate, amount: 0.5 } },
    { estimate: { ...preview.estimate, ceiling_minor_units: 3 } },
  ]) {
    body = { ...preview, ...invalid };
    await assert.rejects(previewReplay(project, "csrf", edits, signal), { status: 502 });
  }
  const bad = [
    { ...status, replay_id: "../" }, { ...status, source_span_id: project }, { ...status, state: "done" },
    { ...status, ceiling_minor_units: 101 }, { ...status, actual_minor_units: 3 },
    { ...status, state: "failed" }, { ...status, result: { ...status.result, source_trace_id: project } },
    { ...status, result: { ...status.result, output: 5 } }, { ...status, result: { ...status.result, input_tokens: -1 } },
  ];
  for (const invalid of bad) {
    body = invalid;
    await assert.rejects(getReplayStatus(project, replayId, { spanId: span, traceId: trace }, signal), { status: 502 });
  }
  body = { ...status, replay_id: project };
  await assert.rejects(getReplayStatus(project, replayId, { spanId: span, traceId: trace }, signal), { status: 502 });
});

test("a failure after the confirmation was sent is an unknown outcome, never a retry", async (t) => {
  let attempts = 0;
  const outcomes = [
    () => { throw new TypeError("network"); },
    () => new Response(null, { status: 503 }),
    // 400, 403 and 404 can follow a dispatch whose access changed, so they are never "nothing sent".
    () => new Response(null, { status: 400 }),
    () => new Response(null, { status: 403 }),
    () => new Response(null, { status: 404 }),
    () => Response.json({ replay_id: replayId, state: "succeeded" }, { status: 404 }),
    () => Response.json(status, { status: 200 }),
    () => Response.json({ ...status, state: "nope" }, { status: 202 }),
    () => new Response("not json", { status: 202, headers: { "Content-Type": "text/html" } }),
  ];
  t.mock.method(globalThis, "fetch", async () => { attempts++; return outcomes[attempts - 1](); });
  for (let index = 0; index < outcomes.length; index++) {
    await assert.rejects(confirmReplay(project, "csrf", edits, preview, signal), ReplayUnknown);
  }
  assert.equal(attempts, outcomes.length);
  // Only the codes the server returns before any dispatch keep their status.
  for (const code of [401, 409, 429]) {
    t.mock.method(globalThis, "fetch", async () => new Response(null, { status: code }));
    await assert.rejects(confirmReplay(project, "csrf", edits, preview, signal), (error) => error instanceof ApiError && error.status === code);
  }
});

test("input checks, eligibility explanations and display helpers", () => {
  assert.equal(replayPromptProblem("ok"), null);
  assert.match(replayPromptProblem("   "), /Enter/);
  assert.match(replayPromptProblem("x".repeat(4097)), /4096/);
  assert.match(replayPromptProblem("é".repeat(2049)), /4096/);
  assert.match(replayPromptProblem("a\ud800"), /invalid/);
  assert.equal(replayModelProblem("fixture", "fixture-model"), null);
  assert.ok(replayModelProblem("", "x"));
  assert.ok(replayModelProblem("fixture", "bad model/../"));
  assert.match(replayUnavailableReason(spanSummary({ kind: "tool" }), "operator"), /model spans only.*tool span/);
  assert.match(replayUnavailableReason(spanSummary({ input: null }), "operator"), /did not report/);
  assert.match(replayUnavailableReason(spanSummary({ input: { state: "omitted" } }), "operator"), /omitted/);
  assert.match(replayUnavailableReason(spanSummary({ input: { state: "masked" } }), "admin"), /masked/);
  assert.match(replayUnavailableReason(spanSummary(), "viewer"), /operator or admin/);
  assert.equal(replayUnavailableReason(spanSummary({ input: { state: "truncated" } }), "operator"), null);
  assert.equal(formatMinorUnits("USD", 5), "USD 0.05");
  assert.equal(formatMinorUnits("EUR", 5), "5 minor units (EUR)");
});

test("word diff keeps markup literal and marks only changed words", () => {
  assert.deepEqual(diffText("same", "same"), [{ kind: "same", text: "same" }]);
  assert.deepEqual(diffText("a b c", "a x c"), [
    { kind: "same", text: "a " }, { kind: "removed", text: "b " }, { kind: "added", text: "x " }, { kind: "same", text: "c" },
  ]);
  const hostile = diffText("<img src=x onerror=alert(1)> old", "<img src=x onerror=alert(1)> new [l](http://x)");
  assert.equal(hostile.filter(({ kind }) => kind !== "removed").map(({ text }) => text).join(""), "<img src=x onerror=alert(1)> new [l](http://x)");
  const big = diffText("w ".repeat(3000), "v ".repeat(3000));
  assert.deepEqual(big.map(({ kind }) => kind), ["removed", "added"]);
});
