import type { NextConfig } from "next";

const apiOrigin = process.env.NOINXTRACE_API_ORIGIN;

const config: NextConfig = {
  ...(process.env.NOINXTRACE_STANDALONE === "1" ? { output: "standalone" } : {}),
  outputFileTracingRoot: process.cwd(),
  turbopack: { root: process.cwd() },
  poweredByHeader: false,
  devIndicators: false,
  async rewrites() {
    if (!apiOrigin) return [];
    return [
      "/v1/session", "/v1/traces", "/v1/traces/:traceId", "/v1/metrics",
      "/v1/replay/preview", "/v1/replay", "/v1/replay/:replayId",
    ].map((source) => ({
      source,
      destination: `${apiOrigin}${source}`,
    }));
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
