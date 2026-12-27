# Evaluation runs

[Repository map](../../../../docs/STRUCTURE.md) · [Evaluators](../evaluators/README.md) · [Jobs](../jobs/README.md) · [Datasets contract](../../../../docs/CONTRACTS.md#dataset-revisions)

A project can store up to 100 datasets and 1,000 dataset revisions. The dataset
API returns `429 rate_limited` when the relevant quota is full. A repeated
version still returns `409 revision_conflict`.

A regression run scores a candidate's outputs against an immutable dataset revision with the
deterministic evaluators and compares the verdict with an explicit baseline. It
is offline: a run never calls a model or provider, reserves nothing and spends
nothing. The separate, opt-in [model judge](#model-judge) is the only paid step. It needs schema `0010_eval_runs` and the evaluation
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
   job is claimable. A wake lives in memory, so the API also scans stored jobs
   when it starts and every 5 seconds (see [recovery](#recovery)).
3. `GET /v1/eval-runs/{id}?project_id=` returns the state, the verdict and a
   page of per-case statuses. `POST /v1/eval-runs/{id}/cancel` cancels a run no
   worker has claimed. A running run cannot be cancelled by the API.
   `GET /v1/eval-runs?project_id=` [lists runs](../../../../docs/CONTRACTS.md#dataset-and-run-lists),
   newest first, without per-case statuses.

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

## Recovery

A run accepted before a process or database interruption stays `queued` or
`running` in PostgreSQL. It reaches a final state, which is `error` if its lease
is lost on all three attempts. That needs a running runner: the API with
autostart on, or the separate runner. Both look for queued jobs and expired
leases, so no new submission is needed. Once the database answers:

- a queued run is claimed within 5 seconds (1 second for the separate runner),
  after any runs ahead of it;
- a run whose worker stopped, or lost the database, is claimed again after its
  two-minute lease expires, on the same terms.

A claimed run may wait up to 30 seconds for a scoring thread inside the API, and
then has the 30-second scoring allowance. The API abandons a scan page that gets
no answer for 10 seconds and scans again.

A live lease is never taken over. Several replicas may scan at once: the claim
locks the job and raises its lease version, so one of them runs it and a late
worker cannot settle it. A run whose lease is lost three times ends as `error`
on the next claim. The scan reads evaluation jobs only. It calls no provider
and leaves `uncertain` jobs as they are.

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
  Scoring has a 30-second allowance from the moment a thread starts it, a
  two-thread pool and a regex step budget.
  A lease lasts two minutes and a run has three attempts.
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
runtime role. Without that process nothing runs queued work except the
command. A running run cannot be cancelled, and a run survives a worker restart
only through its lease.

## Model judge

A model judge can give a second opinion on one case where the deterministic
checks fall short, for example two answers that mean the same in different
words. It is off for every project, including after an upgrade. It needs schema
`0013_judge` and the [judge grants](../db/README.md#model-judge).

A verdict is advisory. It never changes a run's outcome, counts, reasons or
baseline eligibility, and nothing in the release decision reads it.

### Enabling it

Follow the [operator guide](../../../../docs/PROVIDERS.md) to configure the
host allowlist and file-backed key, set a USD budget and approve one model
with `set-judge --model <id> --apply`. Each request needs a current USD price
and budget room. Captured cases also need the project's search opt-in and a
live snapshot. Use `set-judge --off` to stop new dispatches.

### Request

`POST /v1/eval-runs/{id}/judgements?project_id=` needs an operator or admin
session, `Origin`, `X-CSRF-Token` and an `Idempotency-Key`. The body is:

```json
{
  "position": 1,
  "rubric_version": 1,
  "candidate": {"label": "candidate-a", "outputs": [{"position": 1, "output": "09:00"}]}
}
```

Runs delete candidate outputs when they settle, so the caller sends the same
`candidate` object again. The server compares its label and output digest with
the run and rejects anything the run did not score (`409`). The run must have a
verdict. The call judges one case and happens inside the request. The
evaluation runner plays no part in it.

The answer is `202` with the judgement: `state`, `ceiling_minor_units`,
`actual_minor_units` and, when it succeeded, `result` with `verdict` (`pass`,
`fail` or `unsure`), `score` (1 to 5), `uncertainty` (`low`, `medium` or
`high`), the rubric, judge, provider and model versions and the token counts.
`GET` on the same path lists up to 100 judgements of the run for any project
member. Responses and stored rows hold no prompt, reference, candidate or model
prose.

| `state` | Meaning |
| --- | --- |
| `dispatching` | The send was committed and has no settlement yet. |
| `succeeded` | A valid verdict is stored and the cost is settled. |
| `failed` | The provider reply did not contain the exact verdict, the call [could not be charged](../../../../docs/PROVIDERS.md#failed-calls) (zero spend), or the schema owner settled a held job using verified spend. The cost is settled and no verdict is kept. A new key may judge the case again. |
| `uncertain` | The provider may have charged the request: its answer was lost, had an unexpected status, or was rejected by the gateway (a tool call, an oversized response or usage above the bound). The reservation stays held. |

### Limits

| Limit | Value |
| --- | --- |
| Request body | 256 KiB, validated like a run submission |
| Untrusted data sent | 12 KiB of compact JSON (`413` above it) |
| Output tokens | 512 |
| Cost ceiling per call | 100 US cents, reserved from the project budget before sending |
| Provider time | 10 seconds, one attempt, no retries or redirects |
| Judgements per run | 100 |
| Concurrent calls, shared with replay | 4 in total, 2 per operator and project, across API replicas. One operator of two projects can hold all 4. |
| Request bodies being read, shared with run submissions | 2 per operator and project, 4 in total |

Amounts are rounded up to a whole cent, so a cheap call still costs one cent of
budget. A repeat with the same key and body returns the same judgement and sends
nothing. While a case of a run is `dispatching` or `uncertain`, any new request
for it returns `409`, whoever asks and whatever the key.
The schema owner can [review and settle held jobs](../../../../docs/PROVIDERS.md#uncertain-jobs).

### Deleted and hidden runs

Once the run or a source trace of its revision is deleted, marked for deletion
or older than the trace expiry boundary, `GET` and `POST` answer `404`,
including a repeat of an accepted key. A deletion before the send is committed
stops the send. A deletion during the provider call keeps no verdict: the job
settles its real cost, or stays `uncertain` if the response is lost.

The `404` for a deleted trace does not cover a run created after that deletion
completed. Such a run is readable, but the deleted case has no content left and
cannot be sent.
[Retention](../../../../docs/OPERATIONS.md#retention-and-deletion) removes
verdicts with their run and keeps unresolved judge jobs.

### What is sent and what can go wrong

The system message is a fixed, versioned rubric. The user message is one JSON
document with the case `input` as `request`, `expected_output` as `reference`
and the candidate output. No tools are offered and a reply with a tool call is
rejected. Content with a credential shape or a sensitive key is refused and not
sent. Permissions, the approved model, the price, the session and the captured
snapshot are checked again in the transaction that commits the send. A change
after that commit does not stop a request in flight.

- Text inside the data can still steer the model. Separating it from the
  instructions lowers that risk and does not remove it, so treat a verdict as a
  hint and never as a gate.
- `uncertainty` is the model's own report. It is not calibrated.
- Verdicts can differ between calls and between provider model updates. The
  model ID and the judge version are stored, not the provider's internal build.
- Credential detection is pattern based and cannot find every secret.
- A model refusal returned without text, a content filter stop and a provider
  error status other than 401, 403, 404 or 429 also leave the job `uncertain`:
  the reservation stays held and the case stays blocked. A refusal written as
  ordinary text settles as `failed`.
- The schema owner can list and settle an [uncertain judge job](../../../../docs/PROVIDERS.md#uncertain-jobs)
  after verifying the charge. Settlement records a failure without a verdict.
  Scoring the same candidate as a new run creates a new case that can be sent
  again, so check the provider's billing first.
