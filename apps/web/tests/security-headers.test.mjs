import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(import.meta.url);
const expectedHeaders = {
  "x-content-type-options": "nosniff",
  "referrer-policy": "no-referrer",
  "x-frame-options": "DENY",
  "permissions-policy": "camera=(), microphone=(), geolocation=()",
  "cross-origin-opener-policy": "same-origin",
  "cross-origin-resource-policy": "same-origin",
};

function assertSecurityHeaders(response) {
  for (const [name, value] of Object.entries(expectedHeaders)) {
    assert.equal(response.headers.get(name), value, name);
  }
  assert.equal(response.headers.get("strict-transport-security"), null);
}

function assertNoncePolicy(response) {
  const policy = response.headers.get("content-security-policy");
  assert.ok(policy, "Content-Security-Policy is present");
  assert.ok(!policy.includes(","), "Content-Security-Policy is sent once");
  assert.equal(response.headers.get("x-nonce"), null);

  const directives = policy.split(";").map((directive) => directive.trim()).sort();
  const scriptSrc = directives.find((directive) => directive.startsWith("script-src "));
  assert.ok(scriptSrc, "script-src is present");
  assert.doesNotMatch(scriptSrc, /'unsafe-(?:inline|eval)'/);
  const nonce = scriptSrc.match(/'nonce-([A-Za-z0-9+/]+={0,2})'/)?.[1];
  assert.ok(nonce, "script-src has a base64 nonce");
  const styleSrc = directives.find((directive) => directive.startsWith("style-src "));
  const styleHash = styleSrc?.match(/'sha256-[A-Za-z0-9+/]{43}='/)?.[0];
  assert.ok(styleHash, "style-src has a hash for the built-in 404 stylesheet");
  assert.deepEqual(directives, [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'`,
    `style-src 'self' 'nonce-${nonce}' ${styleHash}`,
    "style-src-attr 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    "frame-ancestors 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "connect-src 'self'",
    "form-action 'self'",
  ].sort());
  return nonce;
}

function assertScriptNonces(html, nonce) {
  const scripts = Array.from(html.matchAll(/<script\b([^>]*)>/gi), ([, attributes]) => attributes);
  assert.ok(scripts.some((attributes) => /\ssrc=/.test(attributes)), "Framework scripts are present");
  assert.ok(scripts.some((attributes) => !/\ssrc=/.test(attributes)), "Inline scripts are present");
  for (const attributes of scripts) {
    assert.equal(attributes.match(/\snonce="([^"]+)"/)?.[1], nonce, "Script nonce matches the response policy");
  }
  return scripts;
}

function startProductionServer(t) {
  const server = spawn(process.execPath, [
    require.resolve("next/dist/bin/next"), "start", "--hostname", "127.0.0.1", "--port", "0",
  ], {
    cwd: new URL("../", import.meta.url),
    env: { ...process.env, NEXT_TELEMETRY_DISABLED: "1" },
    stdio: ["ignore", "pipe", "pipe"],
  });

  t.after(async () => {
    if (server.pid && server.exitCode === null && server.signalCode === null) {
      const exited = once(server, "exit");
      server.kill();
      await exited;
    }
  });

  return new Promise((resolve, reject) => {
    let stdout = "";
    let stderr = "";
    const timeout = setTimeout(() => reject(new Error(`next start timed out\n${stdout}${stderr}`)), 15_000);
    server.stdout.setEncoding("utf8").on("data", (chunk) => {
      stdout += chunk;
      const port = stdout.match(/Local:\s+http:\/\/127\.0\.0\.1:(\d+)/)?.[1];
      if (port && stdout.includes("Ready in")) {
        clearTimeout(timeout);
        resolve(`http://127.0.0.1:${port}`);
      }
    });
    server.stderr.setEncoding("utf8").on("data", (chunk) => { stderr += chunk; });
    server.once("error", (error) => {
      clearTimeout(timeout);
      reject(error);
    });
    server.once("close", (code) => {
      clearTimeout(timeout);
      reject(new Error(`next start exited (${code}). Run npm run build before npm test.\n${stdout}${stderr}`));
    });
  });
}

test("dashboard security headers on a production build", async (t) => {
  const origin = await startProductionServer(t);
  const request = (path, headers) => fetch(`${origin}${path}`, {
    headers,
    redirect: "manual",
    signal: AbortSignal.timeout(10_000),
  });

  await t.test("root redirect has the baseline policy without trace cache controls", async () => {
    const response = await request("/");
    await response.body?.cancel();
    assert.equal(response.status, 307);
    assert.equal(response.headers.get("location"), "/traces");
    assertSecurityHeaders(response);
    assertNoncePolicy(response);
    assert.notEqual(response.headers.get("cache-control"), "private, no-store");
  });

  for (const [path, heading] of [["/traces", "Trace explorer"], ["/traces/states?state=ready", "State preview"]]) {
    await t.test(`${path} renders HTML and sends the trace policy`, async () => {
      const response = await request(path);
      const html = await response.text();
      assert.equal(response.status, 200);
      assertSecurityHeaders(response);
      assertScriptNonces(html, assertNoncePolicy(response));
      assert.equal(response.headers.get("cache-control"), "private, no-store");
      assert.ok(html.includes(`<h1>${heading}</h1>`), `Missing heading: ${heading}`);
    });
  }

  await t.test("repeat trace requests get fresh HTML and ignore client-supplied nonces", async () => {
    const suppliedNonce = "dW50cnVzdGVk";
    const first = await request("/traces");
    const second = await request("/traces", {
      "x-nonce": suppliedNonce,
      "content-security-policy": `script-src 'nonce-${suppliedNonce}'`,
    });
    const firstNonce = assertNoncePolicy(first);
    const secondNonce = assertNoncePolicy(second);
    assert.notEqual(firstNonce, secondNonce);
    assert.notEqual(secondNonce, suppliedNonce);
    assertScriptNonces(await first.text(), firstNonce);
    assertScriptNonces(await second.text(), secondNonce);
  });

  await t.test("static assets skip the CSP proxy and retain baseline headers", async () => {
    const page = await request("/traces");
    const scripts = assertScriptNonces(await page.text(), assertNoncePolicy(page));
    const chunk = scripts.map((attributes) => attributes.match(/\ssrc="([^"]+)"/)?.[1])
      .find((src) => src?.startsWith("/_next/static/"));
    assert.ok(chunk, "A built script asset is present");

    for (const path of [chunk, "/_next/image", "/favicon.ico"]) {
      const response = await request(path);
      await response.body?.cancel();
      if (path === chunk) assert.equal(response.status, 200);
      assert.equal(response.headers.get("content-security-policy"), null, path);
      assertSecurityHeaders(response);
    }
  });

  await t.test("missing trace route retains no-store and permits the built-in 404 stylesheet", async () => {
    const response = await request("/traces/missing");
    const html = await response.text();
    assert.equal(response.status, 404);
    assertSecurityHeaders(response);
    assertScriptNonces(html, assertNoncePolicy(response));
    const fallbackStyle = html.match(/<style>([\s\S]*?)<\/style>/)?.[1];
    assert.ok(fallbackStyle, "The built-in 404 stylesheet is present");
    const digest = createHash("sha256").update(fallbackStyle).digest("base64");
    assert.ok(response.headers.get("content-security-policy").includes(`'sha256-${digest}'`));
    const directives = response.headers.get("cache-control")?.split(",").map((value) => value.trim()) ?? [];
    assert.ok(directives.includes("private"));
    assert.ok(directives.includes("no-store"));
  });
});
