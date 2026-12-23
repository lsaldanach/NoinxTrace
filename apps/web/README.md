# Dashboard

The dashboard runs on Node.js 26 LTS and uses npm. Use the version in `.nvmrc`. The web workspace has its own `package-lock.json`.

```sh
cd apps/web
npm ci --ignore-scripts
npm run typecheck
npm run build
npm test
npm start
```

Open [http://127.0.0.1:3000/traces](http://127.0.0.1:3000/traces). For iterative development, run `npm run dev` instead of building and starting the production server. Both scripts default to the loopback interface.

For sign-in and trace queries backed by the local API, use the
[Compose stack](../../docs/LOCAL-COMPOSE.md). Its dashboard image builds with
same-origin rewrites for the session, trace, replay, dataset revision and evaluation run read routes.

`npm test` uses the Node.js test runner and starts `next start` on a temporary loopback port. It checks production response headers, server-rendered headings, nonce rotation, and the nonce on the rendered scripts. Run it after `npm run build`.

## Response headers

The dashboard serves a same-origin Content Security Policy (CSP) and sends `Cache-Control: private, no-store` on trace pages. Next.js may add cache directives on error responses. Configure HSTS at the HTTPS-terminating proxy.

The dashboard renders HTML on demand. The proxy creates a fresh cryptographic nonce per request, forwards it as `x-nonce`, and sends the CSP to both the renderer and the client. Next.js reads the request CSP to apply the nonce to its scripts. The `script-src` directive uses `'self'`, the request nonce and `'strict-dynamic'`. Static chunks and the favicon skip the CSP proxy. The Next.js image optimizer is disabled and its route returns 404.

The synthetic charts set data-dependent heights and segment sizes through style attributes in the traces page. `style-src-attr 'unsafe-inline'` allows those attributes. Stylesheets use the same origin, and inline style blocks require the nonce or the exact hash of the built-in Next.js 404 stylesheet. The production test verifies that hash against the rendered 404 so changes to the framework stylesheet are caught on upgrade.

## Walkthrough

- `/traces` shows local synthetic metrics and traces. Search by operation, service, or trace ID, filter by outcome, page through results, and open a trace to inspect its metadata. The time window is fixed and all times are UTC.
- Open a span in the trace dialog and choose **Replay with edits** to reach `/traces/replay`. Edit the text with the keyboard, preview, review the destination, diff and cost, then confirm. At 390 px and 1440 px wide, check that nothing overflows. Replay also needs a project that opted in to replay and searchable text, plus a provisioned budget. The page reports an unavailable replay without sending anything.
- `/traces/evaluations` opens a run from its dataset, revision and run IDs. Using only the keyboard, review the run, page through cases, open a case and compare with the baseline. At 390 px and 1440 px wide, check that nothing overflows. See the [route notes](src/app/README.md) for what the APIs do not provide.
- `/traces/states?state=loading`, `?state=empty`, and `?state=error` are stable previews for the three alternate result states. On the error preview, **Retry** returns to the ready sample. The route also accepts `?state=ready`.
- At 390 px and 1440 px wide, check that Tab reaches the skip link, workspace navigation, search, outcome filter, and trace actions in order. Enter opens a trace and Escape closes its dialog and returns focus. Repeat the state previews at both widths.
- In the production build, check that browser requests stay on the app origin. Fonts and assets load locally. The state previews use synthetic metadata.
- Run `npm audit --audit-level=low` against the npm registry to evaluate the committed dependency tree.

See the [repository map](../../docs/STRUCTURE.md) and [UI boundaries](../../docs/ARCHITECTURE.md#d4--keep-the-ui-on-one-origin) for later integration work.
