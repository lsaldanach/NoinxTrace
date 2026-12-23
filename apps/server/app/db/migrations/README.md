# Schema history

[Repository map](../../../../../docs/STRUCTURE.md) · [Runtime grants](../README.md#runtime-grants)

Revision `0001_baseline` creates projects, trace summaries and completed spans.
Revision `0002_ingest_keys` adds project-scoped ingest key digests.
Revision `0003_sessions` adds principals, memberships, browser sessions and login throttles.
Revision `0004_ingest_fingerprint` adds span fingerprints for ingestion deduplication.
Revision `0005_jobs` adds durable jobs and project spend reservations.
Revision `0006_token_costs` adds effective model rates and project-scoped usage estimates.
Revision `0007_search_text` adds the opt-in text projection used by trace search.
Revision `0008_datasets` adds project dataset revisions, ordered cases and capture snapshots.
Revision `0009_replay` adds project replay opt-in and immutable replay results.
Revision `0010_eval_runs` adds immutable regression runs, candidate outputs, per-case results and verdicts.
Revision `0011_ingest_quota` adds shared ingest quota buckets and an index over unfinished jobs.
Revision `0012_retention` adds expiry boundaries, deletion markers, retention events and the trace deletion function.
Revision `0013_judge` adds the model judge opt-in, the `judge` job operation and advisory verdicts.
Revision `0014_encryption` adds optional capture encryption: project keys, sealed capture columns and keyed fingerprints.
Revision `0015_drop_span_unique` drops `uq_spans_project_id_span_id`, which repeated the primary key of `spans`.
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
drops ingest keys, spans, traces and projects with all their data. Downgrading
only `0002_ingest_keys` deletes every ingest key, so clients must be issued
new keys. Downgrading only `0003_sessions` deletes every account, membership,
session and throttle row, so the operator must run the bootstrap command again.

Downgrading from `0008_datasets` to `0007_search_text` drops all datasets,
revisions, cases and capture snapshots. The trace and search projection tables
remain available. Take a verified backup if dataset history must be recoverable.
For logical restore, load schema and data into an empty database so the
publication triggers are installed after the rows. A data-only import into
an already migrated schema is subject to the publication checks.

Downgrading to `0008_datasets` removes replay results and opt-ins while
retaining job history and reservations. Stop replay dispatchers and account
for uncertain attempts first. A subsequent upgrade does not recreate removed
results. Revoke the replay job and budget grants documented in
[Runtime grants](../README.md#runtime-grants) if the rolled-back runtime no
longer runs jobs. Prefer a forward fix once replay results exist.

Downgrading to `0009_replay` drops every regression run, its candidate outputs,
results and verdicts, and the `ix_jobs_evaluation_run` index. Job rows with
operation `evaluation` remain as history and then have no run to read. Export
results first, stop the evaluation workers and revoke the eval grants listed in
[Runtime grants](../README.md#runtime-grants). A later upgrade does not restore
removed runs.

Upgrading to `0012_retention` only adds columns, tables, indexes and one
function. It deletes nothing and enables no expiry. Index creation blocks writes
to the indexed tables, so keep writers stopped. Downgrading to `0011_ingest_quota`
drops the deletion markers, expiry boundaries and retention events, so late
delivery or a restore could bring deleted traces back. Export the markers first
and revoke nothing by hand: the dropped objects take their grants with them.

### Dropping the duplicate span key (`0015_drop_span_unique`)

Stop the API, replicas and runner, take a backup, run `upgrade head` and then
`check`. `make up` already stops the API before migrating. No rows change.

The upgrade takes `ACCESS EXCLUSIVE` on `spans`, which blocks its reads and
writes until the whole `upgrade` transaction commits. On a normal installation
both foreign keys to `spans` already use the primary key and only the constraint
is dropped. A foreign key can use the duplicate instead if `pk_spans` was
rebuilt, for example with `REINDEX INDEX CONCURRENTLY`, before the key was
created. The upgrade then drops that key, drops the constraint and adds the key
back `NOT VALID` before validating it. This also takes `ACCESS EXCLUSIVE` on the
referencing table. The validation runs in the same transaction, so those locks
last until the commit and `NOT VALID` does not shorten them.

With 100,000 synthetic spans on one PC, the upgrade statement took about 40 ms,
and about 0.6 s when both foreign keys (200,000 rows) had to be moved. These are
single observations, not limits.

The migration waits at most 5 seconds for each lock. If another session holds
one, it fails with `lock timeout` (SQLSTATE `55P03`) and rolls back. End the
long transaction and run `upgrade head` again.

`downgrade 0014_encryption` builds the unique index again while holding
`ACCESS EXCLUSIVE` on `spans` (about 0.5 s for 100,000 spans in the same test,
and longer on larger tables). Stop writers for it too. Foreign keys stay on the
primary key.

Migrations use transactional PostgreSQL DDL and one `upgrade` runs in one
transaction, except that `0004_ingest_fingerprint` commits before it validates
its constraint. An upgrade that fails after that point can leave the revisions
before it applied, and part of `0004` itself, under revision `0003_sessions`. If
an upgrade fails, keep writers stopped and check the current revision. Correct
the cause, retry `upgrade head`, then verify the
revision and model drift before restarting writers. On a database with committed
trace data, use a forward fix for a committed revision or recover from a
verified backup if schema integrity is uncertain.

## Integration tests

Set `NOINXTRACE_TEST_DATABASE_URL` to a disposable PostgreSQL 16 instance on
`127.0.0.1` or `::1`, using a test administrator that can create databases and
roles. Tests create temporary databases by name and drop them after use. Run
`uv run --no-sync pytest -rs -s tests/db` to see the database version and index
sizes. Without the test URL, pytest skips the database integration tests.

### Recovery rehearsal

`tests/db/test_recovery_db.py` backs up, restores and fails an upgrade on
databases it creates and drops itself, so it never touches another database.

```sh
uv run --no-sync pytest -s tests/db/test_recovery_db.py
```

It also needs the `pg_dump` and `pg_restore` of PostgreSQL 16, found through
`NOINXTRACE_PG_BIN`, `/usr/lib/postgresql/16/bin` or `PATH`, and is skipped
without them, except in CI (`CI` set), where it fails.
`NOINXTRACE_RECOVERY_SPANS` sets the number of synthetic spans for a measured
run.
