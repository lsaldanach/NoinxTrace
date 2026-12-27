import assert from "node:assert/strict";
import { test } from "node:test";

import { browserPath, openBrowser } from "./chromium.mjs";
import { startProductionServer } from "./production-server.mjs";

const id = (n) => `00000000-0000-0000-0000-${String(n).padStart(12, "0")}`;
const ids = { project: id(1), otherProject: id(2), dataset: id(3), revision: id(4), candidate: id(5), baseline: id(6), standalone: id(7) };
const literal = '<img src="/synthetic-eval-asset"> [text](/synthetic-eval-asset)';

function mockApi(ids, literal) {
  const api = window.api = { reads: [], unexpected: [], violations: [], state: "queued" };
  window.hasText = (text) => document.querySelector("main").innerText.includes(text);
  document.addEventListener("securitypolicyviolation", (event) => api.violations.push(event.violatedDirective));
  const nativeFetch = window.fetch;
  const failure = (status) => Response.json({ message: "discard-error-body" }, { status });
  const capture = { provenance: "capture", source_trace_id: ids.project, source_span_id: ids.dataset };
  const caseCount = 12;
  const thresholds = { min_pass_bp: 9000, max_regressions: 0 };
  const cases = Array.from({ length: caseCount }, (_, index) => ({
    position: index + 1, provenance: "synthetic", input: { fixture: index + 1 }, expected_output: null,
  }));
  cases[0] = { position: 1, ...capture, lineage_status: "available", input: `[REDACTED] ${literal}`, expected_output: "Approved fixture" };
  cases[2] = { position: 3, ...capture, lineage_status: "available", private_value: "discard-withheld-value" };
  cases[3] = { position: 4, ...capture, lineage_status: "tombstoned" };
  const evaluators = [{ kind: "json_validity", version: 1 }, { kind: "bounded_regex", version: 1, pattern: "discard-setting" }];
  const scores = (position, isBaseline, hasBaseline) => {
    const baseline = position === 2 ? "fail" : "pass";
    const first = position === 2 && isBaseline ? "fail" : "pass";
    const second = isBaseline ? "pass" : ({ 2: "fail", 3: "skipped", 4: "error", 11: "fail" }[position] ?? "pass");
    const outcome = second === "pass" ? first : second;
    const code = { skipped: "content_unavailable", error: "regex_budget_exhausted" }[second] ?? null;
    return {
      position, outcome, baseline_outcome: hasBaseline ? baseline : null,
      regressed: hasBaseline && baseline === "pass" && outcome !== "pass",
      candidate_output: "discard-run-content",
      evaluations: [
        { evaluator_index: 0, kind: "json_validity", version: 1, status: second === "skipped" ? "skipped" : first,
          code: second === "skipped" ? code : first === "fail" ? "invalid_json" : null },
        { evaluator_index: 1, kind: "bounded_regex", version: 1, status: second, code, raw: "discard-evaluator-content" },
      ],
    };
  };

  window.fetch = async (path, options = {}) => {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin || !url.pathname.startsWith("/v1/")) return nativeFetch(path, options);
    const method = options.method ?? "GET";
    api.reads.push({ path: url.pathname, query: Object.fromEntries(url.searchParams), method });
    if (method !== "GET" || options.credentials !== "same-origin" || options.mode !== "same-origin"
      || options.cache !== "no-store" || options.redirect !== "error") {
      api.unexpected.push(url.pathname);
      return failure(400);
    }
    if (url.pathname === "/v1/session") return Response.json({
      csrf_token: "synthetic-proof", expires_at: new Date(Date.now() + 300_000).toISOString(), idle_timeout_seconds: 1800,
      memberships: [{ project_id: ids.project, name: "Alpha", role: "viewer" }, { project_id: ids.otherProject, name: "Beta", role: "viewer" }],
    });
    if (api.expired) return failure(401);
    if (url.searchParams.get("project_id") !== ids.project) return failure(404);
    if (url.pathname === "/v1/eval-runs") {
      const cursor = url.searchParams.get("cursor");
      if (url.searchParams.get("limit") !== "20" || (cursor !== null && cursor !== "next-page")) {
        api.unexpected.push(url.search);
        return failure(400);
      }
      if (api.listFails) return failure(503);
      if (api.holdList) await new Promise((resolve) => { api.releaseList = resolve; });
      const summary = (runId, label, state, extra = {}) => ({
        eval_run_id: runId, dataset_id: ids.dataset, revision_id: ids.revision, label, state, outcome: null,
        created_at: "2026-01-02T03:04:05.000006Z", expected_cases: caseCount, counts: null, baseline_run_id: null,
        private_value: "discard-list-value", ...extra,
      });
      if (api.listEmpty) return Response.json({ runs: [], next_cursor: null });
      if (cursor) return Response.json({
        runs: [summary(ids.standalone, "older run", "cancelled", { outcome: "cancelled" })], next_cursor: null,
      });
      return Response.json({
        runs: [
          summary(ids.candidate, literal, "completed", {
            outcome: "regressed", baseline_run_id: ids.baseline,
            counts: { pass: 8, fail: 2, skipped: 1, error: 1, regressed: 3 },
            ...(api.badList ? { counts: null } : {}),
          }),
          summary(ids.baseline, "baseline run", "queued"),
        ],
        next_cursor: "next-page",
      });
    }
    const runId = url.pathname.split("/").at(-1);
    if (url.pathname === `/v1/datasets/${ids.dataset}/revisions/${ids.revision}`) {
      if (api.holdRevision) await new Promise((resolve, reject) => {
        api.releaseRevision = resolve;
        options.signal.addEventListener("abort", () => { api.revisionAborted = true; reject(options.signal.reason); }, { once: true });
      });
      return Response.json({ dataset_id: ids.dataset, revision_id: ids.revision, version: 7, cases });
    }
    if (url.pathname === `/v1/eval-runs/${runId}` && [ids.candidate, ids.baseline, ids.standalone].includes(runId)) {
      if (runId === ids.baseline && api.baselineMissing) return failure(404);
      const after = Number(url.searchParams.get("after"));
      const limit = Number(url.searchParams.get("limit"));
      if (!Number.isInteger(after) || after < 0 || after >= caseCount || limit !== 10) {
        api.unexpected.push(url.search);
        return failure(400);
      }
      const isBaseline = runId === ids.baseline;
      const hasBaseline = runId === ids.candidate;
      const state = hasBaseline ? api.state : "completed";
      const high = Math.min(after + limit, caseCount);
      const response = {
        eval_run_id: runId, dataset_id: ids.dataset, revision_id: api.wrongRevision ? ids.dataset : ids.revision,
        state, outcome: null, expected_cases: caseCount, thresholds, evaluators,
        baseline_run_id: hasBaseline ? ids.baseline : null, counts: null, cases: [], reasons: [], next_after: null,
      };
      if (state === "completed") Object.assign(response, {
        outcome: isBaseline ? "passed" : "regressed",
        counts: isBaseline ? { pass: 11, fail: 1, skipped: 0, error: 0, regressed: 0 }
          : { pass: 8, fail: 2, skipped: 1, error: 1, regressed: hasBaseline ? 3 : 0 },
        reasons: isBaseline ? [] : ["incomplete", "evaluator_error", ...(hasBaseline ? ["regressed_cases"] : []), "below_threshold"],
        cases: Array.from({ length: high - after }, (_, index) => scores(after + index + 1, isBaseline, hasBaseline)),
        next_after: high < caseCount ? (api.badCursor ? after : high) : null,
      });
      if (state === "error") response.outcome = "infrastructure_error";
      return Response.json(response);
    }
    api.unexpected.push(url.pathname);
    return failure(404);
  };
}

