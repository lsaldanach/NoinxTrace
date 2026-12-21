import assert from "node:assert/strict";
import { test } from "node:test";

import { browserPath, openBrowser } from "./chromium.mjs";
import { startProductionServer } from "./production-server.mjs";

const hostile = '<img src="/fixture-captured-resource"> [fixture](/fixture-captured-resource)';

function installDouble(hostile) {
  const nativeFetch = window.fetch;
  const project_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
  const trace_id = "11111111-1111-1111-1111-111111111111";
  const id = (index) => `00000000-0000-0000-0000-${String(index).padStart(12, "0")}`;
  const start = Date.parse("2026-12-18T10:00:00Z");
  const startedAt = (offset) => {
    const micros = offset + 125;
    const date = new Date(start + Math.floor(micros / 1_000)).toISOString();
    return date.slice(0, -1) + String(micros % 1_000).padStart(3, "0") + "Z";
  };
  const span = (index, fields = {}) => ({
    span_id: id(index + 1), parent_span_id: index ? id(1) : null, parent_missing: false,
    name: `Operation ${index}`, kind: "agent", status: "success", started_at: startedAt(index * 1_000),
    duration_ns: 1_000_000, provider: null, model: null, input_tokens: null, output_tokens: null,
    events: null, input: null, output: null, error: null, capture_policy_version: 1, ...fields,
  });
  const spans = Array.from({ length: 2_000 }, (_, index) => span(index));
  spans[0] = span(0, { name: "Root", duration_ns: 10_000_000 });
  spans[1] = span(1, {
    name: `First child ${hostile}`, started_at: startedAt(250), duration_ns: 4_000_000,
    kind: "tool", status: "error", error: { class: "FixtureError", code: "TEST_FAILURE" },
    input: { state: "masked", value: "excluded-body" }, output: { state: "omitted" },
    provider: hostile, input_tokens: 0, events: [{ name: hostile, offset_ns: 100 }],
  });
  // Exercise presentation of a truncated state. The current repository masks it before projection.
  spans[2] = span(2, {
    name: "Concurrent child", kind: "model", started_at: startedAt(1_000), duration_ns: 5_000_000,
    input: { state: "truncated" },
  });
  spans[3] = span(3, { name: "Instant child", started_at: startedAt(2_000), duration_ns: 0 });
  spans[4] = span(4, { name: "Waiting child", started_at: startedAt(3_000), parent_span_id: id(2_001), parent_missing: true });

  const api = window.waterfallFixture = { details: [], unexpected: [], violations: [], parentArrived: false };
  document.addEventListener("securitypolicyviolation", (event) => api.violations.push(event.violatedDirective));
  window.fetch = async (path, options) => {
    const url = new URL(path, location.origin);
    if (url.origin === location.origin && (url.pathname.startsWith("/_next/") || url.pathname === "/traces/states")) {
      return nativeFetch(path, options);
    }
    if (url.pathname === "/v1/session") return Response.json({
      csrf_token: "fixture-proof", expires_at: new Date(Date.now() + 300_000).toISOString(),
      idle_timeout_seconds: 1_800, memberships: [{ project_id, name: "Synthetic", role: "viewer" }],
    });
    if (options?.method || url.origin !== location.origin || url.searchParams.get("project_id") !== project_id) {
      api.unexpected.push(url.pathname);
      return new Response(null, { status: 404 });
    }
    const summary = {
      trace_id, started_at: startedAt(0), span_count: spans.length + Number(api.parentArrived),
      error_count: 1, input_tokens: 0, output_tokens: 0,
    };
    if (url.pathname === "/v1/traces") return Response.json({ traces: [summary], next_cursor: null });
    if (url.pathname === `/v1/traces/${trace_id}`) {
      const offset = Number(url.searchParams.get("cursor")?.slice("page-".length) ?? 0);
      api.details.push(offset);
      const rows = api.parentArrived ? [
        ...spans.slice(0, 4),
        span(2_000, { name: "Late parent", started_at: startedAt(2_500), parent_span_id: null }),
        { ...spans[4], parent_missing: false }, ...spans.slice(5),
      ] : spans;
      return Response.json({
        trace: { ...summary, partial: true, graph_checked: false },
        spans: rows.slice(offset, offset + 25),
        next_cursor: offset + 25 < rows.length ? `page-${offset + 25}` : null,
      });
    }
    api.unexpected.push(url.pathname);
    return new Response(null, { status: 404 });
  };
}

