# Replay and model judge

The base Compose stack has an empty provider allowlist. To use replay or the
model judge, configure the API and have the database schema owner approve the
feature for each project.

## What leaves the server

Both features send a single text-only request to
`https://api.openai.com/v1/chat/completions` over HTTPS. Replay sends the
sanitized replacement text shown in the preview, the selected model and its
output limit. The judge sends a server-owned rubric and the selected case's
input, expected output and candidate output. The API sends the provider key
in its Authorization header. The requests specify `store: false`, offer no
tools and have no automatic retry or redirect. Review the content and your
provider's handling terms before approving a project.

## Configure the API

Start with the [local stack and schema-owner login](LOCAL-COMPOSE.md#first-administrator-and-secrets).
Choose an approved OpenAI chat completions model to configure and price below.

On the Linux Compose host, from the repository root, run the following in a
private Bash terminal after `make secrets`. Paste the key at the hidden prompt.
The subshell creates a `0600` file and refuses to overwrite an existing file.
Keep the directory at `0700` and owned by the UID used to run the API.

```bash
(
  set +x
  set -euC
  umask 077
  unset replay_key
  IFS= read -rs -p 'OpenAI API key: ' replay_key </dev/tty
  builtin printf '\n' >&2
  test -n "$replay_key"
  builtin printf '%s' "$replay_key" > .compose-secrets/replay_openai_api_key
)
```

Use the same Compose project name as your base stack. Replace the sample model
ID with your approved ID or a comma-separated list of IDs. The list is required
and contains no credentials.

```sh
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
export NOINXTRACE_REPLAY_OPENAI_MODELS='approved-model-id'
docker compose -f docker-compose.yml -f docker-compose.provider.yml config --quiet
docker compose -f docker-compose.yml -f docker-compose.provider.yml up --build --detach --wait
```

The optional file mounts the key on `api`, where both calls run. Use this
overlay with the single-API stack. The [replica test stack](OPERATIONS.md#test-stack)
adds an `api-replica` backend that this overlay leaves unconfigured. Its
round-robin entry would alternate between different provider configurations.

For an API outside Compose, set `NOINXTRACE_REPLAY_OPENAI_MODELS` to the list
and `NOINXTRACE_REPLAY_OPENAI_API_KEY_FILE` to the path of a private key file.
Write the key without whitespace or a line ending. Remove the legacy
`NOINXTRACE_REPLAY_OPENAI_API_KEY` variable before using the file setting.
Restart the API after changing the allowlist or credentials.

## Approve a project and set its budget

Run these commands as the database schema owner. On Compose, define the helper
from the repository root using the same project name and exported UID/GID.
The migration service has the owner credential. On a standalone server, run
the equivalent `python -m app.cli` commands from the server directory with its
owner database configuration.

```sh
nt_owner() {
  docker compose -f docker-compose.yml run --rm --no-deps -T migrate python -m app.cli "$@"
}
nt_owner projects
```

### 1. Register a token price

A fresh installation has an empty catalog. Copy the USD input and output rates
per million tokens from your provider's pricing page for each allowed model
you plan to use. The operator supplies the rates. Replace the model ID and
both synthetic rates in this example with the values you verified.

```sh
nt_owner set-price --model approved-model-id --input-per-million 0.012 --output-per-million 0.034
nt_owner prices
```

The default provider is `openai` for replay and the judge. For trace estimates
from another provider, set `--provider` and use the exact provider and model
labels recorded on the span. Rates are server-wide for that pair.

Run `set-price` again with the updated rates. A new version
takes effect immediately by default. To schedule it, add
`--effective-from '2030-01-02T12:30:00Z'` with your intended date and zone.
The start must be later than the latest version and outside any existing
closed interval. The command closes the previous open version at the new
start and preserves its rates. Use `prices` to check which version is in
effect before submitting paid requests. New rates never recalculate stored
trace estimates.

### 2. Set the project budget

Copy the project's UUID from the first column. Set a cumulative USD ceiling in
integer cents. Replay and the judge share it. A call reserves its estimated
upper bound (at most 100 cents), then settles against reported usage and the
recorded price. Both amounts round up to cents. The ceiling includes reserved
and spent amounts and keeps counting after restarts and retention. Lowering
the ceiling below reserved plus spent is refused. Raising it while replay or
judging is on needs `--apply`. Compare provider billing
separately because its pricing and tokenization may differ from the estimate.

```sh
project_id='<project-uuid>'
nt_owner set-budget --project-id "$project_id" --limit-cents 500
```

### 3. Enable replay or the model judge

For replay, enable search first. This stores permitted prompt and response
text captured from then on in plaintext. Replay requires a live projected
source span and is unavailable during or after capture encryption.

```sh
nt_owner set-search --project-id "$project_id" --enable
nt_owner set-replay --project-id "$project_id" --on --apply
```

For the judge, approve one model from the API's allowlist. Manual cases work
with search off. Captured cases require search and a live capture snapshot.
Capture encryption does not cover manual cases: in an encrypted project the
judge can still send them to the provider.

```sh
nt_owner set-judge --project-id "$project_id" --model approved-model-id --apply
```

## Verify

Check `nt_owner prices` for a current USD rate and `nt_owner projects` for the
stored flags, model and budget. Check the API
`/readyz` for database and schema readiness. With a permitted synthetic model
span, an operator or admin can open the dashboard replay page and preview an
edit. The preview shows the destination and ceiling without sending content.
The [replay confirmation](../apps/server/app/api/v1/README.md#model-replay) and
[judge request](../apps/server/app/evaluation/README.md#request) are the steps
that can send content and incur a charge. Read back the recorded state and use
`projects` to check reserved and spent cents.

## Disable and revoke

```sh
nt_owner set-replay --project-id "$project_id" --off
nt_owner set-judge --project-id "$project_id" --off
nt_owner projects
```

Those commits prevent new dispatches for the project. Requests whose dispatch
already committed may still reach the provider. To remove provider access
from the whole deployment, revoke the API key with the provider and recreate
the API with the base Compose file alone while the database is running.

```sh
docker compose -f docker-compose.yml up --detach --wait --force-recreate --no-deps api
```

For rotation, stop the API and rename the old file inside `.compose-secrets/`,
which Git ignores. Write the replacement using the hidden prompt and recreate
the API with the provider overlay. Then revoke the old key with the provider
and delete the renamed file. If you also want to erase the project's search
projection and derived capture snapshots, use `set-search --disable`.

## Failed calls

A call that cannot have been charged ends as `failed` with zero spend, and its
reservation is released at once. This covers:

- the route being disabled or the prompt containing the provider key, checked
  again just before sending;
- a failed DNS lookup, a refused destination address, and a TCP or TLS connect
  error or timeout, all before the request is written;
- a provider status line of 401, 403, 404 or 429.

Every other failure after writing starts is [uncertain](#uncertain-jobs),
including other statuses, a lost or truncated answer and a timeout. So is a
deadline that the server cannot attribute to the connect step. Connecting may
use up to nine tenths of the time left for the call. If the release itself
cannot be recorded, the job stays uncertain.

The response does not say which of these happened. Check the provider key,
model access, rate limits and outbound network. To try again, preview a new
replay, or send the judge request with a new idempotency key. Repeating the old
request returns the failed job. Each failed judge attempt still counts toward
the 100 judgements of its run.

## Uncertain jobs

On Compose, use the [`nt_owner` helper](#approve-a-project-and-set-its-budget)
from the repository root. The migration service reads the owner secret file.
On a standalone server, run the equivalent `python -m app.cli` commands with
the schema owner's database configuration.

```sh
nt_owner uncertain-jobs --project-id "$project_id"
nt_owner settle-job --project-id "$project_id" --job-id "$job_id" --spent-cents "$spent_cents"
nt_owner settle-job --project-id "$project_id" --job-id "$job_id" --spent-cents "$spent_cents" --apply
```

The list shows up to 100 replay and judge jobs for the project, oldest dispatch
first, with their IDs, operations, stored states, dispatch times, reserved USD
cents and versions. It includes `uncertain` jobs and `dispatching` jobs whose
lease expired at least one hour ago, measured by PostgreSQL. The API can show
an expired dispatch as `uncertain` before the CLI can settle it. A live lease
or one that expired less than an hour ago must wait. Resolve reviewed jobs to
see more if the list limit is reached.

Check the provider's billing evidence for the original job. Use whole USD
cents, up to the reserved amount. Without `--apply`, the command previews the
budget change. Applying locks the job and marks it `failed`, records the spent
cents and releases the unused reservation in one transaction. For an expired
`dispatching` job it advances the lease version so a late completion cannot
change the result or budget. The original handle remains terminal.

Keep the reservation when the billed amount is unknown or exceeds the ceiling.
Before recording zero, verify both that the provider did not bill the job and
that the original sender can no longer send it. Avoid resubmitting with a new
key while the outcome remains unknown.
See [durable job recovery](../apps/server/app/jobs/README.md#uncertain-outcomes-and-recovery).

## Offline evaluations

Deterministic [regression runs](../apps/server/app/evaluation/README.md#offline-command)
use no provider. On a new offline-only project, provision the required USD
budget row with `nt_owner set-budget --project-id "$project_id" --limit-cents 0`.
An existing budget also works. Leave replay and judging off and use the base
stack.
