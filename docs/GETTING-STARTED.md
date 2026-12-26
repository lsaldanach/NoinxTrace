# Getting started

Send a trace from your own Python process to a local NoinxTrace stack.

## 1. Start the stack

Use Linux or Ubuntu under WSL 2 as a non-root user, with Git, Docker Engine 28+,
Docker Compose v2 or newer, GNU Make and Python 3.10+. On WSL 2, clone into the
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
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
docker compose run --rm -it --no-deps migrate python -m app.cli bootstrap \
  --username local-admin --project-name 'Local traces'
```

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

Save this as `trace_agent.py` and run `python trace_agent.py` from the checkout
root. The example uses a local double for the OpenAI chat interface. To
instrument an existing agent, pass its configured client to `wrap_openai` and
decorate the agent's entry point with `@observe()`.

```python
from pathlib import Path
from types import SimpleNamespace

from noinxtrace import BatchExporter, HttpTransport, init, log_event, observe, shutdown
from noinxtrace.wrappers.openai import wrap_openai


def synthetic_completion(*, model, messages):
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content="Synthetic answer"))],
        usage=SimpleNamespace(prompt_tokens=4, completion_tokens=2),
    )


def main(key_path=Path(".compose-secrets/ingest.key")):
    key = key_path.read_text(encoding="ascii").strip()
    init(BatchExporter(HttpTransport("http://127.0.0.1:8000/v1/ingest", key)))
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

For framework callbacks, see [LangChain and LangGraph](../packages/sdk/README.md#framework-callbacks)
and [LiteLLM](../packages/sdk/README.md#framework-callbacks). For other
instrumentation, see [OTLP/HTTP](INTEGRATIONS-OTLP.md), which is off by default.
For replay and model judging, see [provider setup](PROVIDERS.md).

## Add a teammate

Run account commands on the host, with the same UID and GID exports as
bootstrap. Replace `<project-uuid>` with a project ID shown by `users`. The role
is `viewer`, `operator` or `admin`.

```sh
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
   the UUID printed by `make key`. Use the same UID and GID exports as bootstrap.

   ```sh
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
| Sign-in fails or the API is unreachable | Check `docker compose ps -a`, the loopback address and the administrator password. See [local startup and recovery](LOCAL-COMPOSE.md#operation-and-verification). |
| Create reports an unknown outcome, or the terminal closes before it finishes | Run `make keys` for the selected project before trying again. Revoke an orphaned key by public ID. |
| Ingestion gets 401 or 403, or `suspended` is true | Check that the key belongs to this stack and is active in `make keys`. After fixing it, shut down the old exporter and initialize a new one. |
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