test("evaluation review forwards only its read routes", async () => {
  process.env.NOINXTRACE_API_ORIGIN = "http://api.invalid";
  const { default: config } = await import("../next.config.ts");
  const uuid = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
  const sources = (await config.rewrites()).map((rule) => rule.source);
  assert.deepEqual(sources.filter((source) => /dataset|eval/.test(source)), [
    "/v1/eval-runs",
    `/v1/datasets/:datasetId(${uuid})/revisions/:revisionId(${uuid})`,
    `/v1/eval-runs/:runId(${uuid})`,
  ]);
});

test("the dashboard refuses anything but a read of the run list path", async (t) => {
  const origin = await startProductionServer(t);
  const paths = ["/v1/eval-runs", `/v1/eval-runs?project_id=${ids.project}`, "/v1/EVAL-RUNS", "/v1/Eval-Runs?x=1"];
  for (const path of paths) {
    for (const method of ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"]) {
      const response = await fetch(`${origin}${path}`, { method, redirect: "manual" });
      assert.equal(response.status, 405, `${method} ${path}`);
      assert.equal(response.headers.get("allow"), "GET, HEAD");
    }
    for (const method of ["GET", "HEAD"]) {
      const response = await fetch(`${origin}${path}`, { method });
      assert.notEqual(response.status, 405, `${method} ${path}`);
    }
  }
});

