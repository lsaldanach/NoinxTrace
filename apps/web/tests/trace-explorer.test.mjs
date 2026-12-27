import assert from "node:assert/strict";
import { test } from "node:test";

import { browserPath, openBrowser } from "./chromium.mjs";
import { startProductionServer } from "./production-server.mjs";

const projectA = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
const projectB = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb";
const traceA = "11111111-1111-1111-1111-111111111111";
const traceB = "22222222-2222-2222-2222-222222222222";

// Install before hydration. Deliberately ignore aborts to exercise stale completions.
function installDouble(projectA, projectB, traceA, traceB) {
  const nativeFetch = window.fetch;
  const api = window.api = { reads: [], searches: [], deletes: [], sessionReads: 0, proof: "test-proof" };
  const memberships = [
    { project_id: projectA, name: "Alpha", role: "viewer" },
    { project_id: projectB, name: "Beta", role: "operator" },
  ];
  const failure = (status) => Response.json({ message: "private-error-marker" }, { status });
  window.fetch = async (path, options) => {
    if (typeof path !== "string" || !path.startsWith("/v1/")) return nativeFetch(path, options);
    if (options.credentials !== "same-origin" || options.mode !== "same-origin"
      || options.cache !== "no-store" || options.redirect !== "error") return failure(400);
    const url = new URL(path, location.origin);
    if (url.pathname === "/v1/session") {
      if (options.method === "POST") {
        if (JSON.parse(options.body).password !== "fixture-password") return failure(401);
        document.cookie = "fixture=active; Path=/; SameSite=Strict";
      }
      if (!document.cookie.includes("fixture=active")) return failure(401);
      if (options.method === "DELETE") {
        const proof = options.headers["X-CSRF-Token"];
        api.deletes.push(proof);
        if (proof !== api.proof) return failure(403);
        if (api.delayLogout) await new Promise((resolve) => { api.releaseLogout = resolve; });
        if (api.failLogout) return failure(503);
        document.cookie = "fixture=; Path=/; Max-Age=0";
        return new Response(null, { status: 204 });
      }
      if ((options.method ?? "GET") === "GET") api.sessionReads++;
      return Response.json({
        csrf_token: api.proof, memberships: api.noAccess ? [] : memberships,
        expires_at: new Date(Date.now() + (api.lifetime ?? 300_000)).toISOString(),
        idle_timeout_seconds: 1800,
      });
    }
    const params = url.searchParams;
    const project = params.get("project_id");
    if (![projectA, projectB].includes(project)) return failure(404);
    const trace_id = project === projectA ? traceA : traceB;
    if (url.pathname === "/v1/traces/search") {
      const body = JSON.parse(options.body);
      api.searches.push({ path, body, method: options.method, proof: options.headers["X-CSRF-Token"] });
      if (api.delay) {
        api.delay = false;
        await new Promise((resolve) => { api.release = resolve; });
        api.aborted = options.signal.aborted;
      }
      if (api.status) {
        const status = api.status;
        api.status = 0;
        return failure(status);
      }
      const hit = (span_id, snippet) => ({
        trace_id, span_id, started_at: "2026-12-18T10:00:00.000000Z", matches: [{ field: "input", snippet }],
      });
      if (api.noHits) return Response.json({ hits: [], next_cursor: null });
      // The second page holds a span that the first detail page does not.
      if (body.cursor) return Response.json({ hits: [hit(projectB, "later snippet")], next_cursor: null });
      return Response.json({
        hits: [hit(trace_id, '<img src="x" onerror="window.pwned = 1">\u202eprivate-snippet')], next_cursor: "search-cursor",
      });
    }
    const summary = {
      trace_id, started_at: "2026-12-18T10:00:00.000000Z", span_count: 2, error_count: 1,
      input_tokens: 20, output_tokens: 12,
    };
    api.reads.push(path);
    if (api.delay) {
      api.delay = false;
      await new Promise((resolve) => { api.release = resolve; });
      api.aborted = options.signal.aborted;
    }
    if (api.status) {
      const status = api.status;
      api.status = 0;
      return failure(status);
    }
    if (url.pathname === "/v1/traces") {
      const empty = params.get("status") === "cancelled";
      return Response.json({
        traces: empty ? [] : [summary],
        next_cursor: empty || params.has("cursor") ? null : "fixture-cursor",
      });
    }
    if (url.pathname === "/v1/metrics" && params.get("trace_id") === trace_id) {
      return Response.json({
        trace_count: 1, elapsed_trace_ns_sum: 1_000, span_duration_ns_sum: 1_000,
        leaf_model_calls: 0, known_input_tokens: null, known_output_tokens: null,
        missing_input_calls: 0, missing_output_calls: 0, unknown_cost_calls: 0,
        unknown_cost_by_reason: {}, estimated_spend: [],
      });
    }
    if (url.pathname !== "/v1/traces/" + trace_id) return failure(404);
    return Response.json({
      trace: { ...summary, partial: false, graph_checked: true },
      spans: [{
        span_id: trace_id, name: params.has("cursor") ? "second span" : "<b>private-prompt</b>",
        kind: "agent", status: "error", duration_ns: 1000, started_at: summary.started_at,
        parent_span_id: null, parent_missing: false, provider: null, model: null,
        input_tokens: null, output_tokens: null, events: null, error: null, capture_policy_version: 1,
        input: { state: "masked", value: "excluded-marker" }, output: null,
      }],
      next_cursor: params.has("cursor") ? null : "detail-cursor",
    });
  };
  window.choose = (selector, value) => {
    const field = document.querySelector(selector);
    field.value = value;
    field.dispatchEvent(new Event("change", { bubbles: true }));
  };
  window.login = (password = "fixture-password") => {
    document.querySelector("input").value = "fictional-user";
    document.querySelector("input[type=password]").value = password;
    document.querySelector("form").requestSubmit();
  };
  window.search = (terms) => {
    document.querySelector("input[type=search]").value = terms;
    document.querySelector("form[role=search]").requestSubmit();
  };
  window.clickButton = (label) => Array.from(document.querySelectorAll("button"))
    .find((button) => button.textContent === label).click();
  window.hasText = (text) => document.body?.innerText.includes(text);
}

