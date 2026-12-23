import assert from "node:assert/strict";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";

import { browserPath, openBrowser } from "./chromium.mjs";
import { startProductionServer } from "./production-server.mjs";

const projectA = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
const projectB = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb";
const trace = "11111111-1111-1111-1111-111111111111";
const id = (n) => `00000000-0000-0000-0000-${String(n).padStart(12, "0")}`;
const spans = { ok: id(1), tool: id(2), masked: id(3), omitted: id(4), missing: id(5) };
const hostile = '<img src="/fixture-captured-resource"> [fixture](/fixture-captured-resource) <script>window.pwned=1</script>';

// Local double of the session, trace and replay APIs. No request leaves the browser.
function installDouble(projectA, projectB, trace, spans, hostile) {
  const nativeFetch = window.fetch;
  const proof = "fixture-proof";
  const api = window.api = {
    previews: [], confirms: [], statusReads: [], other: [], violations: [],
    ttl: 300, confirmMode: "ok", statusMode: "succeeded", previewMode: "ok",
  };
  document.addEventListener("securitypolicyviolation", (event) => api.violations.push(event.violatedDirective));
  const failure = (status) => Response.json({ message: "private-error-marker" }, { status });
  const span = (spanId, fields) => ({
    span_id: spanId, parent_span_id: null, parent_missing: false, name: "Model call", kind: "model", status: "success",
    started_at: "2026-12-18T10:00:00.000000Z", duration_ns: 2_500_000, provider: "fixture", model: "fixture-model",
    input_tokens: 11, output_tokens: 4, events: null, input: { state: "captured" }, output: { state: "captured" },
    error: null, capture_policy_version: 1, ...fields,
  });
  const replayId = "99999999-9999-9999-9999-999999999999";
  const result = (state, spanId, prompt) => ({
    replay_id: replayId, source_span_id: spanId, state, currency: "USD", ceiling_minor_units: 2,
    actual_minor_units: state === "succeeded" ? 1 : null,
    result: state === "succeeded" ? {
      source_trace_id: trace, actor_id: projectA, preview_hash: "d".repeat(64), price_id: projectA,
      created_at: "2026-12-18T10:01:00.000000Z", prompt, output: hostile + " \u2067text\u2069", input_tokens: 5, output_tokens: 7,
    } : null,
  });
  window.fetch = async (path, options = {}) => {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin || !url.pathname.startsWith("/v1/")) return nativeFetch(path, options);
    if (options.credentials !== "same-origin" || options.mode !== "same-origin"
      || options.cache !== "no-store" || options.redirect !== "error") return failure(400);
    const method = options.method ?? "GET";
    const project = url.searchParams.get("project_id");
    if (url.pathname === "/v1/session") {
      api.sessionReads = (api.sessionReads ?? 0) + 1;
      return Response.json({
        csrf_token: proof, expires_at: new Date(Date.now() + 300_000).toISOString(), idle_timeout_seconds: 1800,
        memberships: [{ project_id: projectA, name: "Alpha", role: "operator" }, { project_id: projectB, name: "Beta", role: "viewer" }],
      });
    }
    if (![projectA, projectB].includes(project)) return failure(404);
    if (method === "POST" && options.headers?.["X-CSRF-Token"] !== proof) return failure(403);
    if (url.pathname === "/v1/traces") {
      return Response.json({ traces: [{ trace_id: trace, started_at: "2026-12-18T10:00:00.000000Z", span_count: 5, error_count: 0, input_tokens: 0, output_tokens: 0 }], next_cursor: null });
    }
    if (url.pathname === "/v1/metrics") return failure(503);
    if (url.pathname === `/v1/traces/${trace}`) {
      return Response.json({
        trace: { trace_id: trace, started_at: "2026-12-18T10:00:00.000000Z", span_count: 5, error_count: 0, input_tokens: 0, output_tokens: 0, partial: false, graph_checked: true },
        spans: [
          span(spans.ok, {}), span(spans.tool, { kind: "tool", provider: null, model: null }),
          span(spans.masked, { input: { state: "masked" } }), span(spans.omitted, { input: { state: "omitted" } }),
          span(spans.missing, { input: null }),
        ],
        next_cursor: null,
      });
    }
    if (url.pathname === "/v1/replay/preview" && method === "POST") {
      const body = JSON.parse(options.body);
      api.previews.push({ headers: options.headers, body });
      if (api.holdPreview) {
        await new Promise((resolve, reject) => {
          options.signal.addEventListener("abort", () => { api.previewAborted = true; reject(options.signal.reason); });
          api.releasePreview = resolve;
        });
      }
      if (api.previewMode === "malformed") return Response.json({ preview_token: "x", marker: "private-error-marker" });
      if (api.previewMode === "denied") return failure(404);
      const key = String(api.previews.length).padStart(32, "0");
      const expiry = Math.floor(Date.now() / 1000) + api.ttl;
      api.previewBodies = { ...(api.previewBodies ?? {}), [key]: body };
      return Response.json({
        preview_token: `${key}.${expiry}.2.${"a".repeat(64)}.${"b".repeat(64)}`, idempotency_key: key, expires_at: expiry,
        destination: "https://fixture.invalid/v1/chat",
        diff: { before: `Original ${hostile}`, after: body.prompt },
        estimate: { currency: "USD", amount: "0.0123", ceiling_minor_units: 2, price_version: "fixture-v1", input_token_limit: 270, output_token_limit: 512 },
      }, { status: 200 });
    }
    if (url.pathname === "/v1/replay" && method === "POST") {
      const body = JSON.parse(options.body);
      api.confirms.push({ key: options.headers["Idempotency-Key"], token: body.preview_token, body });
      if (api.confirmDelay) await new Promise((resolve) => setTimeout(resolve, 400));
      const mode = api.confirms.length === 1 ? api.confirmMode : api.resendMode ?? "ok";
      if (mode === "network") throw new TypeError("Failed to fetch");
      if (mode === "unavailable") return failure(503);
      if (mode === "conflict") return failure(409);
      if (mode === "busy") return failure(429);
      if (mode === "notfound") return failure(404);
      if (mode === "badrequest") return failure(400);
      api.lastPrompt = body.prompt;
      if (mode === "malformed") return Response.json({ replay_id: "x", marker: "private-error-marker" }, { status: 202 });
      if (mode === "dispatching") return Response.json({ ...result("dispatching", body.span_id, body.prompt), result: null }, { status: 202 });
      if (mode === "uncertain") return Response.json({ ...result("uncertain", body.span_id, body.prompt), result: null }, { status: 202 });
      // The confirmation is a handle. Content comes only from GET.
      return Response.json({ ...result("succeeded", body.span_id, body.prompt), result: null }, { status: 202 });
    }
    if (url.pathname === `/v1/replay/${replayId}` && method === "GET") {
      api.statusReads.push(path);
      if (api.statusDenied) return failure(404);
      return Response.json(result(api.statusMode, spans.ok, api.lastPrompt ?? "after"));
    }
    api.other.push(`${method} ${url.pathname}`);
    return failure(404);
  };
  window.hasText = (text) => document.body?.innerText.includes(text);
  window.button = (label) => Array.from(document.querySelectorAll("button")).find((item) => item.textContent === label);
  window.clickButton = (label) => button(label).click();
}