test("evaluation review uses scoped pages and supports keyboard-only comparison", {
  skip: !browserPath && "Set CHROME_PATH to an installed Chromium browser",
}, async (t) => {
  const origin = await startProductionServer(t);
  const { send, evaluate, waitFor, key } = await openBrowser(t);
  await send("Page.addScriptToEvaluateOnNewDocument", { source: `(${mockApi})(${JSON.stringify(ids)},${JSON.stringify(literal)})` });
  const tabTo = async (condition) => {
    for (let n = 0; n < 30; n++) {
      if (await evaluate(condition)) return;
      await key("Tab", 9);
    }
    assert.fail(`Unreachable by Tab: ${condition}`);
  };
  const button = (label) => tabTo(`document.activeElement.matches('button') && document.activeElement.innerText === ${JSON.stringify(label)}`);
  const enter = () => key("Enter", 13);
  const findText = (text) => waitFor(`hasText(${JSON.stringify(text)})`);
  const resize = (width) => send("Emulation.setDeviceMetricsOverride", { width, height: 860, deviceScaleFactor: 1, mobile: false });
  const open = async () => {
    await evaluate("window.stale = true");
    await send("Page.navigate", { url: `${origin}/traces/evaluations` });
    await waitFor("!window.stale && document.querySelectorAll('form input').length === 3");
    await tabTo("document.activeElement.matches('.review-manual summary')");
    await enter();
    await waitFor("document.querySelector('.review-manual').open");
  };
  const submit = async (runId) => {
    for (const [index, value] of [ids.dataset, ids.revision, runId].entries()) {
      await tabTo(`document.activeElement === document.querySelectorAll('form input')[${index}]`);
      await send("Input.insertText", { text: value });
      await key("Tab", 9);
    }
    await button("Review run");
    await enter();
  };
  const summary = async (index) => {
    await tabTo(`document.activeElement === document.querySelectorAll('.review-case summary')[${index}]`);
    await enter();
  };

  await resize(390);
  await open();
  await submit(ids.candidate);
  await findText("Pending (queued)");
  assert.equal(await evaluate("api.state"), "queued");
  assert.equal(await evaluate("hasText('0/12 cases scored') && hasText('Case 1 Pending')"), true);
  await evaluate("api.state = 'completed'");
  await button("Refresh results");
  await enter();
  await findText("Errored 1/12");
  assert.equal(await evaluate("hasText('Passed 8/12') && hasText('Failed 2/12') && hasText('Skipped 1/12') && hasText('Regressed 3/12')"), true);
  await button("Compare with baseline");
  await enter();
  await findText("Passed 11/12");
  assert.equal(await evaluate("document.activeElement.id"), "review-results");
  assert.match(await evaluate("document.querySelectorAll('.review-case summary')[2].innerText"), /Passed → Skipped · Regression/);
  assert.match(await evaluate("document.querySelectorAll('.review-case summary')[3].innerText"), /Passed → Errored · Regression/);
  await summary(0);
  assert.equal((await evaluate("Array.from(document.querySelectorAll('details[open] pre'), (node) => node.textContent)")).some((text) => text.includes(literal)), true);
  await findText("[REDACTED]");
  assert.equal(await evaluate("document.querySelector('details[open] img, details[open] a, details[open] script') === null"), true);
  await summary(1);
  await findText("invalid_json");
  await findText("Changed");
  assert.match(await evaluate("document.querySelectorAll('.review-case')[1].innerText"), /Failed → Failed/);
  await summary(2);
  await findText("Captured values unavailable under the current content policy.");
  await findText("content_unavailable");
  await summary(3);
  await findText("Capture snapshot removed.");
  await findText("regex_budget_exhausted");
  assert.equal(await evaluate("document.documentElement.scrollWidth <= innerWidth"), true);
  await resize(1440);
  assert.equal(await evaluate("document.documentElement.scrollWidth <= innerWidth"), true);
  assert.equal(await evaluate("!document.querySelector('main').textContent.includes('discard-')"), true);
  assert.equal(await evaluate("location.search + location.hash"), "");
  assert.equal(await evaluate("localStorage.length + sessionStorage.length"), 0);
  assert.equal(await evaluate("!performance.getEntriesByType('resource').some((entry) => entry.name.includes('/synthetic-eval-asset'))"), true);
  await button("Next page");
  await enter();
  await findText("Cases 11–12 of 12");
  assert.equal(await evaluate("[...document.querySelectorAll('.review-case')].length"), 2);
  assert.equal(await evaluate("[...document.querySelectorAll('button')].find((item) => item.innerText === 'Next page').disabled"), true);
  assert.deepEqual(await evaluate("api.reads.filter((read) => read.query.after === '10').map((read) => read.query.limit)"), ["10", "10"]);
  await button("Previous page");
  await enter();
  await findText("Cases 1–10 of 12");

  await evaluate("api.baselineMissing = true");
  await button("Refresh results");
  await enter();
  await findText("Baseline unavailable for this project.");
  assert.equal(await evaluate("hasText('Failed 2/12') && !hasText('Passed 11/12')"), true);
  await evaluate("api.badCursor = true");
  await button("Refresh results");
  await enter();
  await findText("Couldn't read evaluation results.");
  assert.equal(await evaluate("document.querySelectorAll('.review-case').length"), 0);
  assert.deepEqual(await evaluate("api.violations"), []);
  assert.deepEqual(await evaluate("api.unexpected"), []);

  await open();
  await submit(ids.standalone);
  await findText("No baseline linked to this run.");
  assert.equal(await evaluate("hasText('Failed 2/12') && !hasText('Compare with baseline')"), true);
  assert.equal(await evaluate("api.reads.filter((read) => read.path.startsWith('/v1/eval-runs/')).length"), 1);
  assert.equal(await evaluate("Array.from(document.querySelectorAll('main button')).every((item) => !/accept|promote|approve/i.test(item.innerText))"), true);
});

