# Durable jobs

This package provides a PostgreSQL job service for replay, evaluation and the model judge.
Replay and judge requests call a provider inline and share the dispatch slots.
The callers supply authorized intent, immutable source and grant IDs,
canonical request digests, and spend ceilings. Keep confirmation, result
storage, provider transport and worker scheduling at those integration
boundaries.

## Submission and claims

- The schema owner uses [`set-budget`](../../../../docs/PROVIDERS.md#approve-a-project-and-set-its-budget)
  to provision the cumulative USD ceiling in cents. A zero ceiling supports
  local jobs. The project budget row serializes submissions
  and settlements. Job creation and reservation commit together.
- `enqueue(intent, key)` binds the key to the project, actor, operation and
  canonical request digest. Build the digest on the server from validated
  intent, including the exact source and material operation inputs. Use bounded
  opaque keys and avoid credentials. An identical request returns its original
  handle, including after settlement. Map `IdempotencyConflict` to HTTP 409.
- Implement the mandatory `authorize(db, intent)` callback as a short
  database-only check of current policy, grant, exact project and source,
  approval and revocation. It receives an opaque grant ID and reads the live
  grant. Resolve session identity and operation permissions at the feature
  boundary. The service checks active operator or admin membership on
  submission and claim, and checks it again in the statement that records
  dispatch intent. That statement observes revocations committed before its
  PostgreSQL snapshot. A send already authorized by the committed dispatch
  marker can still finish after revocation. Features that need to order grants
  against dispatch must serialize grant revocation with the marker commit
  through the callback's database transaction.
- `claim(project_id, operation=...)` uses `FOR UPDATE SKIP LOCKED` and examines
  only jobs for that operation. Each call handles up to one expired dispatch
  and one runnable job. It returns a lease and the stored intent, a
  `ClaimCancelled` when the actor or grant is no longer authorized, or
  `None` when no job is claimable. A project drain continues after cancellation.
  Expiry before dispatch allows reclaim with a new version and the existing
  reservation. PostgreSQL supplies the clock across workers and expiry is exclusive.
- After `begin_dispatch(lease)` returns true, make at most one external attempt
  and disable all automatic transport and provider retries. Keep the call
  within the lease deadline. A false return, failed commit or lost commit
  acknowledgement grants zero send attempts. Record durable intent before
  sending and keep database locks out of external calls. All workers must
  follow this contract. Bound the number of worker slots at the runner.
- `complete` settles the current version of a live lease once, converting
  the reservation to actual usage and releasing the unused amount. A known
  pre-dispatch failure can complete with `succeeded=False` and zero usage.
  An offline zero-ceiling evaluation can complete directly. An optional
  result ID references a durable, project-scoped result managed by the
  feature caller. `get` filters by project and actor. The API caller must
  authorize access before reading the handle or resolving its result ID.
- `cancel_queued(project_id, job_id, operation=...)` settles a matching job
  no worker has claimed, with zero usage. The
  feature caller authorizes who may cancel. `cancel_unauthorized` settles a
  live leased job whose actor or feature authorization has ended since the
  claim, so a revoked actor's work never produces a result. A claimed job
  has no caller-facing cancellation.
- `claim` reads the clock before it changes the job. A query between the
  state change and the lease expiry would flush a leased job without an expiry
  and fail the `ck_jobs_lease` check.

## Uncertain outcomes and recovery

After dispatch intent, a timeout or lost response may be marked
`uncertain` with `mark_uncertain`. A `claim` pass also moves one expired
dispatch for its operation to this state. The reservation stays held and the
job is excluded from execution claims. The dispatch timestamp, lease version
and handle remain available. A paused worker, partial request or provider
response loss can all produce an uncertain outcome.

A caller that knows the provider cannot charge a dispatched job completes it as
`failed` with zero units instead, which releases the reservation. Replay and the
judge do this for [these cases](../../../../docs/PROVIDERS.md#failed-calls).

The schema owner's `uncertain-jobs` command lists replay and judge jobs in
`uncertain` or in `dispatching` with a lease at least one hour past expiry.
PostgreSQL supplies the clock. `settle-job` previews the verified charge or,
with `--apply`, records it as a failed outcome. The service locks by project,
handle and version. For an eligible `dispatching` job it advances the lease
version and moves the job through `uncertain` to `failed` in the same
transaction as the budget settlement. A late completion cannot record a
result or change the budget. See the [operator procedure](../../../../docs/PROVIDERS.md#uncertain-jobs)
for the evidence required before settlement.

A restored copy of the database can list as unfinished a job that was sent after
the copy was taken. Before any worker or the API connects to it, run
`python -m app.cli quarantine-outbound --apply`, which holds those replay and judge
jobs as `uncertain` and turns both off ([restore procedure](../../../../docs/HARDENING.md#34-restore-into-isolation)).

Revision `0005_jobs` is additive. Apply it as schema owner. The worker role
needs `SELECT, INSERT` on `jobs` and `UPDATE` on its `state`, `lease_version`,
`lease_until`, `dispatched_at`, `actual_units` and `result_id` columns. Grant
`SELECT, UPDATE (held_units, spent_units)` on `project_job_budgets` and use
the server's existing read grants for principals and memberships. Keep
budget provisioning and ceiling changes with the owner. Restrict callers
of the service and avoid SQL logging of request fields. Each job's immutable
ceiling and lifecycle represent its reservation.

Downgrading to `0004_ingest_fingerprint` drops job handles, reservations and
fencing history. Stop all producers and workers and reconcile possible
dispatches before considering rollback. Preserve the history and use a
forward migration for databases with dispatched jobs.
