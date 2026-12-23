// Scan the build output. Run after `npm run build`.
import assert from "node:assert/strict";
import { readdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const build = fileURLToPath(new URL("../.next/", import.meta.url));

// Set server-only settings to values with this marker at build time to check
// that the build does not copy them into its output.
const marker = "SYNTHETIC-BUILD-MARKER";

const credentials = [
  /nxt_[A-Za-z0-9]{8,}_[A-Za-z0-9_-]{20,}/,
  /sk-(?:proj-)?[A-Za-z0-9_-]{32,}/,
  /postgres(?:ql)?(?:\+asyncpg)?:\/\/[^\s"'`/]+:[^\s"'`/@]+@/,
  /-----BEGIN [A-Z ]*PRIVATE KEY-----/,
];

async function files(directory) {
  const entries = await readdir(join(build, directory), {
    recursive: true,
    withFileTypes: true,
  });
  return entries
    .filter((entry) => entry.isFile())
    .map((entry) => join(entry.parentPath, entry.name));
}

test("browser assets carry no server settings, credentials or source maps", async () => {
  const assets = await files("static");
  assert.ok(assets.length > 0, "build the application first");
  for (const path of assets) {
    assert.ok(!path.endsWith(".map"), path);
    const text = await readFile(path, "latin1");
    assert.ok(!text.includes("NOINXTRACE_"), `server setting name in ${path}`);
    for (const pattern of credentials) {
      assert.ok(!pattern.test(text), `${pattern} in ${path}`);
    }
  }
});

test("build output carries no build-time marker", async () => {
  for (const path of [...(await files("static")), ...(await files("server"))]) {
    const text = await readFile(path, "latin1");
    assert.ok(!text.includes(marker), `marker in ${path}`);
  }
});