test("the dashboard forwards trace search to the API by its own rewrite", async () => {
  process.env.NOINXTRACE_API_ORIGIN = "http://api.invalid";
  const { default: config } = await import("../next.config.ts");
  const rule = (await config.rewrites()).find(({ source }) => source === "/v1/traces/search");
  assert.equal(rule?.destination, "http://api.invalid/v1/traces/search");
});

test("scoped explorer in Chromium", {
  skip: !browserPath && "Set CHROME_PATH to an installed Chromium browser",
}, async (t) => {
  const origin = await startProductionServer(t);
  const { send, evaluate, waitFor, key } = await openBrowser(t);
  await send("Page.addScriptToEvaluateOnNewDocument", {
    source: `(${installDouble})(...${JSON.stringify([projectA, projectB, traceA, traceB])})`,
  });
  const resize = (width) => send("Emulation.setDeviceMetricsOverride", {
    width, height: 860, deviceScaleFactor: 1, mobile: false,
  });
  const login = async () => {
    await waitFor("document.querySelector('input[type=password]')");
    await evaluate("login()");
    await waitFor(`hasText('${traceA}')`);
  };
  const status = (value) => evaluate(`choose('[aria-label="Filter by span status"]', '${value}')`);
  const project = (id) => evaluate(`choose('.project-field select', '${id}')`);
  const noPrivateHistory = async () => {
    const state = await evaluate("JSON.stringify([location.href, history.state, sessionStorage, localStorage])");
    assert.doesNotMatch(state, /private-prompt|fixture-password|test-proof|fictional-user|fixture-cursor|detail-cursor|excluded-marker/);
  };

  await resize(390);
  await send("Page.navigate", { url: origin + "/traces" });
  await waitFor("document.querySelector('input[type=password]')");
  await evaluate("login('wrong')");
  await waitFor("hasText('incorrect')");
  assert.equal(await evaluate("document.querySelector('input[type=password]').value"), "");
  await login();
  assert.ok(await evaluate("document.documentElement.scrollWidth <= innerWidth"));
  await status("error");
  await evaluate(`choose('[aria-label="Time range"]', '7')`);
  await waitFor("api.reads.at(-1).includes('started_from') && document.querySelector('.trace-open')");
  await evaluate("clickButton('Next')");
  await waitFor("hasText('Page 2')");
  assert.match(await evaluate("api.reads.at(-1)"), /cursor=fixture-cursor.*status=error/);
  await evaluate("clickButton('Previous')");
  await waitFor("hasText('Page 1')");
  await evaluate("document.querySelector('.trace-open').focus()");
  await key("Enter", 13);
  await waitFor("hasText('<b>private-prompt</b>')");
  assert.equal(await evaluate("document.querySelector('dialog b') || hasText('excluded-marker')"), false);
  await evaluate("document.querySelector('dialog .trace-pagination button:last-child').click()");
  await waitFor("hasText('second span')");
  await noPrivateHistory();
  await key("Escape", 27);
  await waitFor("!document.querySelector('dialog') && document.activeElement.matches('.trace-open')");
  await evaluate("window.beforeReload = true");
  await send("Page.reload");
  await waitFor("!window.beforeReload && window.api?.reads.length && document.querySelector('.trace-open')");
  assert.match(await evaluate("api.reads[0]"), /status=error.*started_from=.*started_before=/);
  await resize(1440);
  assert.ok(await evaluate("document.documentElement.scrollWidth <= innerWidth"));

  await evaluate("api.delay = true");
  await status("success");
  await waitFor("api.release && hasText('Loading traces')");
  await project(projectB);
  await waitFor(`hasText('${traceB}')`);
  await evaluate("api.release()");
  await waitFor("api.aborted");
  assert.equal(await evaluate(`hasText('${traceA}')`), false);
  assert.equal(await evaluate("api.reads.at(-1)"), "/v1/traces?project_id=" + projectB);
  await status("cancelled");
  await waitFor("hasText('No matching traces')");
  await evaluate("api.status = 503; clickButton('Reset filters')");
  await waitFor("hasText('Retry')");
  assert.equal(await evaluate("hasText('private-error-marker')"), false);
  await evaluate("clickButton('Retry')");
  await waitFor(`hasText('${traceB}')`);
  await evaluate("api.status = 404; document.querySelector('.trace-open').click()");
  await waitFor("hasText('Refresh access')");
  assert.equal(await evaluate(`hasText('${traceB}')`), false);
  await project(projectA);
  await waitFor(`hasText('${traceA}')`);
  await evaluate("api.status = 401; clickButton('Next')");
  await waitFor("hasText('session expired')");
  assert.equal(await evaluate(`hasText('${traceA}')`), false);

  await evaluate("api.noAccess = true; login()");
  await waitFor("hasText('No project access')");
  await evaluate("clickButton('Sign out')");
  await waitFor("document.querySelector('input[type=password]')");
  await evaluate("api.noAccess = false; api.lifetime = 1000");
  await login();
  await waitFor("hasText('session expired')");
  await evaluate("api.lifetime = 300000");
  await login();
  await evaluate("api.failLogout = true; clickButton('Sign out')");
  await waitFor("hasText('Retry sign-out')");
  assert.equal(await evaluate(`hasText('${traceA}')`), false);
  await evaluate("api.proof = 'replacement'; clickButton('Retry sign-out')");
  await waitFor("hasText('Check current session')");
  assert.equal(await evaluate("api.deletes.at(-1)"), "test-proof");
  await evaluate("api.failLogout = false; clickButton('Check current session')");
  await waitFor(`hasText('${traceA}')`);

  // Keep an authenticated entry behind the current one and navigate back to it after logout.
  await send("Page.navigate", { url: origin + "/traces?visit=second" });
  await waitFor(`location.search && window.hasText?.('${traceA}')`);
  await evaluate("clickButton('Sign out')");
  await waitFor("document.querySelector('input[type=password]')");
  assert.deepEqual(await evaluate("api.deletes"), ["test-proof"]);
  await evaluate("history.back()");
  await waitFor("!location.search && document.querySelector('input[type=password]')");
  assert.equal(await evaluate(`hasText('${traceA}') || hasText('${traceB}')`), false);
  await noPrivateHistory();
});

