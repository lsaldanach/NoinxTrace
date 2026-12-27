import type { NextConfig } from "next";

const apiOrigin = process.env.NOINXTRACE_API_ORIGIN;
const uuid = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";

const config: NextConfig = {
  ...(process.env.NOINXTRACE_STANDALONE === "1" ? { output: "standalone" } : {}),
  outputFileTracingRoot: process.cwd(),
  turbopack: { root: process.cwd() },
  poweredByHeader: false,
  devIndicators: false,
  images: { unoptimized: true },
  async rewrites() {
    if (!apiOrigin) return [];
    const existing = [
      "/v1/session", "/v1/traces", "/v1/traces/search", "/v1/traces/:traceId", "/v1/metrics",
      "/v1/replay/preview", "/v1/replay", "/v1/replay/:replayId",
      // Read only: src/proxy.ts refuses other methods, which would submit a run.
      "/v1/eval-runs",
    ].map((source) => ({
      source,
      destination: `${apiOrigin}${source}`,
    }));
    return [
      ...existing,
      {
        source: `/v1/datasets/:datasetId(${uuid})/revisions/:revisionId(${uuid})`,
        destination: `${apiOrigin}/v1/datasets/:datasetId/revisions/:revisionId`,
      },
      {
        source: `/v1/eval-runs/:runId(${uuid})`,
        destination: `${apiOrigin}/v1/eval-runs/:runId`,
      },
    ];
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "no-referrer" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
          { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
          { key: "Cross-Origin-Resource-Policy", value: "same-origin" },
        ],
      },
      {
        source: "/traces/:path*",
        headers: [{ key: "Cache-Control", value: "private, no-store" }],
      },
    ];
  },
};

export default config;