const fits = "document.documentElement.scrollWidth <= innerWidth";
const compareText = (text) => /Original \(unchanged\)/.test(text);

test("model replay in Chromium", {
  skip: !browserPath && "Set CHROME_PATH to an installed Chromium browser",
}, async (t) => {
  const origin = await startProductionServer(t);
  const { send, evaluate, waitFor, key } = await openBrowser(t);
  await send("Page.addScriptToEvaluateOnNewDocument", {
    source: `(${installDouble})(...${JSON.stringify([projectA, projectB, trace, spans, hostile])})`,
  });
  const resize = (width) => send("Emulation.setDeviceMetricsOverride", { width, height: 860, deviceScaleFactor: 1, mobile: false });
  const open = async (span, project = projectA) => {
    await send("Page.navigate", { url: `${origin}/traces/replay?project=${project}&trace=${trace}&span=${span}` });
    await waitFor("window.api && document.querySelector('h1')?.textContent === 'Replay a model span'");
  };
  const ready = async (span = spans.ok) => {
    await open(span);
    await waitFor("document.querySelector('textarea')");
  };
  const type = async (text) => {
    await evaluate("document.querySelector('textarea').focus()");
    await send("Input.insertText", { text });
  };
  const previewed = async (text = "Say hello politely") => {
    await type(text);
    await evaluate("clickButton('Preview replay')");
    await waitFor("hasText('Review before sending')");
  };
  const privateState = async () => {
    const state = await evaluate("JSON.stringify([location.href, history.state, sessionStorage, localStorage])");
    assert.doesNotMatch(state, /Say hello|fixture-captured-resource|fixture-proof|private-error-marker/);
  };

  await resize(390);

  await t.test("the span inspector opens the replay page with identifiers only", async () => {
    await send("Page.navigate", { url: origin + "/traces" });
    await waitFor("window.api && document.querySelector('.trace-open')");
    await evaluate("document.querySelector('.trace-open').click()");
    await waitFor("window.hasText('Replay with edits')");
    await evaluate("clickButton('Replay with edits')");
    await waitFor("location.pathname === '/traces/replay' && document.querySelector('textarea')");
    assert.deepEqual(await evaluate("Object.fromEntries(new URLSearchParams(location.search))"), { project: projectA, trace, span: spans.ok });
  });

  await t.test("explains why replay is unavailable and sends nothing", async () => {
    const cases = [
      [spans.tool, /model spans only\. This is a tool span/],
      [spans.masked, /input is masked/],
      [spans.omitted, /input was omitted/],
      [spans.missing, /did not report/],
    ];
    for (const [span, reason] of cases) {
      await open(span);
      await waitFor("hasText('Replay unavailable')");
      assert.match(await evaluate("document.querySelector('main').innerText"), reason);
      assert.equal(await evaluate("document.querySelector('textarea')"), null);
      assert.deepEqual(await evaluate("api.previews"), []);
    }
    await open(spans.ok, projectB);
    await waitFor("hasText('Replay unavailable')");
    assert.match(await evaluate("document.querySelector('main').innerText"), /operator or admin/);
    await send("Page.navigate", { url: `${origin}/traces/replay?project=bad&trace=${trace}&span=${spans.ok}` });
    await waitFor("window.hasText?.('replay link is not valid')");
  });

  await t.test("keyboard editing shows destination, cost and diff before consent", async () => {
    await ready();
    await type("Say <b>hello</b> politely");
    await key("Tab", 9);
    assert.equal(await evaluate("document.activeElement.textContent"), "Preview replay");
    await key("Enter", 13);
    await waitFor("hasText('Review before sending')");
    // An effect moves the focus after the text is painted.
    await waitFor("document.activeElement.textContent === 'Review before sending'");
    const review = await evaluate("document.querySelector('.replay-preview').innerText");
    assert.match(review, /Destination\s*https:\/\/fixture\.invalid\/v1\/chat/);
    assert.match(review, /Estimated cost\s*USD 0\.0123/);
    assert.match(review, /Reservation ceiling\s*USD 0\.02/);
    assert.ok(review.includes("Say <b>hello</b> politely"), review);
    assert.deepEqual(await evaluate("api.confirms"), []);
    assert.equal(await evaluate("api.previews[0].headers['X-CSRF-Token']"), "fixture-proof");
    assert.deepEqual(await evaluate("(({ trace_id, span_id, provider, model }) => ({ trace_id, span_id, provider, model }))(api.previews[0].body)"),
      { trace_id: trace, span_id: spans.ok, provider: "fixture", model: "fixture-model" });
    // Hostile original and edited text stays literal and never loads a resource.
    assert.ok(review.includes(hostile));
    assert.equal(await evaluate("document.querySelector('main img, main iframe, main script, main .replay-layout a')"), null);
    assert.equal(await evaluate("performance.getEntriesByType('resource').some(({ name }) => name.includes('fixture-captured-resource'))"), false);
    assert.equal(await evaluate("window.pwned"), undefined);
    // Editing after the preview makes it stale, and only a new preview can be confirmed.
    await type(" extra");
    await waitFor("hasText('changed after this preview')");
    assert.equal(await evaluate("button('Confirm and send').disabled"), true);
    await evaluate("button('Confirm and send').click()");
    assert.deepEqual(await evaluate("api.confirms"), []);
    await key("Tab", 9);
    assert.equal(await evaluate("document.activeElement.textContent"), "Update preview");
    await key("Enter", 13);
    await waitFor("api.previews.length === 2 && document.querySelector('.replay-preview') && !hasText('changed after this preview')");
    assert.match(await evaluate("document.querySelector('.replay-preview').innerText"), /politely extra/);
    assert.equal(await evaluate("button('Confirm and send').disabled"), false);
    await privateState();
    assert.deepEqual(await evaluate("api.violations"), []);
  });

  await t.test("cancelling a pending preview aborts it and sends nothing more", async () => {
    await ready();
    await evaluate("api.holdPreview = true");
    await type("Cancel me");
    await evaluate("clickButton('Preview replay')");
    await waitFor("hasText('Preparing preview')");
    await evaluate("clickButton('Cancel')");
    await waitFor("hasText('Preview cancelled. Nothing was sent.')");
    assert.equal(await evaluate("api.previewAborted"), true);
    assert.equal(await evaluate("document.querySelector('textarea').value"), "Cancel me");
    await evaluate("api.holdPreview = false; api.previewMode = 'ok'");
    await evaluate("clickButton('Preview replay')");
    await waitFor("hasText('Review before sending')");
    await evaluate("clickButton('Cancel replay')");
    await waitFor("hasText('Replay cancelled. Nothing was sent.')");
    assert.deepEqual(await evaluate("api.confirms"), []);
    assert.equal(await evaluate("hasText('Review before sending')"), false);
  });

  await t.test("an expired preview cannot be confirmed and a rejected one is not retried", async () => {
    await ready();
    await evaluate("api.ttl = 1");
    await previewed();
    await waitFor("hasText('This preview expired')", 4000);
    assert.equal(await evaluate("button('Confirm and send').disabled"), true);
    await evaluate("button('Confirm and send').click()");
    assert.deepEqual(await evaluate("api.confirms"), []);

    await evaluate("api.ttl = 300; api.confirmMode = 'conflict'");
    await evaluate("clickButton('Update preview')");
    await waitFor("api.previews.length === 2 && button('Confirm and send') && !hasText('This preview expired')");
    await evaluate("clickButton('Confirm and send')");
    await waitFor("hasText('can no longer be used')");
    await delay(300);
    assert.equal(await evaluate("api.confirms.length"), 1);
    assert.equal(await evaluate("document.querySelector('textarea').value"), "Say hello politely");
    assert.equal(await evaluate("hasText('Review before sending')"), false);
  });

  await t.test("a double click confirms once and shows both sides without touching the source", async () => {
    await ready();
    await evaluate("api.confirmDelay = true");
    const prompt = "Say hello \u202epolitely\u202c";
    await previewed(prompt);
    assert.equal(await evaluate("api.previews[0].body.prompt"), prompt);
    assert.deepEqual(await evaluate("Array.from(document.querySelectorAll('.prompt-diff-body .bidi-control'), (node) => node.dataset.codepoint)"), ["⟨U+202E⟩", "⟨U+202C⟩"]);
    assert.ok(await evaluate(fits));
    await evaluate("(() => { const confirm = button('Confirm and send'); confirm.click(); confirm.click(); })()");
    await waitFor("hasText('Replay succeeded')");
    // The heading appears before the result content is read.
    await waitFor("document.querySelector('.replay-compare')");
    assert.equal(await evaluate("api.confirms.length"), 1);
    assert.equal(await evaluate("api.confirms[0].body.prompt"), prompt);
    assert.equal(await evaluate("api.confirms[0].key === api.previews[0] && 0 || api.confirms[0].key"), "0".repeat(31) + "1");
    assert.equal(await evaluate("api.confirms[0].token.startsWith(api.confirms[0].key)"), true);
    assert.deepEqual(await evaluate("api.other"), []);
    for (const width of [390, 1440]) {
      await resize(width);
      assert.ok(await evaluate(fits));
      const columns = await evaluate("Array.from(document.querySelectorAll('.replay-columns > section')).map((item) => item.getBoundingClientRect().x)");
      assert.equal(columns.length, 2);
      assert.equal(width === 1440 ? columns[0] < columns[1] : columns[0] === columns[1], true);
    }
    const compare = await evaluate("document.querySelector('.replay-compare').innerText");
    assert.match(compare, /Original \(unchanged\)/);
    assert.match(compare, /Output\s*Not available\. The trace API exposes capture states only\./);
    assert.match(compare, /Latency\s*2\.5 ms/);
    assert.match(compare, /Usage\s*11 in · 4 out/);
    assert.match(compare, /Usage\s*5 in · 7 out/);
    assert.match(compare, /Latency\s*Not available\. The replay API does not report latency\./);
    assert.match(compare, /Cost\s*USD 0\.01 \(ceiling USD 0\.02\)/);
    assert.ok(compare.includes(hostile));
    assert.deepEqual(await evaluate("Array.from(document.querySelectorAll('.replay-output .bidi-control'), (node) => getComputedStyle(node, '::before').content)"), ['"⟨U+2067⟩"', '"⟨U+2069⟩"']);
    assert.equal(await evaluate("(() => { const selection = getSelection(); selection.selectAllChildren(document.querySelector('.replay-output')); const text = selection.toString(); selection.removeAllRanges(); return text; })()"), hostile + " \u2067text\u2069");
    assert.equal(await evaluate("document.querySelector('.replay-output img, .replay-output a, .replay-output script')"), null);
    assert.equal(await evaluate("window.pwned"), undefined);
    await privateState();
    assert.deepEqual(await evaluate("api.violations"), []);
  });

  await t.test("an unknown outcome is shown, not resent, and is resolved only by an explicit status check", async () => {
    await resize(390);
    await ready();
    await evaluate("api.confirmMode = 'network'");
    await previewed();
    await evaluate("clickButton('Confirm and send')");
    await waitFor("hasText('Outcome unknown')");
    await waitFor("document.activeElement.textContent === 'Outcome unknown'");
    assert.equal(await evaluate("hasText('Replay succeeded')"), false);
    await delay(2200);
    assert.equal(await evaluate("api.confirms.length"), 1);
    assert.deepEqual(await evaluate("api.statusReads"), []);
    await evaluate("api.resendMode = 'network'");
    await evaluate("clickButton('Check status')");
    await waitFor("hasText('still unknown')");
    assert.equal(await evaluate("api.confirms.length"), 2);
    assert.equal(await evaluate("api.confirms[1].key === api.confirms[0].key && api.confirms[1].token === api.confirms[0].token"), true);
    await delay(2200);
    assert.equal(await evaluate("api.confirms.length"), 2);
    await evaluate("api.resendMode = 'ok'");
    await evaluate("clickButton('Check status')");
    await waitFor("hasText('Replay succeeded')");
    assert.equal(await evaluate("api.confirms.length"), 3);
    assert.equal(await evaluate("new Set(api.confirms.map(({ key }) => key)).size"), 1);

    // A 503 after the request left is just as unknown.
    await evaluate("api.confirmMode = 'unavailable'; api.confirms.length = 0");
    await evaluate("clickButton('Start a new replay')");
    await waitFor("document.querySelector('textarea')");
    await evaluate("clickButton('Preview replay')");
    await waitFor("hasText('Review before sending')");
    await evaluate("clickButton('Confirm and send')");
    await waitFor("hasText('Outcome unknown')");
    assert.equal(await evaluate("api.confirms.length"), 1);
    assert.equal(await evaluate("hasText('private-error-marker')"), false);
  });

  await t.test("a 404 or 403 after confirming is an unknown outcome, never 'nothing was sent'", async () => {
    for (const mode of ["notfound", "badrequest"]) {
      await ready();
      await evaluate(`api.confirmMode = '${mode}'; api.statusDenied = false`);
      await previewed();
      await evaluate("clickButton('Confirm and send')");
      // A 400 is as ambiguous as a 404: only the documented pre-send codes may claim nothing was sent.
      await waitFor("hasText('Outcome unknown')");
      assert.doesNotMatch(await evaluate("document.querySelector('main').innerText"), /Nothing was sent(?! again)/);
      assert.equal(await evaluate("hasText('private-error-marker')"), false);
      await delay(300);
      assert.equal(await evaluate("api.confirms.length"), 1);
      await evaluate("api.resendMode = 'ok'");
      await evaluate("clickButton('Check status')");
      await waitFor("hasText('Replay succeeded')");
      assert.equal(await evaluate("api.confirms.length"), 2);
      assert.equal(await evaluate("api.confirms[1].key === api.confirms[0].key && api.confirms[1].token === api.confirms[0].token"), true);
      await waitFor("document.querySelector('.replay-compare')");
      assert.ok(compareText(await evaluate("document.querySelector('.replay-compare').innerText")));
      await evaluate("api.confirms.length = 0");
    }
    // Access removed after the send: the handle arrives, the content stays hidden.
    await ready();
    await evaluate("api.confirmMode = 'ok'; api.statusDenied = true; api.statusReads.length = 0");
    await previewed();
    await evaluate("clickButton('Confirm and send')");
    await waitFor("hasText('no longer available to you')");
    assert.doesNotMatch(await evaluate("document.querySelector('main').innerText"), /Nothing was sent(?! again)/);
    assert.equal(await evaluate("document.querySelector('.replay-output')"), null);
    await delay(2200);
    assert.equal(await evaluate("api.confirms.length"), 1);
    assert.equal(await evaluate("api.statusReads.length"), 1);
    await evaluate("api.statusDenied = false");
  });

  await t.test("only a documented pre-send rejection says nothing was sent", async () => {
    await ready();
    await evaluate("api.confirmMode = 'busy'");
    await previewed();
    await evaluate("clickButton('Confirm and send')");
    await waitFor("hasText('Nothing was sent. You can confirm again.')");
    assert.equal(await evaluate("hasText('Outcome unknown')"), false);
    await evaluate("api.confirmMode = 'conflict'; api.confirms.length = 0");
    await evaluate("clickButton('Confirm and send')");
    await waitFor("hasText('can no longer be used')");
    assert.match(await evaluate("document.querySelector('main').innerText"), /Nothing was sent to the model provider/);
    assert.equal(await evaluate("hasText('Outcome unknown')"), false);
  });

  await t.test("an interrupted sign-out keeps the replay page locked", async () => {
    await evaluate("localStorage.setItem('noinxtraceLogoutPending:fixture', 'interrupted')");
    try {
      await send("Page.navigate", { url: `${origin}/traces/replay?project=${projectA}&trace=${trace}&span=${spans.ok}` });
      await waitFor("window.api && hasText('Sign-out was interrupted')");
      assert.equal(await evaluate("api.sessionReads ?? 0"), 0);
      assert.equal(await evaluate("document.querySelector('textarea')"), null);
      assert.deepEqual(await evaluate("api.previews"), []);
    } finally {
      await evaluate("localStorage.removeItem('noinxtraceLogoutPending:fixture')");
    }
  });

  await t.test("malformed API responses are rejected without showing their content", async () => {
    await ready();
    await evaluate("api.previewMode = 'malformed'");
    await type("Anything");
    await evaluate("clickButton('Preview replay')");
    await waitFor("hasText('could not validate')");
    assert.match(await evaluate("document.querySelector('main').innerText"), /Nothing was sent to the model provider/);
    assert.equal(await evaluate("hasText('private-error-marker') || hasText('Review before sending')"), false);
    await evaluate("api.previewMode = 'denied'");
    await evaluate("clickButton('Preview replay')");
    await waitFor("hasText('Replay is unavailable for this span')");
    await evaluate("api.previewMode = 'ok'; api.confirmMode = 'malformed'");
    await evaluate("clickButton('Preview replay')");
    await waitFor("hasText('Review before sending')");
    await evaluate("clickButton('Confirm and send')");
    await waitFor("hasText('Outcome unknown')");
    assert.equal(await evaluate("hasText('private-error-marker')"), false);
    assert.equal(await evaluate("api.confirms.length"), 1);
  });

  await t.test("a result that is still running is polled with status reads, never resent", async () => {
    await ready();
    // The handle and every status read stay "dispatching" until the test releases them, so the
    // intermediate state cannot be missed.
    await evaluate("api.confirmMode = 'dispatching'; api.statusMode = 'dispatching'; api.statusReads.length = 0");
    await previewed();
    await evaluate("clickButton('Confirm and send')");
    await waitFor("hasText('Replay dispatching')");
    await waitFor("api.statusReads.length >= 2");
    assert.equal(await evaluate("hasText('Replay dispatching')"), true);
    assert.equal(await evaluate("api.confirms.length"), 1);
    await evaluate("api.statusMode = 'succeeded'");
    await waitFor("hasText('Replay succeeded')");
    assert.equal(await evaluate("api.confirms.length"), 1);
    assert.match(await evaluate("api.statusReads[0]"), /^\/v1\/replay\/99999999-9999-9999-9999-999999999999\?project_id=/);
  });
});