test("evaluation review clears protected state on scope changes, expiry and pending logout", {
  skip: !browserPath && "Set CHROME_PATH to an installed Chromium browser",
}, async (t) => {
  const origin = await startProductionServer(t);
  const { send, evaluate, waitFor } = await openBrowser(t);
  await send("Page.addScriptToEvaluateOnNewDocument", { source: `(${mockApi})(${JSON.stringify(ids)},${JSON.stringify(literal)})` });
  const route = `${origin}/traces/evaluations`;
  // The marker keeps a wait from matching the page being left.
  const open = async () => {
    await evaluate("window.stale = true");
    await send("Page.navigate", { url: route });
    await waitFor("!window.stale && window.hasText && document.querySelector('main')");
  };
  const submit = async () => {
    await waitFor("document.querySelectorAll('form input').length === 3");
    await evaluate(`[...document.querySelectorAll('form input')].forEach((field, index) => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(field, ${JSON.stringify([ids.dataset, ids.revision, ids.candidate])}[index]);
      field.dispatchEvent(new Event('input', { bubbles: true }));
    }); document.querySelector('button[type=submit]').click();`);
  };
  const refresh = () => evaluate("[...document.querySelectorAll('button')].find((item) => item.innerText === 'Refresh results').click()");
  await open();
  await submit();
  await waitFor("document.querySelectorAll('.review-case').length === 10");
  await evaluate("api.holdRevision = true");
  await refresh();
  await waitFor("typeof api.releaseRevision === 'function'");
  await evaluate(`const picker = document.querySelector('select'); picker.focus(); picker.value = '${ids.otherProject}'; picker.dispatchEvent(new Event('change', { bubbles: true }));`);
  await waitFor("api.revisionAborted");
  assert.equal(await evaluate("document.activeElement === document.querySelector('select')"), true);
  assert.equal(await evaluate("[...document.querySelectorAll('form input')].map((field) => field.value).join('')"), "");
  await submit();
  await waitFor("hasText('unavailable for this project and selection')");
  assert.equal(await evaluate("document.querySelectorAll('.review-case').length"), 0);
  assert.equal(await evaluate("api.reads.at(-1).query.project_id"), ids.otherProject);

  await open();
  await waitFor("document.querySelectorAll('form input').length === 3");
  await evaluate("api.wrongRevision = true");
  await submit();
  await waitFor("hasText(\"Couldn't read evaluation results.\")");
  assert.equal(await evaluate("api.reads.some((read) => read.path.startsWith('/v1/datasets/'))"), false);
  await evaluate("api.wrongRevision = false; api.state = 'error'");
  await evaluate("[...document.querySelectorAll('button')].find((item) => item.innerText === 'Retry results').click()");
  await waitFor("hasText('Infrastructure error') && hasText('Case 1 Not evaluated')");
  await evaluate("api.expired = true");
  await refresh();
  await waitFor("hasText('Your session expired.')");
  assert.equal(await evaluate("document.querySelectorAll('.review-case').length"), 0);

  await evaluate("sessionStorage.setItem('noinxtraceLogoutPending', '1')");
  await open();
  await waitFor("hasText('Sign-out is pending.')");
  assert.deepEqual(await evaluate("api.reads"), []);
});

