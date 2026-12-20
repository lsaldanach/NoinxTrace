# Routes

The root redirects to `/traces`. The traces segment owns the dashboard layout, loading fallback, and error boundary. `/traces/states` renders stable previews from local data.

Future authenticated routes must use server-enforced project scope and same-origin requests. Clear protected state on logout or scope changes and keep captured content out of URLs.

`/traces` signs in through the same-origin `/v1/session` API and reads traces through the scoped `/v1/traces` API. The CSRF token and API pages stay in memory only. Logout, expiry, project changes and page hide abort requests and clear private state. Browser history stores only the status and time-range choices, never prompts, keys, cursors or tokens.
