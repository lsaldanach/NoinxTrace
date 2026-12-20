import { spawn } from "node:child_process";
import { once } from "node:events";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);

export function startProductionServer(t) {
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
