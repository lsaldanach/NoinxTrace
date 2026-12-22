# Evaluation runs

[Repository map](../../../../docs/STRUCTURE.md) · [Evaluators](../evaluators/README.md) · [Jobs](../jobs/README.md) · [Datasets contract](../../../../docs/CONTRACTS.md#dataset-revisions)

NT-26 runs a candidate's outputs against an immutable dataset revision with the
deterministic evaluators and compares the verdict with an explicit baseline. It
is offline: a run never calls a model or provider, reserves nothing and spends
nothing. It needs schema `0010_eval_runs` and the evaluation
[runtime grants](../db/README.md#regression-runs).

## Run lifecycle

1. `POST /v1/eval-runs?project_id=` freezes the run and queues its job in one
   transaction. It returns `202` with the run handle. A repeat with the same
   `Idempotency-Key` and body returns the same run. The same key with a
   different body returns `409 forbidden`.
2. A worker claims the job, reads the revision under the content policy,
   scores every case on a two-thread pool and writes all results and the
   verdict in the settlement transaction. The API coalesces wakes on submission
   and rate limits, keeps pending projects when all four drainers are busy,
   and makes another pass after a full batch. A drain stops when no evaluation
   job is claimable. Recovery of an expired lease needs a later wake or
   `python -m app.cli regress`.
3. `GET /v1/eval-runs/{id}?project_id=` returns the state, the verdict and a
   page of per-case statuses. `POST /v1/eval-runs/{id}/cancel` cancels a run no
   worker has claimed. A running run cannot be cancelled by the API.

The submitted body has `dataset_id`, `revision_id`, `candidate`
(`label` of 1–64 printable characters and up to 50 `{position, output}` entries
with each position at most once and within the revision), `evaluators` (1–3
[evaluator settings](../evaluators/README.md), at most one `bounded_regex`),
optional `baseline_run_id` and optional `thresholds` (`min_pass_bp` 0–10000,
default 10000, and `max_regressions` 0–50, default 0). Unknown fields, `model`,
URLs and credentials are rejected. The body is capped at 256 KiB, every output
at 64 KiB and the total at 256 KiB. Validation scans decoded output strings
and keys, the candidate label, and the evaluator pattern for credential shapes.
It also rejects sensitive output keys. The API performs this scan on a worker
thread.

## States and outcomes

| `state` | `outcome` | Meaning |
| --- | --- | --- |
| `queued`, `running` | `null` | Waiting for or held by a worker. |
| `completed` | `passed` | Complete, within thresholds, no excess regressions. |
| `completed` | `regressed` | One or more `reasons`: `incomplete` (a skipped case), `evaluator_error`, `regressed_cases`, `below_threshold`. |
| `error` | `infrastructure_error` | The run could not be scored: attempts exhausted, the CPU allowance ended or storage failed. No partial verdict exists. |
| `cancelled` | `cancelled` | Cancelled before work, or the actor lost the right to run it. |

A case passes only if every evaluator passes. Precedence per case is skipped,
then error, then fail, then pass. A case is skipped with a content-free code:
`tombstoned` (the capture snapshot is gone), `content_unavailable` (the content
policy no longer lets the actor read it) or `missing_candidate` (no output was
submitted). Skipped cases stay in the denominator, so missing data never
improves a pass rate and `incomplete` always blocks a pass. Each result keeps
the evaluator `kind` and `version`. The run keeps the engine version and a
digest of the normalized settings.

## Baselines

A baseline is only ever the `baseline_run_id` the caller names, frozen on the
run. It must be a run in the same project, on the same revision, scored with
the same evaluator digest and with outcome `passed`. Anything else, including
a foreign, unknown or failing run, returns `409 forbidden`. Nothing is promoted or
replaced automatically, and a stored run never changes. A regression is a case
the baseline passed and the candidate does not. A baseline can pass with failed
cases if its thresholds allow them. A baseline failure that persists in the
candidate counts against the candidate's pass rate and contributes zero
regressions. The API and CLI report `baseline_run_id`, `baseline_thresholds`,
and `baseline_failed_cases` alongside the candidate's `thresholds`. Baseline
fields are null when there is no baseline.

## Security properties

- Authorization: the project comes from the query only. Reads need membership,
  writes need an operator or admin session, and cancellation needs the
  creator or an admin. Non-members and viewers get `404 forbidden`. Origin and
  CSRF are enforced on every write. The worker rechecks the actor on claim,
  before scoring and in the settling transaction, and a revoked actor's run
  becomes `cancelled` without results.
- Content: responses carry statuses and codes only, never candidate or dataset
  values. Capture content is read only under the search opt-in and is rechecked,
  under the shared search lock, against the snapshots read before scoring.
- Retention: the job settlement transaction deletes candidate outputs on
  success, failure or cancellation. A captured case's output requires a live
  snapshot and cascades when that snapshot is purged, including when search is
  turned off. Synthetic cases retain pending outputs until settlement.
  Digests, statuses and verdicts remain. Live scoring may hold a short-lived
  copy in memory, and PostgreSQL vacuum and backup retention govern physical
  removal.
- Immutability: the runtime role can insert runs, outputs, results and verdicts
  with scoped column grants. Triggers refuse late outputs, serialize results
  and verdicts on the run row, and require exactly one in-bounds result per
  case and evaluator. The runtime role has no update or delete grants on these
  tables.
- Limits: 3 active runs per actor, 6 per project, 100 stored runs per actor
  within a project, 1,000 stored runs per project, and two in-flight submissions
  per actor and project, four in total across all API instances. Stored limits include cancelled runs
  and preserve immutable history. Idempotent repeats consume no new slot.
  Scoring has a 30-second allowance, a two-thread pool and a regex step
  budget. A lease lasts two minutes and a run has three attempts.
- Failures: logs contain an error type, never a value or a connection string.

## Offline command

`python -m app.cli regress --project-id <uuid> --run-id <uuid>` runs the
project's queued runs and prints one line of statuses (no content). The exit
status is distinct for each outcome:

| Status | Meaning |
| --- | --- |
| 0 | `passed` |
| 10 | `regressed` |
| 20 | `infrastructure_error`, including an unavailable database |
| 30 | `cancelled` |
| 40 | Still queued or held by another worker |
| 1 | Unknown run, a run hidden or removed by deletion or expiry (`No such run`), or a malformed ID |
| 2 | Usage error |

## Limits of this design

Scoring shares the API process's interpreter lock, so a heavy run can slow
requests for up to its allowance. To run evaluations outside the API, set
`NOINXTRACE_EVALUATION_AUTOSTART=false` on every API and start
`python -m app.evaluation.worker`, which polls PostgreSQL and uses the same
runtime role. Without that process, a stalled
queue resumes on the next submission or the command. A running run cannot be
cancelled, and a run survives a worker restart only through its lease.