test("evaluation review lists recent runs and opens one from the keyboard", {
  skip: !browserPath && "Set CHROME_PATH to an installed Chromium browser",
}, async (t) => {
  const origin = await startProductionServer(t);
  const { send, evaluate, waitFor, key } = await openBrowser(t);
  await send("Page.addScriptToEvaluateOnNewDocument", { source: `(${mockApi})(${JSON.stringify(ids)},${JSON.stringify(literal)})` });
  const route = `${origin}/traces/evaluations`;
  const rows = "document.querySelectorAll('.review-runs li button')";
  const press = (condition) => evaluate(`[...document.querySelectorAll('button')].find((item) => ${condition}).focus()`)
    .then(() => key("Enter", 13));
  const open = async () => {
    await evaluate("window.stale = true");
    await send("Page.navigate", { url: route });
    await waitFor("!window.stale && window.hasText && document.querySelector('.review-runs')");
  };

  await send("Emulation.setDeviceMetricsOverride", { width: 375, height: 800, deviceScaleFactor: 1, mobile: false });
  await open();
  await waitFor(`${rows}.length === 2`);
  assert.equal(await evaluate("hasText('Regressed · 8/12 passed') && hasText('Queued') && !document.querySelector('.review-manual').open"), true);
  assert.equal(await evaluate("document.querySelector('.review-runs img, .review-runs a') === null"), true);
  assert.equal(await evaluate("!document.querySelector('main').textContent.includes('discard-')"), true);
  assert.equal(await evaluate("document.documentElement.scrollWidth <= innerWidth"), true);

  await evaluate("api.listFails = true");
  await press("item.innerText === 'Load more runs'");
  await waitFor("hasText(\"Couldn't read recent runs.\")");
  assert.equal(await evaluate(`${rows}.length`), 2);
  await evaluate("api.listFails = false");
  await press("item.innerText === 'Retry list'");
  await waitFor(`${rows}.length === 3`);
  assert.equal(await evaluate("api.reads.at(-1).query.cursor"), "next-page");
  assert.equal(await evaluate("hasText('Cancelled') && !hasText('Load more runs')"), true);

  for (let n = 0; n < 30 && !await evaluate(`document.activeElement === ${rows}[0]`); n++) await key("Tab", 9);
  await key("Enter", 13);
  await waitFor("document.querySelectorAll('.review-case').length === 10 || hasText('Pending (queued)')");
  assert.equal(await evaluate("document.activeElement.id"), "review-results");
  assert.equal(await evaluate(`${rows}[0].getAttribute('aria-current')`), "true");
  assert.equal(await evaluate("api.reads.some((read) => read.path.endsWith('/' + " + JSON.stringify(ids.candidate) + "))"), true);
  assert.equal(await evaluate("document.documentElement.scrollWidth <= innerWidth"), true);

  await evaluate("api.badList = true");
  await press("item.innerText === 'Refresh list'");
  await waitFor("hasText(\"Couldn't read recent runs.\")");
  assert.equal(await evaluate(`${rows}.length`), 0);
  await evaluate("api.badList = false; api.listEmpty = true");
  await press("item.innerText === 'Retry list'");
  await waitFor("hasText('No evaluation runs in this project yet.')");

  await evaluate("api.listEmpty = false; api.holdList = true");
  await press("item.innerText === 'Refresh list'");
  await waitFor("hasText('Loading runs…') && typeof api.releaseList === 'function'");
  await evaluate(`api.holdList = false; const picker = document.querySelector('select'); picker.value = '${ids.otherProject}'; picker.dispatchEvent(new Event('change', { bubbles: true }));`);
  await waitFor("hasText('Recent runs are unavailable for this project.')");
  await evaluate("api.releaseList()");
  assert.equal(await evaluate(`${rows}.length === 0 && document.querySelectorAll('.review-case').length === 0`), true);
  assert.equal(await evaluate("api.reads.at(-1).query.project_id"), ids.otherProject);
  assert.deepEqual(await evaluate("api.violations"), []);
  assert.deepEqual(await evaluate("api.unexpected"), []);
});
