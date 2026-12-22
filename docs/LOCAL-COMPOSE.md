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
16 uses the same image digest as CI. The Python, uv and Node images use the tags
marked in the Dockerfiles pending digest verification. The server image installs pinned Uvicorn tooling
separately from the server project and its lockfile.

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

Export the same UID and GID for direct Compose commands in every shell:

```sh
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
docker compose run --rm -it --no-deps migrate python -m app.cli bootstrap \
  --username local-admin --project-name 'Local traces'
```

After `make up` succeeds, create a unique password in a password manager and
enter it at the two hidden prompts in a private terminal. Retrieve it later from
the password manager for sign-in. Compose may retain container output, so keep `--generate-password`
off this command. That flag requires a TTY and prints the password; the hidden
prompts keep it out of the command line, files and container output. To replace
it and expire existing sessions, use the same interactive command with
`set-password --username local-admin` in place of `bootstrap` and its options.

## Operation and verification

- `make logs` follows database, migration and application logs.
- `make test` runs the offline Compose checks and builds the server and dashboard
  test targets. The server test image does not attach a database. Run the
  [server integration tests](../apps/server/app/db/migrations/README.md) separately
  against a disposable PostgreSQL 16 instance.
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

If startup fails, inspect `docker compose ps -a` and `docker compose logs db migrate`.
Fix the error, then rerun `make up`. A failed grant step can be retried after a
successful Alembic upgrade. If first-time PostgreSQL initialization failed after
creating its data directory, it will skip its init script on restart. Inspect the
failure before recreating a disposable, empty volume. For a volume containing data,
use the [recovery guide](OPERATIONS.md#lifecycle-and-recovery).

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
