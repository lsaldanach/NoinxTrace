import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

// Drive an installed Chromium browser directly through its private DevTools pipe.
// Tests skip with a clear message when none is found; set CHROME_PATH to choose one.
// GitHub's Ubuntu runners ship google-chrome. Their user namespace policy can block
// Chrome's sandbox, so Linux CI opts out. The explicit override also supports
// restricted local test runners. The browser only opens local synthetic pages.
export const browserPath = [
  process.env.CHROME_PATH,
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
  "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
  "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
].find((path) => path && existsSync(path));

export async function openBrowser(t) {
  const profile = await mkdtemp(join(tmpdir(), "nt-browser-"));
  const noSandbox = process.env.NOINXTRACE_TEST_CHROMIUM_NO_SANDBOX === "1"
    || (process.platform === "linux" && process.env.CI === "true");
  const chrome = spawn(browserPath, [
    "--headless", "--remote-debugging-pipe", `--user-data-dir=${profile}`,
    "--disable-gpu", "--no-proxy-server",
    ...(process.platform === "linux" ? ["--disable-dev-shm-usage"] : []),
    ...(noSandbox ? ["--no-sandbox"] : []),
    "--no-first-run", "--no-default-browser-check", "--disable-default-apps", "--disable-background-networking",
    "--disable-component-update", "--disable-extensions", "--disable-sync",
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "about:blank",
  ], { stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"], windowsHide: true });
  t.after(async () => {
    if (chrome.pid && chrome.exitCode === null && chrome.signalCode === null) {
      const exit = once(chrome, "exit");
      chrome.stdio[3].write(JSON.stringify({ id: ++sequence, method: "Browser.close" }) + "\0");
      const timer = setTimeout(() => chrome.kill(), 3000);
      await exit;
      clearTimeout(timer);
    }
    await rm(profile, { recursive: true, force: true, maxRetries: 5 });
  });

  let sequence = 0;
  let buffer = "";
  const pending = new Map();
  chrome.stdio[4].setEncoding("utf8").on("data", (chunk) => {
    buffer += chunk;
    const messages = buffer.split("\0");
    buffer = messages.pop();
    for (const message of messages) {
      const reply = JSON.parse(message);
      pending.get(reply.id)?.(reply);
    }
  });
  function sendCommand(method, params = {}, sessionId) {
    const id = ++sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`Timed out: ${method} ${String(params.expression ?? "").slice(0, 160)}`)), 45_000);
      pending.set(id, ({ result, error }) => {
        clearTimeout(timer);
        pending.delete(id);
        if (error) reject(new Error(error.message));
        else resolve(result);
      });
      chrome.stdio[3].write(JSON.stringify({ id, sessionId, method, params }) + "\0");
    });
  }

  async function openTab() {
    const { targetId } = await sendCommand("Target.createTarget", { url: "about:blank" });
    const { sessionId } = await sendCommand("Target.attachToTarget", { targetId, flatten: true });
    const send = (method, params) => sendCommand(method, params, sessionId);
    await send("Page.enable");
    return { ...tabCommands(send), openTab };
  }
  return openTab();
}

function tabCommands(send) {
  async function evaluate(expression) {
    const reply = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
    if (reply.exceptionDetails) throw new Error(reply.exceptionDetails.exception?.description ?? "Page error");
    return reply.result.value;
  }
  async function waitFor(condition) {
    const deadline = Date.now() + 12_000;
    while (Date.now() < deadline) {
      try {
        if (await evaluate(`Boolean(${condition})`)) return;
      } catch (error) {
        if (!/context.*destroyed|Cannot find context/i.test(error.message)) throw error;
      }
      await delay(40);
    }
    const page = await evaluate("location.pathname + ' | ' + (document.querySelector('main')?.innerText ?? document.body?.innerText).slice(0, 300)").catch(() => "");
    throw new Error(`Timed out waiting for ${condition}\nPage: ${page}`);
  }
  async function key(key, windowsVirtualKeyCode) {
    for (const type of ["keyDown", "keyUp"]) {
      await send("Input.dispatchKeyEvent", {
        type, key, code: key, windowsVirtualKeyCode, ...(type === "keyDown" && key === "Enter" ? { text: "\r" } : {}),
      });
    }
  }
  return { send, evaluate, waitFor, key };
}
