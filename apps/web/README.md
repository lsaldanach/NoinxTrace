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
same-origin rewrites for the session, trace, search, replay, dataset revision and evaluation run read routes. The run list path also accepts submissions on the API, so the dashboard answers any method but `GET` and `HEAD` on it with `405`.

`npm test` uses the Node.js test runner and starts `next start` on temporary loopback ports. It checks production response headers, server-rendered headings, nonce rotation, the nonce on the rendered scripts and the built assets. Browser tests drive the trace explorer and search, waterfall, replay and evaluation review against synthetic API responses; set `CHROME_PATH` to an installed Chromium browser if none is found, otherwise they are skipped. Run it after `npm run build`.

## Response headers

The dashboard serves a same-origin Content Security Policy (CSP) and sends `Cache-Control: private, no-store` on trace pages. Next.js may add cache directives on error responses. Configure HSTS at the HTTPS-terminating proxy.

The dashboard renders HTML on demand. The proxy creates a fresh cryptographic nonce per request, forwards it as `x-nonce`, and sends the CSP to both the renderer and the client. Next.js reads the request CSP to apply the nonce to its scripts. The `script-src` directive uses `'self'`, the request nonce and `'strict-dynamic'`. Static chunks and `/favicon.ico` skip the CSP proxy. The icon is served from `src/app/icon.svg`. The Next.js image optimizer is disabled and its route returns 404.

The span waterfall and span graph position elements through style attributes. `style-src-attr 'unsafe-inline'` allows those attributes. Stylesheets use the same origin, and inline style blocks require the nonce or the exact hash of the built-in Next.js 404 stylesheet. The production test verifies that hash against the rendered 404 so changes to the framework stylesheet are caught on upgrade.

## Walkthrough

All data pages require sign-in and read the local API, so use the [Compose stack](../../docs/LOCAL-COMPOSE.md). Without an API the pages cannot check a session.

- `/traces` lists the selected project's traces, newest first, with start time (UTC), span count, error count and known input and output tokens. Filter by span status (success, error or cancelled) and time range (last 24 hours, 7 days or 31 days, the default), and move through pages with **Previous** and **Next**.
- **Search prompts and responses** on `/traces` finds text in the selected project. Separate terms with commas; all must match. It follows the time range, not the span status filter. Choose a hit to open its trace at that span, **Load more** for further hits and **Clear search** to return to the list. Terms are sent in the request body and are never put in the URL, history or browser storage. It needs an operator or administrator role and a project with [search enabled](../server/app/read/README.md#prompt-and-response-search).
- Open a trace to see its span waterfall, span inspector, span graph and cost breakdown. Long traces are paged.
- In the span inspector, choose **Replay with edits** to reach `/traces/replay`. Edit the text, preview, review the destination, diff and cost, then confirm. Replay needs a project that opted in to replay and searchable text, plus a provisioned budget. The page reports an unavailable replay without sending anything.
- `/traces/evaluations` lists the selected project's recent runs, newest first. Choose one, or open a run by its dataset, revision and run IDs under **Open by ID**. Page through cases, open a case and compare with the baseline. See the [route notes](src/app/README.md) for what the APIs do not provide.

## Manual checks

- At 375 px and 1440 px wide, confirm that nothing overflows on the explorer, a trace dialog, replay and evaluation review.
- Using only the keyboard, confirm that Tab reaches the skip link, navigation, filters and trace actions in order, that Enter opens a trace, and that Escape closes the dialog and returns focus.
- In the production build, confirm that browser requests stay on the app origin.
- Run `npm audit --audit-level=low` against the npm registry to evaluate the committed dependency tree.

See the [repository map](../../docs/STRUCTURE.md) and [UI boundaries](../../docs/ARCHITECTURE.md#d4--keep-the-ui-on-one-origin) for later integration work.
