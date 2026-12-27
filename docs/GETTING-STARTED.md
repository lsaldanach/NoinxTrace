# Getting started

Send a trace from your own Python process to a local NoinxTrace stack.

## 1. Start the stack

Use Linux or Ubuntu under WSL 2 as a non-root user, with Git, Docker Engine 28+,
Docker Compose v2 or newer, GNU Make and Python 3.10+. Running the stack is
verified on Linux and Ubuntu under WSL 2 only; macOS and Windows outside WSL are
unverified. On WSL 2, clone into the
Linux filesystem so Compose can use Unix ownership and permissions. The Compose
setup was verified on Ubuntu under WSL 2. See the
[local Compose guide](LOCAL-COMPOSE.md) for filesystem and UID requirements.

```sh
git clone https://github.com/lsaldanach/NoinxTrace.git
cd NoinxTrace
make up
```

The first build pulls base images and installs locked dependencies. Create
the first administrator after startup.

```sh
make admin
```

This creates the user `local-admin` and the project `Local traces`. To use other
names, run `make admin ADMIN=<name> PROJECT='<project name>'`. Without Make, use
the [direct Compose command](LOCAL-COMPOSE.md#first-administrator-and-secrets).

Choose a unique password and enter it at the two hidden prompts. Keep it in
your password manager for the dashboard and key commands.

## 2. Create a project ingest key

```sh
make key
```

Enter the administrator username and password in an interactive terminal.
If you administer several projects, choose one from the numbered list.
Save the public ID and project UUID for later. The key itself goes into
`.compose-secrets/ingest.key`, an ignored host file. The file must be new.
Keys expire after seven days by default.

To renew a key while that file exists, write the new one to another file and use
that path from then on:

```sh
make key KEY_FILE=.compose-secrets/ingest-2.key
```

You can instead delete the old file and run `make key` again. Deleting a file
does not revoke its key. Make expands `$` in the path, so write a literal dollar
sign as `$$`.

Use these commands when you need another key or want to manage existing keys.
Replace `<public-id>` with the identifier from `make keys`.

```sh
python3 -B scripts/ingest_key.py create --project 'Local traces' --days 3 --output .compose-secrets/another.key
make keys
python3 -B scripts/ingest_key.py revoke '<public-id>' --project 'Local traces'
```

The CLI accepts an exact project name or UUID. The stack's API is at
`http://127.0.0.1:8000`. The CLI also runs directly on macOS and Windows with
Python 3.10+ if the stack is reachable through a literal loopback address.
On Unix the key file has mode `0600`. On Windows, mode `0600` does not
restrict ACLs. Use `--output` in a directory accessible only to your account.
Keep the key file on the host and give only the agent process access to it.

## 3. Install the SDK

The preview is available from source. Create and activate a virtual environment,
then install from the repository root. Ubuntu and Debian package the `venv`
module separately, as `python3-venv`.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install ./packages/sdk
```

From another project, pip can install directly from Git. This requires Git and
network access.

```sh
pip install "noinxtrace @ git+https://github.com/lsaldanach/NoinxTrace#subdirectory=packages/sdk"
```

## 4. Send and inspect a trace

The SDK reads the key from the environment. From the checkout root, point it at
the file you created:

```sh
export NOINXTRACE_INGEST_KEY_FILE="$PWD/.compose-secrets/ingest.key"
```

The endpoint defaults to `http://127.0.0.1:8000/v1/ingest`. Set
`NOINXTRACE_ENDPOINT` to change it.

Save this as `trace_agent.py`. With the virtual environment from step 3 still
active, run `python trace_agent.py`. The example uses a local double for the
OpenAI chat interface.

```python
from types import SimpleNamespace

from noinxtrace import init_from_env, log_event, observe, shutdown
from noinxtrace.wrappers.openai import wrap_openai


def synthetic_completion(*, model, messages):
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content="Synthetic answer"))],
        usage=SimpleNamespace(prompt_tokens=4, completion_tokens=2),
    )


def main():
    if not init_from_env():
        raise SystemExit("Set NOINXTRACE_INGEST_KEY_FILE to your ingest key file.")
    configured_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=synthetic_completion))
    )
    client = wrap_openai(configured_client)

    @observe()
    def run_agent():
        log_event("lookup.finished")
        return client.chat.completions.create(
            model="synthetic-chat",
            messages=[{"role": "user", "content": "Find the demo record"}],
        )

    try:
        run_agent()
    finally:
        report = shutdown()
        print(f"Acknowledged spans: {report.acked_spans}")


if __name__ == "__main__":
    main()
```

Look for two acknowledged spans. Open the [local dashboard](http://127.0.0.1:3000/traces),
sign in with the administrator account and select the project used to create
the key. Open the newest `run_agent` trace to find the event and child model span.

### Trace your own OpenAI client

Pass your configured client to `wrap_openai` and decorate the agent's entry
point with `@observe()`. This calls the provider, which costs money. In the same
virtual environment, install the client within the
[supported range](../packages/sdk/noinxtrace/wrappers/README.md#openai):

```sh
python -m pip install "openai>=1,<4"
```

Set `OPENAI_API_KEY` and `OPENAI_MODEL` in your environment, keeping the key out
of source files and shell history. Save this as `trace_openai.py` and run
`python trace_openai.py`.

```python
import os

from openai import OpenAI

from noinxtrace import init_from_env, observe, shutdown
from noinxtrace.wrappers.openai import wrap_openai

init_from_env()
client = wrap_openai(OpenAI())


@observe()
def run_agent():
    response = client.chat.completions.create(
        model=os.environ["OPENAI_MODEL"],
        messages=[{"role": "user", "content": "Say hello in one sentence."}],
    )
    return response.choices[0].message.content


try:
    print(run_agent())
finally:
    print(f"Acknowledged spans: {shutdown().acked_spans}")
```

- Anthropic: wrap the client with [`wrap_anthropic`](../packages/sdk/noinxtrace/wrappers/README.md#anthropic-and-ollama).
- Ollama: wrap the client with [`wrap_ollama`](../packages/sdk/noinxtrace/wrappers/README.md#anthropic-and-ollama).

For framework callbacks, see [LangChain and LangGraph](../packages/sdk/README.md#framework-callbacks)
and [LiteLLM](../packages/sdk/README.md#framework-callbacks). For other
instrumentation, see [OTLP/HTTP](INTEGRATIONS-OTLP.md), which is off by default.
For replay and model judging, see [provider setup](PROVIDERS.md).

## Run a regression evaluation

Score an agent's saved answers against a fixed set of cases. No model or
provider is called. The [synthetic example](../examples/evaluation/) checks
three answers with exact match, JSON validity and a regular expression. Each
command asks for an administrator or operator username and password in an
interactive terminal.

Find the project UUID. `make key` also prints it.

```sh
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
docker compose run --rm -it --no-deps migrate python -m app.cli projects
```

A project needs a job budget before its first run. These runs cost nothing, so
zero is enough. If the budget column already shows a value, skip this command,
which replaces the limit.

```sh
make budget PROJECT_ID='<project-uuid>' CENTS=0
```

Create a dataset, then store the cases in it. Each command prints the ID that
the next one needs.

```sh
make dataset PROJECT_ID='<project-uuid>'
make revision PROJECT_ID='<project-uuid>' DATASET_ID='<dataset-uuid>'
make eval PROJECT_ID='<project-uuid>' DATASET_ID='<dataset-uuid>' REVISION_ID='<revision-uuid>'
```

The last command submits [run.json](../examples/evaluation/run.json), waits and
prints `Outcome: passed` with three passed cases. Note its `Run:` ID. Now change
one answer and compare the new run with that baseline.

```sh
sed 's/18:00/19:00/' examples/evaluation/run.json > /tmp/changed-run.json
make eval PROJECT_ID='<project-uuid>' DATASET_ID='<dataset-uuid>' REVISION_ID='<revision-uuid>' \
  BASELINE_ID='<run-uuid>' RUN_FILE=/tmp/changed-run.json
```

It reports `Outcome: regressed` and `Regressed cases: 2`, and Make stops with an
error. Make does not pass the command's exit status on. In automation that reads
it, call [`scripts/evaluation.py`](../scripts/README.md#evaluation-command).

Open **Evaluations** in the dashboard to review both runs. Choose one from
**Recent runs** to page through its cases and compare it with its baseline.

For your own agent, write its inputs and expected outputs in a copy of
`cases.json`, and its answers in a copy of `run.json` by case position. Cases are
numbered from 1 in file order. Stored revisions never change, so raise `version`
to store new cases in the same dataset. See the
[dataset](CONTRACTS.md#dataset-revisions) and
[evaluation run](../apps/server/app/evaluation/README.md) limits.

## Add a teammate

Run account commands on the host. Direct Compose commands need your UID and GID.
Replace `<project-uuid>` with a project ID shown by `users`. The role
is `viewer`, `operator` or `admin`.

```sh
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
docker compose run --rm -it --no-deps migrate python -m app.cli users
docker compose run --rm -it --no-deps migrate python -m app.cli add-user \
  --username teammate --project-id '<project-uuid>' --role viewer
```

Let the teammate type the password at the two hidden prompts. The same command
form runs `set-role`, `remove-member`, `disable-user`, `enable-user` and
`create-project`. See
[accounts and projects](../apps/server/README.md#accounts-and-projects).

## Why prompt and response text is hidden

For plaintext display and search in a regular local project, enable both layers
only for content you have permission to retain.

1. Pass `policy=CapturePolicy(capture_input=True, capture_output=True)` to
   `wrap_openai` after importing `CapturePolicy` from `noinxtrace.capture`.
   The SDK otherwise omits that text. Masking covers common credential patterns.
2. Enable the project text policy from the host. Replace `<project-uuid>` with
   the UUID printed by `make key`. Direct Compose commands need your UID and GID.

   ```sh
   export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
   docker compose run --rm -it --no-deps migrate python -m app.cli set-search \
     --project-id '<project-uuid>' --enable
   ```

This stores newly captured, unmasked text in plaintext, including in database
backups. Earlier omitted text stays unavailable. Use `--disable` to delete the
project's stored search projection. Read the
[search policy](../apps/server/app/read/README.md#prompt-and-response-search) and
[encryption guide](ENCRYPTION.md) before changing a project's policy.

## Troubleshooting

Inspect `noinxtrace.diagnostics()` while the process runs or print the report
returned by `shutdown()`. The [counters](../packages/sdk/README.md#diagnostics)
contain delivery status without trace content or credentials.

| Symptom | What to check |
| --- | --- |
| Sign-in fails or the API is unreachable | Check `make ps`, the loopback address and the administrator password. See [local startup and recovery](LOCAL-COMPOSE.md#operation-and-verification). |
| Create reports an unknown outcome, or the terminal closes before it finishes | Run `make keys` for the selected project before trying again. Revoke an orphaned key by public ID. |
| Ingestion gets 401 or 403, or `suspended` is true | Check that the key belongs to this stack and is active in `make keys`. After fixing it, shut down the old exporter and initialize a new one. |
| Traces stopped arriving about a week after setup, with 401 or `suspended` | The key expired (seven days by default). Create another with `make key KEY_FILE=.compose-secrets/ingest-2.key`, point `NOINXTRACE_INGEST_KEY_FILE` at it and restart the process. |
| No trace or fewer spans than expected | Check the selected project and time filter. Inspect `acked_spans`, `dropped_queue_full` and `dropped_shutdown`. Call `shutdown()` at process exit to drain the queue within its deadline. |
| Ingestion gets 422 and `failed_invalid_batch` rises | Check the clock of the traced machine. A span that starts more than 24 hours ahead of the server is rejected with its whole batch, which the SDK drops without retrying (`dropped_rejected`). Correct the clock and send new spans. |
| Spans arrive without prompt text | Check both opt-ins above and send a new trace. |

## Stop, update or delete data

- Stop with `make down`. The database volume remains available for the next start.
- Back up the data and Compose secrets before updating the checkout, then rerun
  `make up` to rebuild and migrate. See [operations and recovery](OPERATIONS.md#lifecycle-and-recovery).
- To delete an individual trace, see the
  [trace deletion procedure](OPERATIONS.md#retention-and-deletion).
  For a disposable stack, `make clean` prompts before deleting the database
  volume. Key files and other `.compose-secrets/` files remain on the host.
  Remove unneeded local files and manage any backups separately.

For more synthetic traces, see the [demo and seed recipes](../examples/README.md#local-stack).