test("waterfall and span inspector in Chromium", {
  skip: !browserPath && "Set CHROME_PATH to an installed Chromium browser",
}, async (t) => {
  const origin = await startProductionServer(t);
  const { send, evaluate, waitFor, key } = await openBrowser(t);
  await send("Page.addScriptToEvaluateOnNewDocument", { source: `(${installDouble})(${JSON.stringify(hostile)})` });
  const resize = (width) => send("Emulation.setDeviceMetricsOverride", {
    width, height: 860, deviceScaleFactor: 1, mobile: false,
  });
  const rows = "document.querySelectorAll('.waterfall-row')";
  const active = "document.activeElement";
  const inspector = "document.querySelector('.span-inspector')";
  const next = "document.querySelector('dialog .trace-pagination button:last-child')";
  const previous = "document.querySelector('dialog .trace-pagination button:first-child')";
  const refresh = "Array.from(document.querySelectorAll('dialog button')).find((button) => button.textContent === 'Refresh spans')";
  const fits = "document.documentElement.scrollWidth <= innerWidth && (() => {"
    + "const dialog = document.querySelector('dialog'); const waterfall = dialog.querySelector('.waterfall-scroll');"
    + "return dialog.scrollWidth <= dialog.clientWidth && waterfall.scrollWidth <= waterfall.clientWidth; })()";

  await resize(390);
  await send("Page.navigate", { url: origin + "/traces" });
  await waitFor("document.querySelector('.trace-open')");
  await evaluate("document.querySelector('.trace-open').click()");
  await waitFor(`${rows}.length === 25`);

  await t.test("shared trace origin, overlapping siblings and zero-duration marker at both widths", async () => {
    for (const width of [390, 1_440]) {
      await resize(width);
      assert.ok(await evaluate(fits));
      const geometry = await evaluate(`Array.from(${rows}).slice(0, 4).map((row) => {
        const track = row.querySelector('.waterfall-track').getBoundingClientRect();
        const bar = row.querySelector('.waterfall-track > span').getBoundingClientRect();
        return { x: track.x, left: bar.x - track.x, right: bar.right - track.x,
          width: bar.width, text: row.innerText, track: track.width };
      })`);
      const [root, first, concurrent, instant] = geometry;
      for (const item of geometry) assert.equal(item.x, root.x);
      assert.equal(root.left, 0);
      assert.ok(first.left > 0 && first.left < concurrent.left && first.right > concurrent.left);
      assert.ok(Math.abs(first.left / first.track - 0.25 / 25) < 0.002);
      assert.ok(Math.abs(first.width / first.track - 4 / 25) < 0.002);
      assert.equal(instant.width, 4);
      assert.match(instant.text, /\+2 ms\s+0 ms/);
      assert.equal(await evaluate(`${rows}[3].querySelector('.waterfall-instant') !== null`), true);
      assert.match(await evaluate(`${rows}[2].innerText`), /Truncated capture/);
      assert.match(await evaluate(`${rows}[4].innerText`), /Missing parent/);
      assert.equal(await evaluate("document.querySelector('.waterfall-axis').innerText.includes('25 ms')"), true);
    }
  });

  await t.test("keyboard expansion renders only inert text and labels missing, truncated and late data", async () => {
    await resize(390);
    await evaluate(`${refresh}.focus()`);
    await key("Tab", 9);
    assert.equal(await evaluate(`${active} === ${rows}[0]`), true);
    await key("End", 35);
    assert.equal(await evaluate(`${active} === ${rows}[24]`), true);
    await key("Home", 36);
    await key("ArrowDown", 40);
    assert.equal(await evaluate(`${active} === ${rows}[1]`), true);
    await key("Enter", 13);
    await waitFor(`${inspector}.textContent.includes('First child')`);
    assert.equal(await evaluate(`${rows}[1].getAttribute('aria-current')`), "true");

    const expected = [
      [/Status/, /FixtureError.*TEST_FAILURE/s],
      [/Tool arguments and result/, /Arguments.*Masked.*Result.*Omitted/s],
      [/Usage/, /Input tokens\s*0\s*Output tokens\s*Missing/s],
      [/Events/, /fixture-captured-resource/],
    ];
    for (const [label, content] of expected) {
      await key("Tab", 9);
      assert.match(await evaluate(`${active}.innerText`), label);
      await key("Enter", 13);
      assert.match(await evaluate(`${active}.parentElement.open ? ${active}.parentElement.innerText : ''`), content);
    }

    const inspected = await evaluate(`${inspector}.innerText`);
    assert.ok(inspected.includes(hostile));
    assert.doesNotMatch(inspected, /excluded-body/);
    assert.equal(await evaluate("document.querySelector('dialog img, dialog a, dialog iframe, dialog script') !== null"), false);
    assert.equal(await evaluate("performance.getEntriesByType('resource').some(({name}) => name.includes('fixture-captured-resource'))"), false);
    assert.deepEqual(await evaluate("waterfallFixture.unexpected"), []);
    assert.deepEqual(await evaluate("waterfallFixture.violations"), []);

    await evaluate(`${rows}[2].click()`);
    await waitFor(`${inspector}.textContent.includes('Concurrent child')`);
    await evaluate(`${inspector}.querySelectorAll('summary')[1].click()`);
    assert.match(await evaluate(`${inspector}.innerText`), /Messages.*Truncated.*Missing capture state/s);
    assert.equal(await evaluate(`${inspector}.querySelectorAll('details[open]').length`), 1);

    await evaluate(`waterfallFixture.parentArrived = true; ${next}.click()`);
    await waitFor(`waterfallFixture.details.at(-1) === 25 && ${rows}.length === 25`);
    await evaluate(`${previous}.click()`);
    await waitFor("document.querySelector('dialog').innerText.includes('Parent arrived late')");
    assert.match(await evaluate(`${rows}[5].innerText`), /Waiting child.*Parent arrived late/s);
    assert.doesNotMatch(await evaluate(`${rows}[5].innerText`), /Missing parent/);
    await evaluate(`${rows}[5].click()`);
    await waitFor(`${inspector}.innerText.includes('Waiting child')`);
    await evaluate(`${refresh}.click()`);
    await waitFor(`${inspector}?.innerText.includes('Parent arrived late')`);
    assert.deepEqual(await evaluate("waterfallFixture.details"), [0, 25, 0, 0]);
  });

  await t.test("a long trace keeps one bounded page mounted and reaches the end at both widths", async () => {
    assert.match(await evaluate("document.querySelector('dialog').innerText"), /2001 spans/);
    for (let offset = 25; offset <= 2_000; offset += 25) {
      if (offset === 1_000) await resize(1_440);
      await evaluate(`${next}.click()`);
      await waitFor(`waterfallFixture.details.at(-1) === ${offset} && ${rows}.length > 0`);
      assert.ok(await evaluate(`${rows}.length <= 25 && ${fits}`));
    }
    for (const width of [1_440, 390]) {
      await resize(width);
      assert.ok(await evaluate(fits));
      assert.equal(await evaluate(`${rows}.length`), 1);
      assert.match(await evaluate(`${rows}[0].innerText`), /Operation 1999.*\+1,999 ms/s);
      assert.equal(await evaluate(`${next}.disabled`), true);
    }
    assert.equal(await evaluate("waterfallFixture.details.length"), 84);
    await key("Escape", 27);
    await waitFor("!document.querySelector('dialog')");
  });
});
