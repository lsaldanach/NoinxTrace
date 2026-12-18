# Schema history

[Repository map](../../../../../docs/STRUCTURE.md) · [Runtime grants](../README.md#runtime-grants)

Revision `0001_baseline` creates projects, trace summaries and completed spans.
Run migrations with the designated schema owner. Supply its
`postgresql+asyncpg` URL through `NOINXTRACE_DATABASE_URL`.

From `apps/server`, after syncing the server dependencies, run the following.

```sh
uv run --no-sync alembic heads
uv run --no-sync alembic upgrade head
uv run --no-sync alembic current
uv run --no-sync alembic check
```

## Rollback and recovery

On a disposable database, run `uv run --no-sync alembic downgrade base` and then
`uv run --no-sync alembic upgrade head` to rehearse a fresh installation. Downgrade
drops spans, traces and projects with all their data.

The baseline uses transactional PostgreSQL DDL. If an upgrade fails, keep writers
stopped, check the current revision, and confirm that the failed revision left
no partial objects. Correct the cause, retry `upgrade head`, then verify the
revision and model drift before restarting writers. On a database with committed
trace data, use a forward fix for a committed revision or recover from a
verified backup if schema integrity is uncertain.

## Integration tests

Set `NOINXTRACE_TEST_DATABASE_URL` to a disposable PostgreSQL 16 instance on
`127.0.0.1` or `::1`, using a test administrator that can create databases and
roles. Tests create temporary databases by name and drop them after use. Run
`uv run --no-sync pytest -rs -s tests/db` to see the database version and index
sizes. Without the test URL, pytest skips the database integration tests.