test("prompt and response search in Chromium", {
  skip: !browserPath && "Set CHROME_PATH to an installed Chromium browser",
}, async (t) => {
  const origin = await startProductionServer(t);
  const { send, evaluate, waitFor, key } = await openBrowser(t);
  await send("Page.addScriptToEvaluateOnNewDocument", {
    source: `(${installDouble})(...${JSON.stringify([projectA, projectB, traceA, traceB])})`,
  });
  await send("Emulation.setDeviceMetricsOverride", { width: 375, height: 860, deviceScaleFactor: 1, mobile: false });
  const search = (terms = "private-term, second phrase") => evaluate(`search('${terms}')`);
  const found = () => waitFor("hasText('private-snippet')");
  const gone = () => evaluate(`!hasText('private-snippet') && !document.querySelector('.search-hits')
    && !(document.querySelector('input[type=search]')?.value)`);
  const noPrivateState = async () => {
    const state = await evaluate(`JSON.stringify([location.href, history.state, { ...sessionStorage }, { ...localStorage },
      document.cookie, document.title])`);
    assert.doesNotMatch(state, /private-term|second phrase|private-snippet|search-cursor|test-proof/);
  };
  const login = async () => {
    await waitFor("document.querySelector('input[type=password]')");
    await evaluate("login()");
    await waitFor(`hasText('${traceA}')`);
  };

  await send("Page.navigate", { url: origin + "/traces" });
  await login();
  assert.equal(await evaluate("document.querySelector('input[type=search]').labels[0].textContent"),
    "Search prompts and responses");
  await search("q");
  await waitFor("hasText('2 to 64 characters')");
  assert.equal(await evaluate(`api.searches.length === 0
    && document.querySelector('input[type=search]').getAttribute('aria-invalid') === 'true'`), true);

  await search();
  await found();
  assert.deepEqual(await evaluate("api.searches"), [{
    path: `/v1/traces/search?project_id=${projectA}`, body: { terms: ["private-term", "second phrase"] },
    method: "POST", proof: "test-proof",
  }]);
  // Captured text stays text, and direction controls are labelled.
  assert.equal(await evaluate(`hasText('<img src="x"') && !document.querySelector('.search-hits img')
    && !window.pwned && Boolean(document.querySelector('.search-snippet .bidi-control'))`), true);
  assert.equal(await evaluate("document.querySelector('.search-status').textContent"), "1 matching span shown");
  assert.ok(await evaluate("document.documentElement.scrollWidth <= innerWidth"));
  await noPrivateState();

  await evaluate("clickButton('Load more')");
  await waitFor("hasText('later snippet')");
  assert.equal(await evaluate("api.searches.at(-1).body.cursor"), "search-cursor");
  assert.equal(await evaluate("document.querySelectorAll('.search-hits li').length"), 2);
  assert.equal(await evaluate(`document.activeElement === document.querySelectorAll('.search-hits button')[1]`), true);
  assert.equal(await evaluate("hasText('Load more')"), false);

  await key("Enter", 13);
  await waitFor("hasText('not on this page')");
  await key("Escape", 27);
  await waitFor("!document.querySelector('dialog') && document.activeElement.closest('.search-hits')");
  await evaluate("document.querySelector('.search-hits button').click()");
  await waitFor("document.querySelector('.span-inspector')");
  assert.equal(await evaluate("hasText('not on this page')"), false);
  await noPrivateState();
  await key("Escape", 27);
  await waitFor("!document.querySelector('dialog')");

  await evaluate(`choose('[aria-label="Time range"]', '7')`);
  await waitFor("api.searches.at(-1).body.started_from");
  await found();
  assert.deepEqual(await evaluate("Object.keys(api.searches.at(-1).body).sort()"),
    ["started_before", "started_from", "terms"]);

  await evaluate("clickButton('Clear search')");
  await waitFor("document.querySelector('.trace-open') && hasText('Recent traces')");
  assert.equal(await gone(), true);
  assert.equal(await evaluate("document.activeElement.type"), "search");

  await evaluate("api.noHits = true");
  await search();
  await waitFor("hasText('No results')");
  await evaluate("api.noHits = false; api.status = 404");
  await search();
  await waitFor("hasText('set-search')");
  assert.equal(await evaluate(`hasText('${projectA} --enable') && !hasText('private-error-marker') && !hasText('Retry')`), true);
  await evaluate("api.status = 429");
  await search();
  await waitFor("hasText('Search is busy')");
  await evaluate("clickButton('Retry')");
  await found();
  await evaluate("api.status = 400");
  await search();
  await waitFor("hasText('was not accepted')");
  await evaluate("api.status = 503");
  await search();
  await waitFor(`hasText("Couldn't search.")`);
  assert.equal(await evaluate("hasText('private-error-marker')"), false);

  // A reply that arrives after the search was cleared is dropped.
  await evaluate("api.delay = true");
  await search();
  await waitFor("api.release && hasText('Searching')");
  await evaluate("clickButton('Clear search')");
  await evaluate("api.release()");
  await waitFor("api.aborted && document.querySelector('.trace-open')");
  assert.equal(await gone(), true);

  await search();
  await found();
  await evaluate(`choose('.project-field select', '${projectB}')`);
  await waitFor(`hasText('${traceB}')`);
  assert.equal(await gone(), true);

  await search();
  await found();
  await evaluate("api.status = 401");
  await search();
  await waitFor("hasText('session expired')");
  assert.equal(await gone(), true);
  await noPrivateState();

  await login();
  assert.equal(await gone(), true);
  await search();
  await found();
  await evaluate("clickButton('Sign out')");
  await waitFor("document.querySelector('input[type=password]')");
  assert.equal(await gone(), true);

  await login();
  await search();
  await found();
  await evaluate("dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))");
  assert.equal(await gone(), true);
  await noPrivateState();
});

