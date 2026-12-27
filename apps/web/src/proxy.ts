import { NextResponse, type NextRequest } from "next/server";

// Next.js 16.5.3 renders its built-in 404 stylesheet without a nonce.
const notFoundStyleHash = "'sha256-Z5XTK23DFuEMs0PwnyZDO9SWxemQ5HxcpVaBNuUJyWY='";

// The evaluation run list shares its path with run submission, which the
// dashboard never forwards. Rewrites ignore the method and the case of the path.
function refusesWrite({ method, nextUrl }: NextRequest) {
  return nextUrl.pathname.toLowerCase() === "/v1/eval-runs" && method !== "GET" && method !== "HEAD";
}

export function proxy(request: NextRequest) {
  if (refusesWrite(request)) return new NextResponse(null, { status: 405, headers: { Allow: "GET, HEAD" } });

  const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
  const policy = [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'`,
    `style-src 'self' 'nonce-${nonce}' ${notFoundStyleHash}`,
    "style-src-attr 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    "frame-ancestors 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "connect-src 'self'",
    "form-action 'self'",
  ].join("; ");

  const headers = new Headers(request.headers);
  headers.set("x-nonce", nonce);
  headers.set("Content-Security-Policy", policy);

  const response = NextResponse.next({ request: { headers } });
  response.headers.set("Content-Security-Policy", policy);
  return response;
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon\\.ico$).*)"],
};
