# Routes

The root redirects to `/traces`. The traces segment owns the dashboard layout, loading fallback, and error boundary. `/traces/states` renders stable previews from local data.

Future authenticated routes must use server-enforced project scope and same-origin requests. Clear protected state on logout or scope changes and keep captured content out of URLs.
