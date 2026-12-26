# Local Docker Compose stack

Use a non-root user with Docker Engine 28 or newer, Docker Compose v2, GNU Make
and Python 3.10 or newer on Linux. Use a local filesystem that preserves Unix
ownership, modes and hard links. The Docker daemon must see the secret files
with the same numeric owner as the invoking user. This setup targets standard
Linux UID mapping. For WSL, use a checkout in the Linux filesystem and verify
the mappings before relying on Docker Desktop integration.

```sh
make up
```

On the first build Docker pulls the base images and installs locked application
dependencies. Once the images are present and the stack is stopped,
`docker compose up --no-build --wait` can start it without rebuilding. PostgreSQL
16 uses the same image digest as CI. The Python, uv and Node images are pinned by
digest in the Dockerfiles. The server image installs Uvicorn from the `serve`
dependency group in the server lockfile, with its hashes checked.

Open the [dashboard](http://127.0.0.1:3000/traces). The dashboard forwards the
session, trace, replay and evaluation read routes to the API on the internal
service name. SDKs on the host can use `http://127.0.0.1:8000`. PostgreSQL has no published port and is on
an internal network shared with the migration and API containers. These HTTP
ports and the dashboard's non-Secure session cookie are for local loopback use.

## First administrator and secrets

`make up` creates `.compose-secrets/` with mode `0700` and four files with mode
`0600`. Existing files keep their values. Compose mounts the files read-only and
uses the invoking UID and GID for the services that read them. PostgreSQL initializes
separate schema-owner and runtime logins. The migration service receives the
owner credential. The API receives only its runtime credential and ingest pepper.
Keep the local secrets directory with the database backup under restricted access.
Losing a database credential requires recovery or rotation. Losing the pepper
means existing ingest keys need to be reissued.

After `make up` succeeds, create the first administrator. Create a unique password
in a password manager and enter it at the two hidden prompts in a private
terminal.

```sh
make admin
```

The user is `local-admin` and the project is `Local traces`. Override them with
`make admin ADMIN=<name> PROJECT='<project name>'`. Make expands `$` in these
values, so write a literal dollar sign as `$$`.

The Make targets set the UID and GID. For direct Compose commands, export them in
every shell. Without Make, this creates the administrator:

```sh
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
docker compose run --rm -it --no-deps migrate python -m app.cli bootstrap \
  --username local-admin --project-name 'Local traces'
```

Retrieve the password later from the password manager for sign-in. Compose may
retain container output, so keep `--generate-password` off this command. That
flag requires a TTY and prints the password; the hidden prompts keep it out of
the command line, files and container output. To replace it and expire existing
sessions, use the same interactive command with
`set-password --username local-admin` in place of `bootstrap` and its options.

## Operation and verification

Use the [provider guide](PROVIDERS.md) to configure optional replay and
judging on the single-API stack.

- `make ps` shows the state of the containers, including stopped ones.
- `make logs` follows database, migration and application logs.
- `make test` runs the offline Compose checks and builds the server and dashboard
  test targets. It needs BuildKit: the server test target reads `docs/` through a
  named build context. That image has no database, so database tests are skipped.
  Run the [server integration tests](../apps/server/app/db/migrations/README.md)
  separately against a disposable PostgreSQL 16 instance. The dashboard image has
  no browser, so browser tests are skipped there.
- `make down` stops the stack and keeps the `postgres_data` named volume. Start
  it again with `make up` and sign in with the existing administrator to check
  persistence. The same secrets and Compose project name are required.
- `make clean` asks for typed confirmation before deleting the project's volume.
  It leaves `.compose-secrets/` in place.

Take a backup before upgrades. `make up` stops any running API and dashboard
containers before bringing the stack up. The one-shot owner service runs
`alembic upgrade head` and applies the runtime grants. A nonzero exit prevents
Compose from starting the API. The dashboard in turn waits for `/readyz` to
succeed. With direct Compose commands, stop the API and dashboard before starting
an upgrade because dependency conditions only gate container startup.

If startup fails, inspect `make ps` and `make logs`.
Fix the error, then rerun `make up`. A failed grant step can be retried after a
successful Alembic upgrade. If first-time PostgreSQL initialization failed after
creating its data directory, it will skip its init script on restart. Inspect the
failure before recreating a disposable, empty volume. For a volume containing data,
use the [recovery guide](OPERATIONS.md#lifecycle-and-recovery).

If Docker reports `all predefined address pools have been fully subnetted`,
save a local override outside the repository with two distinct subnets that do
not overlap existing Docker networks or host and VPN routes. For example:

```yaml
networks:
  database:
    ipam:
      config:
        - subnet: 10.250.0.0/24
  web:
    ipam:
      config:
        - subnet: 10.250.1.0/24
```

Use `-f docker-compose.yml -f "$override"` before the subcommand, with
`override` set to the local file. Keep the same file list and project name for
later commands. When using the replica file or the failure override below,
include those files after the base file as well.

To rehearse a failed migration on a disposable local stack, run `make down` and
save this override as `compose.fail.yml` outside the tracked files:

```yaml
services:
  migrate:
    command: ["python", "-c", "raise SystemExit(1)"]
```

With the images already built and the UID/GID exported, run:

```sh
docker compose -f docker-compose.yml -f compose.fail.yml up --no-build --wait
docker compose -f docker-compose.yml -f compose.fail.yml ps -a
```

Expect a nonzero `up` exit, `migrate` exited with code 1, and neither `api` nor
`dashboard` running. Both loopback HTTP ports should refuse connections. To
recover, run `make down` and then `make up` with the regular configuration.

## Verified walkthrough

On 2026-12-23 at `4aa2446`, the checkout was on the Linux filesystem of Ubuntu
under WSL 2, with Docker Engine 29.9.1 (Docker Desktop) and Compose v5.6.0.
GNU Make was unavailable, so the recipe commands ran directly. The first start
hit address pool exhaustion. A local subnet override resolved it.

- `scripts/compose_secrets.py` created `.compose-secrets/` with mode `0700` and
  four files with mode `0600`. Building the two images took about 86 seconds
  with unknown base-image cache state. Startup with the built images took about
  23 seconds to healthy. Clean setup time remains unmeasured.
- Bootstrap created the administrator through two hidden password prompts in a
  pseudo-terminal. The password stayed out of the output. The demo created two
  traces and ten spans. The seed created two projects with six traces and 30
  spans each. A second seed added nothing.
- The dashboard covered sign-in, selection among all three projects, the trace
  list and the failed trace's waterfall, span inspector, dependency graph and
  cost breakdown. Replay, model judge, evaluations and other browsers were
  outside the walkthrough.
- `docker compose down` followed by startup preserved traces, spans and the
  schema revision. In the failure rehearsal above, `up` failed, `migrate`
  exited with code 1, the API and dashboard stayed stopped, and both ports
  stayed closed. Removing the failure override restored service with the data
  intact.

The replica startup is recorded in [Operations](OPERATIONS.md#test-stack).
`make test` and the image test targets were outside this walkthrough. CI runs
`make test` in its Compose job.