test("pending sign-out protects both tabs until a successful retry", {
  skip: !browserPath && "Set CHROME_PATH to an installed Chromium browser",
}, async (t) => {
  const origin = await startProductionServer(t);
  const first = await openBrowser(t);
  const second = await first.openTab();
  for (const tab of [first, second]) {
    await tab.send("Page.addScriptToEvaluateOnNewDocument", {
      source: `(${installDouble})(...${JSON.stringify([projectA, projectB, traceA, traceB])})`,
    });
  }
  await first.send("Page.navigate", { url: origin + "/traces" });
  await first.waitFor("document.querySelector('input[type=password]')");
  await first.evaluate("login()");
  await first.waitFor(`hasText('${traceA}')`);
  await second.send("Page.navigate", { url: origin + "/traces" });
  await second.waitFor(`hasText('${traceA}')`);

  await first.evaluate("api.delayLogout = true; api.failLogout = true; clickButton('Sign out')");
  await first.waitFor("api.releaseLogout");
  await second.waitFor("hasText('Check current session')");
  await second.evaluate("clickButton('Check current session')");
  await second.waitFor("hasText('Check current session')");
  assert.equal(await second.evaluate(`api.sessionReads === 1 && !hasText('${traceA}')`), true);

  await first.evaluate("api.releaseLogout()");
  await first.waitFor("hasText('Retry sign-out')");
  await second.evaluate("window.beforeReload = true");
  await second.send("Page.reload");
  await second.waitFor("!window.beforeReload && window.hasText?.('Check current session')");
  assert.equal(await second.evaluate("document.cookie.includes('fixture=active')"), true);
  assert.equal(await second.evaluate(`!api.sessionReads && !api.reads.length && !hasText('${traceA}')`), true);

  await first.evaluate("api.delayLogout = false; api.failLogout = false; clickButton('Retry sign-out')");
  await first.waitFor("document.querySelector('input[type=password]')");
  await second.waitFor("document.querySelector('input[type=password]')");
  assert.deepEqual(await first.evaluate("api.deletes"), ["test-proof", "test-proof"]);
  await second.evaluate("login()");
  await second.waitFor(`hasText('${traceA}')`);
});
