# Dashboard

The dashboard runs on Node.js 24 LTS and uses npm. Use the version in `.nvmrc`. The web workspace has its own `package-lock.json`.

```sh
cd apps/web
npm ci --ignore-scripts
npm run typecheck
npm run build
npm start
```

Open [http://127.0.0.1:3000/traces](http://127.0.0.1:3000/traces). For iterative development, run `npm run dev` instead of building and starting the production server. Both scripts default to the loopback interface.

## Walkthrough

- `/traces` shows local synthetic metrics and traces. Search by operation, service, or trace ID, filter by outcome, page through results, and open a trace to inspect its metadata. The time window is fixed and all times are UTC.
- `/traces/states?state=loading`, `?state=empty`, and `?state=error` are stable previews for the three alternate result states. On the error preview, **Retry** returns to the ready sample. The route also accepts `?state=ready`.
- At 390 px and 1440 px wide, check that Tab reaches the skip link, workspace navigation, search, outcome filter, and trace actions in order. Enter opens a trace and Escape closes its dialog and returns focus. Repeat the state previews at both widths.
- In the production build, check that browser requests stay on the app origin. Fonts and assets load locally. This workspace uses synthetic metadata and has no auth, production API client, or provider configuration.
- Run `npm audit --audit-level=low` against the npm registry to evaluate the committed dependency tree.

See the [repository map](../../docs/STRUCTURE.md) and [UI boundaries](../../docs/ARCHITECTURE.md#d4--keep-the-ui-on-one-origin) for later integration work.
